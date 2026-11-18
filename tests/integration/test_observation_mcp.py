"""Exercise the public CLI and official MCP client with two real lab snapshots."""

import asyncio
import os
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

# This valid test credential also occurs in the actual primary lab receipt.
PRIMARY = "delivery-sub-1-evt-42-created"
SECONDARY = "secondary-observation-token-43"
REJECTED = "rejected-input-secret-canary"
TOOLS = {
    "get_integration_context", "query_requests", "get_request_details", "inspect_event_delivery",
}
ENVELOPE = {"status", "data", "evidence_refs", "truncated", "next_cursor", "warnings"}


@pytest.fixture
def observation_url():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    env = os.environ | {
        "MCP_LOCAL_TOKEN": PRIMARY,
        "MCP_SECONDARY_TOKEN": SECONDARY,
        "MCP_PORT": str(port),
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "api_debugger.cli", "serve-mcp"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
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
            assert all(tool.annotations.readOnlyHint for tool in tools)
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
