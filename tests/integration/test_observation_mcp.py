"""Exercise the public CLI and official MCP client with two real lab snapshots."""

import asyncio
import base64
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from email.message import Message
from io import BytesIO
from types import SimpleNamespace
from urllib.request import HTTPHandler
from urllib.response import addinfourl

import httpx
import pytest
from google.genai import types
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import SecretStr

from api_debugger.cli import main
from api_debugger.lab.customer_client import CustomerClient, PaginationConfig
from api_debugger.live_probe import ProbeLimits, generate_once, pack_content, unpack_content
from api_debugger.schema_bridge import LAB_TOOLS, discover_tools, dispatch_turn, open_mcp_session
from probe_support import probe_settings, stub_model_client

# This valid test credential also occurs in the actual primary lab receipt.
PRIMARY = "delivery-sub-1-evt-42-created"
SECONDARY = "secondary-observation-token-43"
REJECTED = "rejected-input-secret-canary"
TOOLS = {
    "get_integration_context", "query_requests", "get_request_details", "inspect_event_delivery",
    "probe_api", "run_client_trial", "read_evidence",
}
ENVELOPE = {"status", "data", "evidence_refs", "truncated", "next_cursor", "warnings"}


@pytest.fixture
def observation_url(request):
    with observation_server(fault=getattr(request, "param", None)) as url:
        yield url


@contextmanager
def observation_server(*, settings=None, fault=None):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    env = os.environ | {
        "MCP_LOCAL_TOKEN": PRIMARY,
        "MCP_SECONDARY_TOKEN": SECONDARY,
        "MCP_PORT": str(port),
    }
    for field in ("CORPUS_READ_DATABASE_URL", "CORPUS_SNAPSHOT_ID", "MCP_PRIMARY_CORPUS_SCOPES",
                  "MCP_SECONDARY_CORPUS_SCOPES"):
        env.pop(field, None)
    env.update(settings or {})
    command = [sys.executable, "-m", "api_debugger.cli", "serve-mcp"]
    if fault == "probe_timeout":
        # Intercept only the single diagnostic GET. Startup and MCP use real HTTP.
        command = [sys.executable, "-c", """
from api_debugger.cli import main
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPHandler

open_http = HTTPHandler.http_open
def fault(handler, request):
    if urlsplit(request.full_url).query == "cursor=timeout":
        assert request.timeout == 2
        raise URLError(TimeoutError("rejected-input-secret-canary"))
    return open_http(handler, request)
HTTPHandler.http_open = fault
raise SystemExit(main(["serve-mcp"]))
"""]
    process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        with httpx.Client(trust_env=False, timeout=0.5) as client:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and process.poll() is None:
                try:
                    response = client.get(url)
                except httpx.TransportError:
                    time.sleep(0.02)
                else:
                    assert response.status_code == 401
                    assert response.json() == {"code": "NOT_AUTHORIZED"}
                    break
            else:
                pytest.fail("local MCP CLI did not start")
        yield url
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            pytest.fail("local MCP CLI did not stop")
        for canary in (PRIMARY, SECONDARY, REJECTED):
            assert canary not in stdout + stderr


@asynccontextmanager
async def client_session(url, token):
    async with httpx.AsyncClient(
        headers={"Authorization": f"Bearer {token}"}, trust_env=False, timeout=5,
    ) as client, streamable_http_client(url, http_client=client) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


async def call(session, tool, arguments, error=None):
    result = await session.call_tool(tool, arguments)
    wire_result = result.model_dump_json()
    for canary in (PRIMARY, SECONDARY, REJECTED, "batch/2", "Dogwood", "wrong intent"):
        assert canary not in wire_result
    assert result.isError is (error is not None)
    payload = result.structuredContent
    assert payload.keys() == ENVELOPE
    if error:
        assert payload == {
            "status": "error", "data": {"code": error}, "evidence_refs": [],
            "truncated": False, "next_cursor": None, "warnings": [],
        }
    else:
        assert payload["status"] == "ok"
    return payload


