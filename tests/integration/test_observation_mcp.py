"""Exercise the public CLI and official MCP client with two real lab snapshots."""

import asyncio
import json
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
    "probe_api", "run_client_trial", "read_evidence",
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
