"""Authenticated MCP discovery and fail-closed Gemini tool dispatch."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import re
from typing import Any, Protocol

from google.genai import types
import httpx
import jsonschema
from mcp import ClientSession, Tool
from mcp.client.streamable_http import streamable_http_client
from mcp.types import PaginatedRequestParams
from pydantic import SecretStr


LAB_TOOLS = frozenset({
    "get_integration_context", "query_requests", "get_request_details", "inspect_event_delivery",
    "probe_api", "run_client_trial", "read_evidence",
})
OPTIONAL_LAB_TOOLS = frozenset({"search_docs"})
FORMATS = jsonschema.FormatChecker(formats=[])


@FORMATS.checks("date-time", raises=ValueError)
def check_datetime(value: object) -> bool:
    if not isinstance(value, str):
        return True
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]+)?(?:[Zz]|[+-][0-9]{2}:[0-5][0-9])",
        value,
    ):
        return False
    datetime.fromisoformat(value.upper())
    return True


class UnsupportedSchema(ValueError):
    pass


class DiscoveryError(ValueError):
    pass


def function_declaration(tool: Tool) -> types.FunctionDeclaration:
    """Inline acyclic local definitions; retain every supported constraint.

    Support the two-branch nullable shape emitted by the lab, while rejecting
    general composition, arrays, external references and unknown keywords.
    """
    original = tool.inputSchema
    try:
        jsonschema.Draft202012Validator.check_schema(original)
    except jsonschema.SchemaError:
        raise UnsupportedSchema("UNSUPPORTED_SCHEMA") from None
    definitions = original.get("$defs", {})
    allowed = {"type", "properties", "required", "additionalProperties", "enum",
               "title", "description", "default", "$ref", "$defs", "anyOf",
               "const", "minimum", "maximum", "minLength", "maxLength", "format"}

    def expand(schema: Any, active: tuple[str, ...] = ()) -> dict[str, Any]:
        if not isinstance(schema, dict) or set(schema) - allowed:
            raise UnsupportedSchema("UNSUPPORTED_SCHEMA")
        if "$defs" in schema and schema is not original:
            raise UnsupportedSchema("UNSUPPORTED_SCHEMA")
        if "$ref" in schema:
            ref = schema["$ref"]
            if (not isinstance(ref, str) or not ref.startswith("#/$defs/")
                    or ref in active or ref[8:] not in definitions
                    or set(schema) - {"$ref", "title", "description"}):
                raise UnsupportedSchema("UNSUPPORTED_SCHEMA")
            resolved = expand(definitions[ref[8:]], (*active, ref))
            return resolved | {key: schema[key] for key in ("title", "description") if key in schema}
        if "anyOf" in schema:
            branches = schema["anyOf"]
            null = {"type": "null"}
            if (set(schema) - {"anyOf", "title", "description", "default"}
                    or len(branches) != 2 or branches.count(null) != 1):
                raise UnsupportedSchema("UNSUPPORTED_SCHEMA")
            value = next(branch for branch in branches if branch != null)
            expanded = expand(value, active)
            if "type" not in expanded:
                raise UnsupportedSchema("UNSUPPORTED_SCHEMA")
            return schema | {"anyOf": [null if branch == null else expanded for branch in branches]}
        kind = schema.get("type")
        if kind not in ("object", "string", "boolean", "integer", "number"):
            raise UnsupportedSchema("UNSUPPORTED_SCHEMA")
        keys = set(schema)
        if keys & {"properties", "required", "additionalProperties"} and kind != "object":
            raise UnsupportedSchema("UNSUPPORTED_SCHEMA")
        if keys & {"minimum", "maximum"} and kind not in ("integer", "number"):
            raise UnsupportedSchema("UNSUPPORTED_SCHEMA")
        if keys & {"minLength", "maxLength", "format", "enum", "const"} and kind != "string":
            raise UnsupportedSchema("UNSUPPORTED_SCHEMA")
        if ("additionalProperties" in schema and schema["additionalProperties"] is not False
                or "format" in schema and schema["format"] != "date-time"
                or "enum" in schema and not all(isinstance(value, str) for value in schema["enum"])
                or "const" in schema and ("enum" in schema or not isinstance(schema["const"], str))):
            raise UnsupportedSchema("UNSUPPORTED_SCHEMA")
        result = {key: deepcopy(value) for key, value in schema.items() if key not in ("$defs", "properties", "const")}
        if "const" in schema:
            result["enum"] = [schema["const"]]
        if "properties" in schema:
            result["properties"] = {key: expand(value, active) for key, value in schema["properties"].items()}
        return result

    # Also reject unsupported constructs hidden in unused definitions.
    for definition in definitions.values():
        expand(definition)
    schema = expand(original)
    if schema.get("type") != "object":
        raise UnsupportedSchema("UNSUPPORTED_SCHEMA")
    return types.FunctionDeclaration(name=tool.name, description=tool.description,
                                     parameters_json_schema=schema)


def schema_fingerprint(tool: Tool) -> str:
    return fingerprint({"name": tool.name, "schema": tool.inputSchema})


def fingerprint(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class ToolCatalog:
    tools: dict[str, Tool]
    declarations: tuple[types.FunctionDeclaration, ...]
    schema_fingerprint: str


@asynccontextmanager
async def open_mcp_session(
    url: str, timeout: float, credential: SecretStr | None = None,
) -> AsyncIterator[ClientSession]:
    headers = {"Authorization": "Bearer " + credential.get_secret_value()} if credential else {}
    try:
        async with (
            httpx.AsyncClient(headers=headers, trust_env=False, follow_redirects=False, timeout=timeout) as client,
            streamable_http_client(url, http_client=client) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            yield session
    except BaseExceptionGroup as group:
        leaf: BaseException = group
        while isinstance(leaf, BaseExceptionGroup) and len(leaf.exceptions) == 1:
            leaf = leaf.exceptions[0]
        if not isinstance(leaf, BaseExceptionGroup):
            raise leaf
        raise


async def discover_tools(
    session: ClientSession, required: frozenset[str], *, optional: frozenset[str] = frozenset(),
) -> ToolCatalog:
    allowed = required | optional
    tools: dict[str, Tool] = {}
    params = None
    for _ in range(8):
        page = await session.list_tools(params=params)
        for tool in page.tools:
            if tool.name in allowed:
                if tool.name in tools:
                    raise DiscoveryError("UNEXPECTED_TOOL_CATALOG")
                tools[tool.name] = tool
        if page.nextCursor is None:
            break
        params = PaginatedRequestParams(cursor=page.nextCursor)
    else:
        raise DiscoveryError("UNEXPECTED_TOOL_CATALOG")
    if not required <= tools.keys():
        raise DiscoveryError("UNEXPECTED_TOOL_CATALOG")
    ordered = {name: tools[name] for name in sorted(tools)}
    return ToolCatalog(
        ordered, tuple(function_declaration(tool) for tool in ordered.values()),
        fingerprint({name: tool.inputSchema for name, tool in ordered.items()}),
    )


class ToolBudget(Protocol):
    def reserve_tool(self) -> None: ...


def dispatch_error(code: str) -> dict[str, Any]:
    return {"status": "failed", "error": {"type": code}}


async def validate_and_dispatch(
    session: ClientSession, tool: Tool | None, call: types.FunctionCall, limits: ToolBudget,
) -> dict[str, Any]:
    """Validate against original discovery data before any tools/call send."""
    if tool is None or call.name != tool.name:
        return dispatch_error("UNKNOWN_TOOL")
    if call.partial_args or call.will_continue:
        return dispatch_error("INVALID_ARGUMENT")
    arguments = call.args if call.args is not None else {}
    try:
        jsonschema.Draft202012Validator(tool.inputSchema, format_checker=FORMATS).validate(arguments)
    except jsonschema.ValidationError:
        return dispatch_error("INVALID_ARGUMENT")
    try:
        limits.reserve_tool()
    except Exception:
        return dispatch_error("TOOL_DISPATCH_REFUSED")
    try:
        result = await session.call_tool(tool.name, arguments=arguments)
    except Exception:
        return dispatch_error("MCP_CALL_FAILED")
    if result.isError:
        return dispatch_error("MCP_TOOL_ERROR")
    if result.structuredContent is None:
        return dispatch_error("INVALID_TOOL_RESULT")
    return {"status": "passed", "observation": result.structuredContent}


async def dispatch_turn(
    session: ClientSession, catalog: ToolCatalog, content: types.Content, limits: ToolBudget,
) -> tuple[types.Content, types.Content]:
    """Return original model content followed by one ordered response per call."""
    responses = []
    for part in content.parts or ():
        call = part.function_call
        if call is not None:
            name = call.name or "unknown_tool"
            result = await validate_and_dispatch(session, catalog.tools.get(name), call, limits)
            responses.append(types.Part(function_response=types.FunctionResponse(
                name=name, id=call.id, response=result,
            )))
    return content, types.Content(role="user", parts=responses)