@pytest.mark.integration
def test_observation_tools_over_real_http(observation_url):
    async def exercise():
        now = datetime.now(UTC)
        query = {
            "start": (now - timedelta(hours=1)).isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
            "limit": 2, "route": "/v1/customers", "status_family": "2xx",
        }
        async with client_session(observation_url, PRIMARY) as primary:
            tools = (await primary.list_tools()).tools
            assert {tool.name for tool in tools} == TOOLS
            assert {tool.name for tool in tools if tool.annotations.readOnlyHint} == TOOLS - {"run_client_trial"}
            assert all(tool.inputSchema["additionalProperties"] is False for tool in tools)

            context = await call(primary, "get_integration_context", {"integration_ref": "lab-demo"})
            assert context["data"]["contract_version"] == "customer-contract-v1"
            assert set(context["data"]["allowed_operations"]) == TOOLS
            assert context["data"]["configuration"] == {
                "event_type": "customer.created",
                "pagination": {
                    "api_version": "v1", "records_path": "customers", "cursor_parameter": "cursor",
                    "continuation_token_field": "next_cursor", "max_requests": 3, "timeout_seconds": 2,
                },
            }
            assert context["evidence_refs"] == [
                *(f"lab-demo:request:{i}" for i in range(1, 6)), "lab-demo:delivery:1",
            ]

            first = await call(primary, "query_requests", query)
            cursor = first["next_cursor"]
            assert first["truncated"] and cursor
            assert first["evidence_refs"] == ["lab-demo:request:1", "lab-demo:request:2"]
            assert all(row["http_status"] == 200 and row["route"] == "/v1/customers"
                       for row in first["data"]["requests"])
            assert len(first["data"]["requests"]) == 2
            last = await call(primary, "query_requests", query | {"cursor": cursor})
            assert len(last["data"]["requests"]) == 1
            assert last["evidence_refs"] == ["lab-demo:request:3"]
            assert not last["truncated"] and last["next_cursor"] is None
            empty = await call(primary, "query_requests", query | {"status_family": "4xx"})
            assert empty["data"] == {"requests": []} and not empty["evidence_refs"]
            assert not empty["truncated"] and empty["next_cursor"] is None
            await call(primary, "query_requests", query | {"limit": 1, "cursor": cursor}, "INVALID_ARGUMENT")
            await call(primary, "query_requests", query | {"cursor": cursor[:-1]}, "INVALID_ARGUMENT")

            details = await call(primary, "get_request_details", {"request_ref": first["evidence_refs"][1]})
            assert details["data"] == first["data"]["requests"][1] | {
                "cursor_present": True, "observed_record_count": 2, "continuation_present": True,
            }
            delivery = await call(primary, "inspect_event_delivery", {"delivery_ref": "lab-demo:delivery:1"})
            assert delivery["data"]["subscription"] == {"id": "sub-1", "event_type": "customer.created"}
            assert delivery["data"]["receipt"] == {
                "id": "[redacted]", "event_id": "evt-42-created", "status": "delivered",
            }
            assert delivery["data"]["consumption"] == {"event_id": "evt-42-created", "consumed": True}

            for invalid in (
                {"route": REJECTED}, {"status_family": "200"}, {"limit": 0}, {"limit": 51},
                {"limit": "2"}, {"start": query["end"]}, {"start": "42"},
                {"start": (now - timedelta(days=32)).isoformat()}, {REJECTED: PRIMARY},
            ):
                await call(primary, "query_requests", query | invalid, "INVALID_ARGUMENT")
            await call(primary, REJECTED, {}, "UNSUPPORTED_OPERATION")
            await call(primary, "get_request_details", {"request_ref": 42}, "INVALID_ARGUMENT")

            async with client_session(observation_url, SECONDARY) as secondary:
                secondary_context = await call(
                    secondary, "get_integration_context", {"integration_ref": "lab-secondary"},
                )
                await call(secondary, "query_requests", query | {"cursor": cursor}, "INVALID_ARGUMENT")
                secondary_refs = secondary_context["evidence_refs"]
                for tool, key, ref in (
                    ("get_integration_context", "integration_ref", "lab-secondary"),
                    ("get_request_details", "request_ref", secondary_refs[0]),
                    ("inspect_event_delivery", "delivery_ref", secondary_refs[-1]),
                ):
                    await call(secondary, tool, {key: ref})
                    await call(primary, tool, {key: ref}, "NOT_FOUND")

        async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
            headers = {"Accept": "application/json, text/event-stream",
                       "Authorization": f"Bearer {PRIMARY}"}
            message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            rejected = await http.post(observation_url, json=message, headers={
                **headers, "Authorization": f"Bearer {REJECTED}",
            })
            assert rejected.status_code == 401 and REJECTED not in rejected.text
            rejected = await http.post(observation_url, json=message, headers={
                **headers, "MCP-Protocol-Version": REJECTED,
            })
            assert rejected.status_code == 400 and REJECTED not in rejected.text
            rejected = await http.post(observation_url, json=message, headers={
                **headers, "Origin": f"https://{REJECTED}.example",
            })
            assert rejected.status_code == 403 and REJECTED not in rejected.text
            rejected = await http.post(observation_url, json=message | {"method": [REJECTED]}, headers=headers)
            assert rejected.status_code == 400 and REJECTED not in rejected.text
            rejected = await http.post(observation_url, json=message | {
                "method": "tools/call", "params": {"name": [REJECTED]},
            }, headers=headers)
            assert "Invalid request parameters" in rejected.text and REJECTED not in rejected.text

    asyncio.run(exercise())


