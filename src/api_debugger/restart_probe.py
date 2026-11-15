"""Explicit two-process live checkpoint probe; child secrets travel on stdin only."""
import asyncio
import json
import os
import sys
from uuid import UUID, uuid4

import httpx
import psycopg
from psycopg.conninfo import make_conninfo
from google.genai import types
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from api_debugger.accounting import PostgresAccounting
from api_debugger.config import LiveProbeSettings
from api_debugger.live_probe import (
    ProbeFailure, ProbeLimits, diagnostic_server, generate_once, model_client,
    pack_content, unpack_content,
)
from api_debugger.lab.customer_api import CustomerAPI
from api_debugger.schema_bridge import function_declaration
from api_debugger.probe_diagnostics import (
    CheckpointFailure, diagnostic_stage, error_code, failure_stage, STAGES, CODES,
)


@diagnostic_stage("child_bootstrap")
async def restart_child(payload, client_factory=model_client):
    if os.environ.get("LANGGRAPH_STRICT_MSGPACK") != "true":
        raise ProbeFailure("strict_environment_required")
    from api_debugger.checkpoint_probe import checkpoint_phase
    settings = LiveProbeSettings.model_validate(payload["settings"])
    store = PostgresAccounting(payload["database_url"], UUID(payload["run_id"]))
    with failure_stage("model_client"):
        client = client_factory(settings)

    async def generate(history, declaration, mode):
        config = types.GenerateContentConfig(
            tools=[types.Tool(function_declarations=[types.FunctionDeclaration.model_validate(declaration)])],
            tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(mode=mode)),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            automatic_continuation=False, candidate_count=1, max_output_tokens=settings.max_model_output_tokens,
        )
        # Direct dispatcher call: no Tenacity retry on this probe.
        return await generate_once(client, settings, None, history, config,
                                   accounting=store, attempt_id=uuid4())

    @diagnostic_stage("first_model_validation")
    async def first_model(state):
        with failure_stage("mcp_discovery"):
            async with httpx.AsyncClient(trust_env=False, timeout=settings.probe_request_timeout_seconds) as http_client:
                async with streamable_http_client(payload["mcp_url"], http_client=http_client) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools = (await session.list_tools()).tools
        if len(tools) != 1 or tools[0].name != "inspect_customer_page" or not tools[0].annotations.readOnlyHint:
            raise ProbeFailure("unexpected_tool")
        declaration = function_declaration(tools[0]).model_dump(mode="json", exclude_none=True)
        history = [unpack_content(item) for item in state["history"]]
        with failure_stage("first_model_request"):
            response = await generate(history, declaration, "ANY")
        original = response.candidates[0].content if response.candidates else None
        if original is None:
            raise ProbeFailure("missing_model_content")
        envelope = pack_content(original)
        if unpack_content(envelope) != original:
            raise ProbeFailure("history_roundtrip_failed")
        return {"history": [*state["history"], envelope], "declaration": declaration,
                "tool_schema": tools[0].inputSchema, "model_requests": 1}

    @diagnostic_stage("resume_validation")
    async def second_model(state):
        history = [unpack_content(item) for item in state["history"]]
        calls = [p.function_call for p in history[1].parts or [] if p.function_call]
        replies = [p.function_response for p in history[2].parts or [] if p.function_response]
        if len(calls) != 1 or len(replies) != 1 or (calls[0].id, calls[0].name) != (replies[0].id, replies[0].name):
            raise ProbeFailure("tool_correlation_failed")
        with failure_stage("second_model_request"):
            response = await generate(history, state["declaration"], "NONE")
        with failure_stage("final_validation"):
            content = response.candidates[0].content if response.candidates else None
            if content is None or any(p.function_call for p in content.parts or []):
                raise ProbeFailure("invalid_final_content")
            text = " ".join(p.text for p in content.parts or [] if p.text and not p.thought)
            observed = replies[0].response["data"]["first_customer_id"]
            if not observed or observed not in text:
                raise ProbeFailure("final_answer_not_grounded")

    try:
        result = await checkpoint_phase(
            payload["database_url"], payload["thread_id"], payload["phase"],
            mcp_url=payload["mcp_url"], run_id=payload["run_id"],
            initial_history=[pack_content(types.Content(role="user", parts=[types.Part(text=(
                "Call inspect_customer_page once with no arguments, then report first_customer_id exactly as observed."
            ))]))] if payload["phase"] == "store" else None,
            first_model=first_model, send_model=second_model,
        )
        return result | {"process_pid": os.getpid()}
    finally:
        await client.aio.aclose()
        client.close()


