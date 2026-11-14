"""PostgreSQL restart and strict deserialization in two real child processes."""

import asyncio
import base64
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest
from google.genai import types

from api_debugger.lab.customer_api import CustomerAPI
from api_debugger.live_probe import ProbeLimits, diagnostic_server, pack_content
from probe_support import probe_settings

pytestmark = pytest.mark.integration


@pytest.fixture
def checkpoint_database():
    # Only a loopback PostgreSQL 16 service is permitted by this local probe.
    uri = os.environ.get("CHECKPOINT_DATABASE_URL", "postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe")
    params = conninfo_to_dict(uri)
    assert params.get("host") in ("127.0.0.1", "localhost", "::1")
    database = "phase0_" + uuid4().hex
    with psycopg.connect(uri, autocommit=True, connect_timeout=5) as admin:
        assert admin.info.server_version // 10000 == 16
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        try:
            child_uri = make_conninfo(uri, dbname=database, connect_timeout=5)
            with psycopg.connect(child_uri, autocommit=True) as conn:
                conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
                conn.execute("CREATE SCHEMA app")
                conn.execute("REVOKE ALL ON SCHEMA app FROM PUBLIC")
            yield make_conninfo(child_uri, options="-c search_path=app")
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))


def test_checkpoint_confirmed_stop_restart(checkpoint_database):
    signature = b"\x00\xff\x80restart-signature\x00"
    parts = [
        {"text": "observe the customer page", "thought": True},
        {"functionCall": {"name": "inspect_customer_page", "args": {}, "id": "restart-call-007"},
         "thoughtSignature": base64.b64encode(signature).decode()},
        {"text": "awaiting the diagnostic result"},
    ]
    original = types.Content.model_validate({"role": "model", "parts": parts})
    observation = {"status": "ok", "data": {
        "http_status": 200, "observed_record_count": 2,
        "first_customer_id": "restart-customer-742", "continuation_present": True,
    }, "evidence_refs": ["phase0-first-page"], "truncated": False,
        "next_cursor": None, "warnings": []}
    # Only executable pages enter the API. The expected observation stays here.
    lab = CustomerAPI({
        None: {"customers": [{"id": "restart-customer-742"}, {"id": "customer-2"}], "next_cursor": "page-2"},
        "page-2": {"customers": [{"id": "customer-3"}], "next_cursor": "page-3"},
        "page-3": {"customers": [{"id": "customer-4"}], "next_cursor": None},
    })
    child_path = Path(__file__).with_name("checkpoint_child.py")

    async def child(payload):
        env = os.environ.copy()
        # Real environment, before interpreter startup, never a dotenv setting.
        env.update(LANGGRAPH_STRICT_MSGPACK="true", LANGSMITH_TRACING="false",
                   LANGCHAIN_TRACING_V2="false", LANGGRAPH_API_VARIANT="local")
        process = await asyncio.create_subprocess_exec(
            sys.executable, str(child_path), env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(json.dumps(payload).encode()), timeout=45)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        assert process.returncode == 0, stderr.decode()
        return json.loads(stdout)

    async def exercise(lab_url):
        limits = ProbeLimits(probe_settings(max_active_seconds=120))
        async with diagnostic_server(lab_url, limits) as mcp_url:
            base = {"database_url": checkpoint_database,
                    "thread_id": "restart-" + uuid4().hex, "mcp_url": mcp_url}
            stored = await child(base | {"phase": "store", "initial_history": [
                pack_content(types.Content(role="user", parts=[types.Part(text="Inspect first customer")])),
                pack_content(original),
            ]})
            # communicate() has reaped process A. Only now may process B start.
            assert stored["interrupted"] and stored["physical_model_requests"] == 0
            assert stored["history_entries"] == 3
            assert limits.server_invocations == 1
            assert lab.request_targets == ["/v1/customers"]
            resumed = await child(base | {"phase": "resume", "oracle": {
                "parts": parts, "tool_response": {"name": "inspect_customer_page",
                    "id": "restart-call-007", "response": observation},
            }})
            assert not resumed["interrupted"]
            assert resumed["physical_model_requests"] == resumed["model_requests"] == 1
            assert resumed["history_entries"] == 3
            assert stored["process_pid"] != resumed["process_pid"]
            assert stored["backend_pid"] != resumed["backend_pid"]
            assert stored["thread_id"] == resumed["thread_id"] == base["thread_id"]
            assert stored["schema"] == resumed["schema"] == "app"
            for result in (stored, resumed):
                assert result["strict_msgpack"] and result["unregistered_type_blocked"]
            # Assert actual server-side dispatch and lab HTTP observations, not
            # just a persisted counter from the graph's first process.
            assert limits.server_invocations == limits.lab_requests == 1
            assert lab.request_targets == ["/v1/customers"]

    with lab.serve() as lab_url:
        asyncio.run(exercise(lab_url))