@pytest.mark.integration
def test_stubbed_gemini_ordered_tool_turn(observation_url, monkeypatch):
    signature = b"\x00\xff\x80scoped-tool-turn\x00"
    parts = [
        {"text": "Inspect the integration.", "thought": True},
        {"functionCall": {"id": "ctx", "name": "get_integration_context", "args": {"integration_ref": "lab-demo"}},
         "thoughtSignature": base64.b64encode(signature).decode()},
        {"functionCall": {"id": "denied", "name": "get_request_details",
                          "args": {"request_ref": "lab-secondary:request:1"}}},
        {"functionCall": {"id": "invalid", "name": "read_evidence",
                          "args": {"evidence_ref": REJECTED, "max_bytes": 8193}}},
        {"functionCall": {"id": "bad-time", "name": "query_requests",
                          "args": {"start": "2026-11-18T00:00:00", "end": "2026-11-18T01:00:00Z"}}},
        {"functionCall": {"id": "unknown", "name": "unlisted", "args": {}}},
        {"functionCall": {"name": "probe_api", "args": {"operation": "list_customers"}}},
    ]
    tool_lists = []
    dispatches = []
    original_list = ClientSession.list_tools
    original_call = ClientSession.call_tool

    async def list_tools(session, **kwargs):
        result = await original_list(session, **kwargs)
        tool_lists.append(result.tools)
        return result

    async def call_tool(session, name, arguments=None, **kwargs):
        dispatches.append(name)
        return await original_call(session, name, arguments=arguments, **kwargs)

    monkeypatch.setattr(ClientSession, "list_tools", list_tools)
    monkeypatch.setattr(ClientSession, "call_tool", call_tool)
    model_requests = []

    def transport(request):
        body = json.loads(request.content)
        model_requests.append(body)
        declarations = {item["name"]: item["parameters_json_schema"]
                        for item in body["tools"][0]["functionDeclarations"]}
        assert set(declarations) == TOOLS
        assert PRIMARY not in json.dumps(declarations) and observation_url not in json.dumps(declarations)
        originals = {tool.name: tool.inputSchema for tool in tool_lists[0]}
        assert declarations["query_requests"] == originals["query_requests"]
        assert declarations["read_evidence"] == originals["read_evidence"]
        assert declarations["probe_api"]["properties"]["operation"]["enum"] == ["list_customers"]
        assert declarations["run_client_trial"]["properties"]["mode"]["enum"] == ["baseline"]
        if len(model_requests) == 1:
            assert not dispatches
            return httpx.Response(200, json={"candidates": [
                {"content": {"role": "model", "parts": parts}, "finishReason": "STOP"},
            ]})

        wire_parts = [*parts]
        wire_parts[1] = parts[1] | {"thoughtSignature": base64.urlsafe_b64encode(signature).decode()}
        assert body["contents"][1] == {"role": "model", "parts": wire_parts}
        responses = [item["functionResponse"] for item in body["contents"][2]["parts"]]
        assert [item["name"] for item in responses] == [part["functionCall"]["name"] for part in parts[1:]]
        assert [item.get("id") for item in responses] == ["ctx", "denied", "invalid", "bad-time", "unknown", None]
        assert responses[0]["response"]["observation"]["data"]["integration_ref"] == "lab-demo"
        assert responses[-1]["response"]["observation"]["data"]["observed_record_count"] == 2
        for response, code in zip(responses[1:-1], (
            "MCP_TOOL_ERROR", "INVALID_ARGUMENT", "INVALID_ARGUMENT", "UNKNOWN_TOOL",
        ), strict=True):
            assert response["response"] == {"status": "failed", "error": {"type": code}}
        assert all(secret not in json.dumps(responses) for secret in (PRIMARY, SECONDARY, REJECTED, "lab-secondary"))
        return httpx.Response(200, json={"candidates": [
            {"content": {"role": "model", "parts": [{"text": "Observed the customer list."}]}, "finishReason": "STOP"},
        ]})

    async def exercise():
        client = stub_model_client(transport)
        settings = probe_settings()
        limits = ProbeLimits(settings)
        reservations = []
        budget = SimpleNamespace(reserve_tool=lambda: reservations.append(None))
        contents = [types.Content(role="user", parts=[types.Part(text="Inspect the local integration.")])]
        try:
            async with open_mcp_session(observation_url, 3, SecretStr(PRIMARY)) as session:
                catalog = await discover_tools(session, LAB_TOOLS)
                original_schemas = {tool.name: tool.inputSchema for tool in reversed(tool_lists[0])}
                expected = hashlib.sha256(json.dumps(
                    original_schemas, sort_keys=True, separators=(",", ":"),
                ).encode()).hexdigest()
                assert catalog.schema_fingerprint == expected

                async def generate(mode):
                    config = types.GenerateContentConfig(
                        tools=[types.Tool(function_declarations=list(catalog.declarations))],
                        tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(mode=mode)),
                        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                        automatic_continuation=False, max_output_tokens=settings.max_model_output_tokens,
                    )
                    return await generate_once(client, settings, limits, contents, config)

                first = await generate("ANY")
                original = first.candidates[0].content
                restored = unpack_content(pack_content(original))
                assert restored == original
                turn = await dispatch_turn(session, catalog, restored, budget)
                assert turn[0] is restored
                contents.extend(turn)
                assert (await generate("NONE")).text == "Observed the customer list."
            assert len(model_requests) == 2 and len(tool_lists) == 1
            assert dispatches == ["get_integration_context", "get_request_details", "probe_api"]
            assert len(reservations) == 3
        finally:
            await client.aio.aclose()
            client.close()

    asyncio.run(exercise())


