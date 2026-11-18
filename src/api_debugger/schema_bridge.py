"""Small fail-closed MCP JSON Schema bridge for the Phase 0 SDK probe."""

from copy import deepcopy
import hashlib
import json
from typing import Any, Protocol

from google.genai import types
import jsonschema
from mcp import ClientSession, Tool


class UnsupportedSchema(ValueError):
    pass


def function_declaration(tool: Tool) -> types.FunctionDeclaration:
    """Inline acyclic local definitions; retain every supported constraint.

    This intentionally excludes composition, arrays, nullable unions, external
    references and arbitrary validation keywords. Never silently drop keywords.
    """
    original = tool.inputSchema
    try:
        jsonschema.Draft202012Validator.check_schema(original)
    except jsonschema.SchemaError:
        raise UnsupportedSchema("UNSUPPORTED_SCHEMA") from None
    definitions = original.get("$defs", {})
    allowed = {"type", "properties", "required", "additionalProperties", "enum",
               "title", "description", "default", "$ref", "$defs"}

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
        kind = schema.get("type")
        if kind not in ("object", "string", "boolean", "integer", "number"):
            raise UnsupportedSchema("UNSUPPORTED_SCHEMA")
        if "additionalProperties" in schema and schema["additionalProperties"] is not False:
            raise UnsupportedSchema("UNSUPPORTED_SCHEMA")
        result = {key: deepcopy(value) for key, value in schema.items() if key not in ("$defs", "properties")}
        if "properties" in schema:
            if kind != "object":
                raise UnsupportedSchema("UNSUPPORTED_SCHEMA")
            result["properties"] = {key: expand(value, active) for key, value in schema["properties"].items()}
        return result

    # Also reject unsupported constructs hidden in unused definitions.
    for definition in definitions.values():
        expand(definition)
    schema = expand(original)
    return types.FunctionDeclaration(name=tool.name, description=tool.description,
                                     parameters_json_schema=schema)


def schema_fingerprint(tool: Tool) -> str:
    return hashlib.sha256(json.dumps(
        {"name": tool.name, "schema": tool.inputSchema}, sort_keys=True,
        separators=(",", ":"),
    ).encode()).hexdigest()


class ToolBudget(Protocol):
    def reserve_tool(self) -> None: ...


async def validate_and_dispatch(
    session: ClientSession, tool: Tool, call: types.FunctionCall, limits: ToolBudget,
) -> dict[str, Any]:
    """Validate against original discovery data before any tools/call send."""
    if call.name is None or call.name != tool.name:
        return {"status": "failed", "error": {"type": "UNKNOWN_TOOL"}}
    try:
        jsonschema.Draft202012Validator(tool.inputSchema).validate(call.args)
    except jsonschema.ValidationError:
        return {"status": "failed", "error": {"type": "INVALID_ARGUMENT"}}
    limits.reserve_tool()
    result = await session.call_tool(call.name, arguments=call.args)
    if result.isError:
        return {"status": "failed", "error": {"type": "MCP_TOOL_ERROR"}}
    if result.structuredContent is None:
        return {"status": "failed", "error": {"type": "INVALID_TOOL_RESULT"}}
    return {"status": "passed", "observation": result.structuredContent}
