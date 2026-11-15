"""Confirmed-stop checkpoint graph shared by local and explicit live probes."""

import os
from collections.abc import Awaitable, Callable
from typing import TypedDict

from api_debugger.live_probe import pack_content, unpack_content
from api_debugger.probe_diagnostics import diagnostic_stage, failure_stage


class ProbeState(TypedDict, total=False):
    history: list[str]
    model_requests: int
    run_id: str
    declaration: dict
    tool_schema: dict
    completed: bool


@diagnostic_stage("checkpoint_setup")
async def checkpoint_phase(
    database_url: str,
    thread_id: str,
    phase: str,
    *,
    mcp_url: str,
    initial_history: list[str] | None = None,
    send_model: Callable[[dict], Awaitable[None]],
    first_model=None,
    run_id: str | None = None,
) -> dict:
    """A completes observation then interrupts; B resumes without re-observing.

    The caller must wait for A to exit before starting B. Each call opens and
    closes its own PostgreSQL connection. Only primitive JSON envelopes enter
    graph state; provider objects are reconstructed at the model boundary.
    """
    if os.environ.get("LANGGRAPH_STRICT_MSGPACK") != "true":
        raise RuntimeError("strict msgpack must be set before child imports")

    from google.genai import types
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from langgraph.checkpoint.serde import _msgpack
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import Command, interrupt
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    import httpx

    if not _msgpack.STRICT_MSGPACK_ENABLED:
        raise RuntimeError("strict msgpack was not effective before import")

    @diagnostic_stage("tool_observation")
    async def observe(state: ProbeState):
        original = unpack_content(state["history"][-1])
        calls = [p.function_call for p in original.parts or [] if p.function_call]
        if len(calls) != 1 or calls[0].name != "inspect_customer_page" or calls[0].args not in ({}, None):
            raise RuntimeError("invalid synthetic tool call")
        call = calls[0]
        if "tool_schema" in state:
            import jsonschema
            jsonschema.validate(call.args or {}, state["tool_schema"])
        async with httpx.AsyncClient(trust_env=False, timeout=5) as http_client:
            async with streamable_http_client(mcp_url, http_client=http_client) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(call.name, arguments={})
        if result.isError or result.structuredContent is None:
            raise RuntimeError("diagnostic tool failed")
        response = types.Content(role="user", parts=[types.Part(
            function_response=types.FunctionResponse(
                id=call.id, name=call.name, response=result.structuredContent))])
        return {"history": [*state["history"], pack_content(response)]}

    def wait_for_restart(state: ProbeState):
        # Interrupt replay is deliberately free of HTTP/model side effects.
        if interrupt("observation saved; confirm old process stopped") is not True:
            raise RuntimeError("resume must explicitly confirm stopped process")
        return {}

    async def model_turn(state: ProbeState):
        await send_model(state)
        return {"model_requests": state.get("model_requests", 0) + 1, "completed": True}

    async with AsyncPostgresSaver.from_conn_string(
        database_url, serde=JsonPlusSerializer()
    ) as saver:
        with failure_stage("checkpoint_setup"):
            await saver.setup()
        builder = StateGraph(ProbeState)
        builder.add_node("observe", observe)
        builder.add_node("wait_for_restart", wait_for_restart)
        builder.add_node("model_turn", model_turn)
        if first_model is not None:
            builder.add_node("first_model", first_model)
            builder.add_edge(START, "first_model")
            builder.add_edge("first_model", "observe")
        else:
            builder.add_edge(START, "observe")
        builder.add_edge("observe", "wait_for_restart")
        builder.add_edge("wait_for_restart", "model_turn")
        builder.add_edge("model_turn", END)
        graph = builder.compile(checkpointer=saver)
        config = {"configurable": {"thread_id": thread_id}}
        # Test the actual serializer attached to the compiled graph's saver,
        # including any graph-generated narrow allowlist additions.
        serde = graph.checkpointer.serde
        with failure_stage("strict_serializer"):
            blocked = verify_unregistered_type_blocked(serde)
        before = await graph.aget_state(config)
        if phase == "store":
            if before.values or not initial_history:
                raise RuntimeError("store needs a fresh thread and initial history")
            with failure_stage("checkpoint_store"):
                result = await graph.ainvoke({"history": initial_history, "model_requests": 0, "run_id": run_id}, config)
            snapshot = await graph.aget_state(config)
            if snapshot.next != ("wait_for_restart",) or not result.get("__interrupt__"):
                raise RuntimeError("checkpoint did not interrupt")
            if len(snapshot.values["history"]) != 3:
                raise RuntimeError("tool response not checkpointed")
        elif phase == "resume":
            if before.values.get("run_id") != run_id:
                raise RuntimeError("saved run does not match resume run")
            if initial_history is not None or before.next != ("wait_for_restart",):
                raise RuntimeError("resume needs existing interrupted state, never a new seed")
            with failure_stage("checkpoint_resume"):
                result = await graph.ainvoke(Command(resume=True), config)
            snapshot = await graph.aget_state(config)
            if snapshot.next or not result.get("completed"):
                raise RuntimeError("graph did not complete")
        else:
            raise ValueError("unsupported phase")
        # These are facts from the connection held by this process, not parent state.
        async with saver.conn.cursor() as cursor:
            await cursor.execute("SELECT pg_backend_pid() AS pid, current_schema() AS schema")
            connection = await cursor.fetchone()
        return {"run_id": snapshot.values.get("run_id"), "phase": phase, "strict_msgpack": True, "unregistered_type_blocked": blocked,
                "backend_pid": connection["pid"], "schema": connection["schema"],
                "thread_id": thread_id, "model_requests": snapshot.values["model_requests"],
                "history_entries": len(snapshot.values["history"]),
                "interrupted": bool(snapshot.next)}


class HarmlessUnregistered:
    """A benign constructor marker, never added to any serializer allowlist."""

    reconstructions = 0

    def __init__(self, label: str):
        type(self).reconstructions += 1
        self.label = label

    def model_dump(self):
        return {"label": self.label}


def verify_unregistered_type_blocked(serde) -> bool:
    # Encode a supported extension shape referring to our harmless custom type.
    # The serializer may return inert kwargs when blocked, rather than raising.
    import ormsgpack
    from langgraph.checkpoint.serde.jsonplus import EXT_CONSTRUCTOR_KW_ARGS

    HarmlessUnregistered.reconstructions = 0
    payload = ormsgpack.packb(ormsgpack.Ext(
        EXT_CONSTRUCTOR_KW_ARGS,
        ormsgpack.packb((__name__, "HarmlessUnregistered", {"label": "canary"})),
    ))
    restored = serde.loads_typed(("msgpack", payload))
    if (isinstance(restored, HarmlessUnregistered)
            or HarmlessUnregistered.reconstructions != 0
            or restored != {"label": "canary"}):
        raise RuntimeError("unregistered constructor was not blocked")
    return True