@pytest.mark.integration
def test_opt_in_preflight_mcp_discovery(observation_url, monkeypatch, capsys, caplog):
    monkeypatch.delenv("CHECKPOINT_DATABASE_URL", raising=False)
    monkeypatch.setenv("MCP_SERVER_URL", observation_url)
    command = ["preflight", "--component", "lab", "--mode", "deterministic", "--check-dependencies"]
    with caplog.at_level("INFO"):
        for token, expected in ((PRIMARY, "passed"), (REJECTED, "failed")):
            monkeypatch.setenv("MCP_SERVICE_CREDENTIAL", token)
            assert main(command) == int(expected == "failed")
            output = capsys.readouterr()
            assert not output.err
            check = next(item for item in json.loads(output.out)["checks"] if item["check"] == "mcp")
            assert check["status"] == expected
            if expected == "passed":
                assert check["tool_count"] == 7 and len(check["schema_fingerprint"]) == 64
            else:
                assert check == {"check": "mcp", "status": "failed", "code": "mcp_discovery_failed"}
            for secret in (PRIMARY, REJECTED):
                assert secret not in output.out and secret not in caplog.text


@pytest.mark.offline
def test_probe_does_not_follow_redirect(monkeypatch):
    contacted = []

    def redirect(_handler, request):
        contacted.append(request.full_url)
        headers = Message()
        headers["Location"] = "http://127.0.0.1:8765/follow-up"
        response = addinfourl(BytesIO(b""), headers, request.full_url, 302)
        response.msg = "Found"
        return response

    # Leave urllib's real redirect handling enabled at the opener layer.
    monkeypatch.setattr(HTTPHandler, "http_open", redirect)
    client = CustomerClient("http://127.0.0.1:8765")
    assert client.probe_customer_page(PaginationConfig(continuation_token_field="next_cursor"), None) == 302
    assert contacted == ["http://127.0.0.1:8765/v1/customers"]


@pytest.mark.integration
@pytest.mark.parametrize("observation_url", ["probe_timeout"], indirect=True)
def test_probe_timeout_is_sanitized(observation_url):
    async def exercise():
        async with client_session(observation_url, PRIMARY) as session:
            await call(session, "probe_api", {"operation": "list_customers", "cursor": "timeout"}, "TIMEOUT")
            await call(session, "get_integration_context", {"integration_ref": "lab-demo"})

    asyncio.run(exercise())