@diagnostic_stage("parent")
async def run_checkpoint_restart(settings, database_url, *, child_command=None, child_extra=None, lab=None):
    # Validate the complete two-turn allowance before creating a run or sending.
    with failure_stage("budget_validation"):
        ProbeLimits(settings)
    from datetime import datetime, timezone
    run_id, thread_id = uuid4(), "restart-" + uuid4().hex
    with failure_stage("postgres_connect"):
        database_url = make_conninfo(database_url, options="-c search_path=app", connect_timeout=5)
        conn = await psycopg.AsyncConnection.connect(database_url, autocommit=True)
    with failure_stage("postgres_schema"):
        async with conn:
            version = int((await (await conn.execute("SHOW server_version_num")).fetchone())[0])
            if version // 10000 != 16:
                raise ProbeFailure("postgres_16_required")
            await conn.execute("CREATE SCHEMA IF NOT EXISTS app")
            await conn.execute("REVOKE ALL ON SCHEMA app FROM PUBLIC")
    store = PostgresAccounting(database_url, run_id)
    with failure_stage("accounting_setup"):
        await store.setup()
    capped = settings.model_copy(update={"max_model_turns": 2, "max_attempts_per_request": 1})
    with failure_stage("run_creation"):
        await store.create_run(capped)
        saved = await store.get_run()
    command = child_command or [sys.executable, "-m", "api_debugger.restart_probe"]
    public_settings = LiveProbeSettings.model_validate(settings.model_dump(exclude={"checkpoint_database_url"}))
    base = {"database_url": database_url, "run_id": str(run_id), "thread_id": thread_id,
            "settings": public_settings.model_dump(mode="json")}

    async def child(phase, mcp_url):
        try:
            with failure_stage("store_process" if phase == "store" else "resume_process"):
                return await launch_child(phase, mcp_url)
        except CheckpointFailure as error:
            error.process = phase
            raise

    async def launch_child(phase, mcp_url):
        env = os.environ | {"LANGGRAPH_STRICT_MSGPACK": "true", "LANGSMITH_TRACING": "false",
                            "LANGCHAIN_TRACING_V2": "false"}
        process = await asyncio.create_subprocess_exec(*command, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            stdout, _ = await process.communicate(json.dumps(base | (child_extra or {}) |
                                                              {"phase": phase, "mcp_url": mcp_url}).encode())
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        stage = "store_process" if phase == "store" else "resume_process"
        try:
            result = json.loads(stdout)
        except (ValueError, UnicodeError):
            raise CheckpointFailure(stage, "child_failed" if process.returncode else "child_protocol_error") from None
        if process.returncode != 0:
            # Child output is untrusted. Only the closed diagnostic vocabulary crosses.
            detail = result.get("failure") if isinstance(result, dict) else None
            if (isinstance(detail, dict) and isinstance(detail.get("stage"), str)
                    and isinstance(detail.get("code"), str)
                    and detail["stage"] in STAGES and detail["code"] in CODES):
                raise CheckpointFailure(detail["stage"], detail["code"])
            raise CheckpointFailure(stage, "child_failed")
        if not isinstance(result, dict):
            raise CheckpointFailure(stage, "child_protocol_error")
        return result

    fixture = lab or CustomerAPI({
        None: {"customers": [{"id": "synthetic-101"}, {"id": "synthetic-205"}], "next_cursor": "page-2"},
        "page-2": {"customers": [{"id": "synthetic-309"}], "next_cursor": "page-3"},
        "page-3": {"customers": [{"id": "synthetic-412"}], "next_cursor": None},
    })
    active_stage, active_process = "local_services", "parent"
    try:
        async with asyncio.timeout((saved["deadline"] - datetime.now(timezone.utc)).total_seconds()):
            with fixture.serve() as lab_url:
                async with diagnostic_server(lab_url, ProbeLimits(settings), accounting=store) as mcp_url:
                    active_stage, active_process = "store_process", "store"
                    stored = await child("store", mcp_url)  # communicate reaps A before B can start.
                    if not stored["interrupted"] or stored["model_requests"] != 1:
                        raise ProbeFailure("checkpoint_store_failed")
                    active_stage, active_process = "resume_process", "resume"
                    resumed = await child("resume", mcp_url)
    except CheckpointFailure:
        raise
    except Exception as error:
        # Preserve the process even when the parent deadline cancels a child.
        raise CheckpointFailure(active_stage, error_code(error), active_process) from None
    with failure_stage("result_validation"):
        return await validate_result(store, stored, resumed, run_id, thread_id)


async def validate_result(store, stored, resumed, run_id, thread_id):
    total = await store.get_run()
    if (total["used_attempts"], total["used_tool_calls"], total["used_lab_requests"]) != (2, 1, 1):
        raise ProbeFailure("unexpected_request_counts")
    if stored["backend_pid"] == resumed["backend_pid"] or resumed["interrupted"] or resumed["model_requests"] != 2:
        raise ProbeFailure("restart_failed")
    return {"restart": "passed", "grounding": "passed", "history_roundtrip": "passed",
            "model_requests": total["used_attempts"], "tool_invocations": total["used_tool_calls"],
            "lab_requests": total["used_lab_requests"], "accounting": "durable",
            "run_id": str(run_id), "thread_id": thread_id, "phases": [stored, resumed]}


def manual_checkpoint_restart(settings):
    result = asyncio.run(run_checkpoint_restart(settings, settings.checkpoint_database_url.get_secret_value()))
    result.pop("phases")
    return result


if __name__ == "__main__":
    try:
        result = asyncio.run(restart_child(json.load(sys.stdin)))
    except Exception as error:
        failure = error if isinstance(error, CheckpointFailure) else CheckpointFailure("child_bootstrap", "unexpected_error")
        print(json.dumps({"failure": failure.public()}))
        sys.exit(1)
    print(json.dumps(result))
