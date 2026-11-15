"""Discovered MCP schema constraints survive the real Gemini HTTP serializer."""
import asyncio
from copy import deepcopy
import json

import httpx
from mcp import ClientSession
import pytest

from api_debugger.lab.customer_api import CustomerAPI
from api_debugger.live_probe import ProbeLimits, diagnostic_server, run_schema_bridge_probe
from api_debugger import schema_bridge
from probe_support import probe_settings, stub_model_client

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("case", ["valid", "missing", "enum", "extra", "unknown", "mcp_error"])
def test_discovered_nested_schema_bridge(case, monkeypatch):
    arguments = {"options": {"page": "first"}}
    if case == "missing":
        arguments = {"options": {}}
    elif case == "enum":
        arguments["options"]["page"] = "CANARY_INVALID_ENUM"
    elif case == "extra":
        arguments["options"]["CANARY_EXTRA"] = "secret-value"
    name = "CANARY_UNKNOWN" if case == "unknown" else "inspect_customer_page"
    lab = CustomerAPI({None: {"customers": [] if case == "mcp_error" else [{"id": "schema-customer-7"}],
                              "next_cursor": "page-2"}})
    discovered = []
    build = schema_bridge.function_declaration

    def record(tool):
        discovered.append(deepcopy(tool))
        return build(tool)

    monkeypatch.setattr(schema_bridge, "function_declaration", record)
    dispatches = []
    result_errors = []
    original_call = ClientSession.call_tool

    async def tracked_call(self, name, arguments=None, *args, **kwargs):
        dispatches.append((name, deepcopy(arguments)))
        result = await original_call(self, name, arguments, *args, **kwargs)
        result_errors.append(result.isError)
        return result

    monkeypatch.setattr(ClientSession, "call_tool", tracked_call)
    requests = []

    def transport(request):
        body = json.loads(request.content)
        requests.append(body)
        assert len(requests) == 1
        declaration = body["tools"][0]["functionDeclarations"][0]
        assert declaration["name"] == "inspect_customer_page"
        schema = declaration["parameters_json_schema"]
        assert schema == build(discovered[0]).parameters_json_schema
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert schema["required"] == ["options"]
        nested = schema["properties"]["options"]
        assert nested["type"] == "object" and nested["additionalProperties"] is False
        assert nested["required"] == ["page"]
        assert nested["properties"]["page"]["enum"] == ["first", "next"]
        assert nested["properties"]["include_continuation"]["type"] == "boolean"
        assert "include_continuation" not in nested["required"]
        assert "$ref" not in json.dumps(schema)
        return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [
            {"functionCall": {"name": name, "args": arguments}}]}, "finishReason": "STOP"}]})

    async def exercise(lab_url):
        limits = ProbeLimits(probe_settings())
        client = stub_model_client(transport)
        try:
            async with diagnostic_server(lab_url, limits, schema_probe=True) as mcp_url:
                result = await run_schema_bridge_probe(probe_settings(), mcp_url, client)
            expected = 1 if case in ("valid", "mcp_error") else 0
            assert len(requests) == 1
            assert len(dispatches) == limits.server_invocations == result["tool_dispatches"] == expected
            assert lab.request_targets == (["/v1/customers"] if expected else [])
            assert result_errors == ([case == "mcp_error"] if expected else [])
            assert len(result["schema_fingerprint"]) == 64
            if case == "valid":
                assert result["status"] == "passed"
                assert dispatches == [("inspect_customer_page", {"options": {"page": "first"}})]
                assert result["observation"]["data"]["first_customer_id"] == "schema-customer-7"
                assert result["observation"]["data"]["continuation_present"] is True
                # Explicitly exercise fail-closed unsupported keywords at both
                # root and nested definitions; no provider requests are sent.
                for unsupported in ("oneOf", "pattern", "items"):
                    tool = deepcopy(discovered[0])
                    tool.inputSchema[unsupported] = [] if unsupported == "oneOf" else {} if unsupported == "items" else "x"
                    with pytest.raises(schema_bridge.UnsupportedSchema, match="UNSUPPORTED_SCHEMA"):
                        build(tool)
                tool = deepcopy(discovered[0])
                tool.inputSchema["$defs"]["PaginationOptions"]["properties"]["page"]["pattern"] = "x"
                with pytest.raises(schema_bridge.UnsupportedSchema, match="UNSUPPORTED_SCHEMA"):
                    build(tool)
            else:
                error = "MCP_TOOL_ERROR" if case == "mcp_error" else "UNKNOWN_TOOL" if case == "unknown" else "INVALID_ARGUMENT"
                assert result["status"] == "failed" and result["error"] == {"type": error}
                assert "CANARY" not in json.dumps(result)
                assert "secret-value" not in json.dumps(result)
                assert "observation" not in result
        finally:
            await client.aio.aclose()
            client.close()

    with lab.serve() as lab_url:
        asyncio.run(exercise(lab_url))