@pytest.mark.integration
def test_diagnostics_and_evidence_over_real_http(observation_url):
    async def exercise():
        async with client_session(observation_url, PRIMARY) as primary:
            context_args = {"integration_ref": "lab-demo"}
            context = await call(primary, "get_integration_context", context_args)
            request_ref, *_, delivery_ref = context["evidence_refs"]

            probe_args = {"operation": "list_customers", "cursor": "batch/2 +="}
            probe = await call(primary, "probe_api", probe_args)
            assert probe["data"] == {
                "operation": "list_customers", "observed_at": probe["data"]["observed_at"],
                "method": "GET", "route": "/v1/customers", "http_status": 200,
                "cursor_present": True, "observed_record_count": 2, "continuation_present": True,
            }
            probe_ref, = probe["evidence_refs"]
            probe_evidence = await call(primary, "read_evidence", {"evidence_ref": probe_ref})
            assert json.loads(probe_evidence["data"]["excerpt"]) == probe["data"]

            rejected = await call(primary, "probe_api", probe_args | {"cursor": REJECTED})
            assert rejected["data"]["http_status"] == 400
            await call(primary, "probe_api", {"operation": REJECTED}, "UNSUPPORTED_OPERATION")
            await call(primary, "probe_api", probe_args | {"base_url": REJECTED}, "INVALID_ARGUMENT")
            await call(primary, "probe_api", probe_args | {"cursor": "a" * 129}, "INVALID_ARGUMENT")

            trial = await call(primary, "run_client_trial", {"mode": "baseline"})
            assert trial["data"] == {
                "mode": "baseline", "outcome": "completed", "request_count": 5,
                "customer_count": 6, "delivery_count": 1,
                "deliveries": [{
                    "subscription": {"id": "sub-1", "event_type": "customer.created"},
                    "receipt": {"id": "[redacted]", "event_id": "evt-42-created", "status": "delivered"},
                    "consumption": {"event_id": "evt-42-created", "consumed": True},
                }],
            }
            await call(primary, "run_client_trial", {"mode": "candidate"}, "INVALID_ARGUMENT")
            await call(primary, "run_client_trial", {
                "mode": "baseline", "configuration": {"event_type": "customer.updated"},
            }, "INVALID_ARGUMENT")
            repeated = await call(primary, "run_client_trial", {"mode": "baseline"})
            assert repeated["data"] == trial["data"]
            assert repeated["evidence_refs"] != trial["evidence_refs"]
            assert await call(primary, "get_integration_context", context_args) == context

            trial_ref, = trial["evidence_refs"]
            evidence_args = {"evidence_ref": trial_ref}
            complete = await call(primary, "read_evidence", evidence_args)
            text = complete["data"]["excerpt"]
            assert json.loads(text) == trial["data"]
            assert complete["data"]["total_bytes"] == len(text.encode("utf-8"))
            assert not complete["truncated"] and complete["data"]["next_offset"] is None

            # Split inside the redaction marker and reassemble the sanitized artifact.
            limit = text.index("[redacted]") + 4
            excerpt = await call(primary, "read_evidence", evidence_args | {"max_bytes": limit})
            assert excerpt["truncated"]
            assert excerpt["data"] == {
                "excerpt": text[:limit], "offset": 0, "next_offset": limit, "total_bytes": len(text),
            }
            tail = await call(primary, "read_evidence", evidence_args | {"offset": limit})
            assert not tail["truncated"]
            assert excerpt["data"]["excerpt"] + tail["data"]["excerpt"] == text
            await call(primary, "read_evidence", evidence_args | {"max_bytes": 8193}, "INVALID_ARGUMENT")
            await call(primary, "read_evidence", evidence_args | {"offset": len(text) + 1}, "INVALID_ARGUMENT")

            for ref, tool, key in (
                (request_ref, "get_request_details", "request_ref"),
                (delivery_ref, "inspect_event_delivery", "delivery_ref"),
            ):
                observation = await call(primary, tool, {key: ref})
                evidence = await call(primary, "read_evidence", {"evidence_ref": ref})
                assert json.loads(evidence["data"]["excerpt"]) == observation["data"]

            async with client_session(observation_url, SECONDARY) as secondary:
                for ref in (trial_ref, probe_ref, request_ref, delivery_ref):
                    await call(secondary, "read_evidence", {"evidence_ref": ref}, "NOT_FOUND")
                secondary_probe = await call(secondary, "probe_api", {"operation": "list_customers"})
                secondary_ref, = secondary_probe["evidence_refs"]
                await call(secondary, "read_evidence", {"evidence_ref": secondary_ref})
                await call(primary, "read_evidence", {"evidence_ref": secondary_ref}, "NOT_FOUND")

    asyncio.run(exercise())
