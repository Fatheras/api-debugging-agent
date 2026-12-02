"""Offline checks for bounded model-facing search_docs and read_evidence responses."""

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace

from google.genai import Client, types
from google.oauth2.credentials import Credentials
import httpx
from mcp.types import CallToolResult, Tool
import pytest

from api_debugger.config import LiveProbeSettings
from api_debugger.console_views import saved_artifacts
from api_debugger.investigation import (
    MODEL_READ_EVIDENCE_EXCERPT_BYTES,
    MODEL_SEARCH_MAX_BYTES,
    Counters,
    FixedEvidencePlan,
    InvestigationState,
    RunContext,
    build_report,
    investigation_graph,
    patch_declaration,
)
from api_debugger.live_probe import LocalAttemptLimits, model_client, pack_content
from api_debugger.schema_bridge import ToolCatalog, function_declaration

pytestmark = pytest.mark.offline

SNAPSHOT = "a" * 64
CANARY = "mcp-secret-canary-token-24chars"


def _settings(**overrides) -> LiveProbeSettings:
    values = dict(
        agent_model_id="stub-model",
        agent_model_api_version="v1",
        google_cloud_project="stub-project",
        google_cloud_location="global",
        langgraph_strict_msgpack="true",
        max_model_turns=8,
        max_tool_calls=12,
        max_trials=1,
        max_lab_http_requests=10,
        max_run_tokens=300_000,
        max_model_output_tokens=4_096,
        max_attempts_per_request=3,
        max_active_seconds=30,
        max_estimated_run_cost="0.30",
        probe_request_timeout_seconds=10,
        probe_input_token_allowance=64_000,
        probe_input_usd_per_million="0.75",
        probe_output_usd_per_million="3.75",
        probe_pricing_revision="vertex-gemini-3.8-flash-global-2026-11-29",
    )
    return LiveProbeSettings(**(values | overrides))


def _stub_client(settings: LiveProbeSettings, handler) -> Client:
    return model_client(
        settings,
        credentials=Credentials(token="nonbillable-test-token"),
        transport=httpx.MockTransport(handler),
    )


def _catalog() -> ToolCatalog:
    tools = [
        Tool(
            name="get_integration_context",
            inputSchema={
                "type": "object",
                "properties": {"integration_ref": {"type": "string"}},
                "required": ["integration_ref"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="get_request_details",
            inputSchema={
                "type": "object",
                "properties": {"request_ref": {"type": "string"}},
                "required": ["request_ref"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="search_docs",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "api_version": {"type": "string", "enum": ["v1", "v2"]},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        ),
        Tool(
            name="read_evidence",
            inputSchema={
                "type": "object",
                "properties": {
                    "evidence_ref": {"type": "string"},
                    "offset": {"type": "integer", "minimum": 0},
                },
                "required": ["evidence_ref"],
                "additionalProperties": False,
            },
        ),
    ]
    ordered = {tool.name: tool for tool in sorted(tools, key=lambda item: item.name)}
    return ToolCatalog(ordered, tuple(function_declaration(tool) for tool in ordered.values()), "stub-fp")


def _chunk_hit(cid: str, anchor: str, excerpt: str) -> dict[str, object]:
    return {
        "chunk_id": cid,
        "snapshot_id": SNAPSHOT,
        "title": "Customers API v1",
        "api_version": "v1",
        "source_path": "corpus/customers-v1.md",
        "source_revision": "customer-contract-v1",
        "section_anchor": anchor,
        "section": f"Section {anchor}",
        "excerpt": excerpt,
        "excerpt_truncated": False,
    }


def test_model_facing_retrieval_bounds_preserve_signatures_order_and_full_storage():
    sig1 = b"\x00\xff\x80turn1-thought\x01"
    sig2 = b"\x10\xfe\x42turn2-thought\x02"
    c1, c2, c3, c4, c5, c6 = (f"{idx}" * 64 for idx in range(1, 7))
    big_chunk_text = "A" * 1_300
    small_chunk_text = "B" * 240
    large_read_text = "R" * 5_000

    outbound: list[dict] = []

    class Session:
        async def call_tool(self, name: str, arguments: dict) -> CallToolResult:
            if name == "get_request_details":
                return CallToolResult(
                    content=[],
                    structuredContent={
                        "status": "ok",
                        "data": {"request_ref": arguments["request_ref"], "http_status": 200},
                        "evidence_refs": [arguments["request_ref"]],
                        "truncated": False,
                        "next_cursor": None,
                        "warnings": [],
                    },
                )
            if name == "search_docs":
                if "first" in arguments["query"]:
                    hits = [
                        _chunk_hit(c1, "#big-1", big_chunk_text),
                        _chunk_hit(c2, "#big-2", big_chunk_text),
                        _chunk_hit(c3, "#big-3", big_chunk_text),
                        _chunk_hit(c4, "#big-4", big_chunk_text),
                        _chunk_hit(c5, "#small-5", small_chunk_text),
                    ]
                else:
                    hits = [
                        _chunk_hit(c1, "#big-1", big_chunk_text),
                        _chunk_hit(c2, "#big-2", big_chunk_text),
                        _chunk_hit(c3, "#big-3", big_chunk_text),
                        _chunk_hit(c5, "#small-5", small_chunk_text),
                        _chunk_hit(c6, "#new-6", "C" * 300),
                    ]
                return CallToolResult(
                    content=[],
                    structuredContent={
                        "status": "ok",
                        "data": {"snapshot_id": SNAPSHOT, "results": hits},
                        "evidence_refs": [hit["chunk_id"] for hit in hits],
                        "truncated": False,
                        "next_cursor": None,
                        "warnings": [],
                    },
                )
            assert name == "read_evidence"
            ref = arguments["evidence_ref"]
            offset = arguments.get("offset", 0)
            if ref == "lab-demo:request:1":
                text = f'{{"request_ref":"lab-demo:request:1","secret":"{CANARY}"}}'
            elif ref == c5:
                text = small_chunk_text
            else:
                text = large_read_text[offset:]
            total = len(large_read_text) if ref == c1 else len(text)
            return CallToolResult(
                content=[],
                structuredContent={
                    "status": "ok",
                    "data": {
                        "excerpt": text,
                        "offset": offset,
                        "total_bytes": total,
                        "next_offset": None,
                    },
                    "evidence_refs": [ref],
                    "truncated": False,
                    "next_cursor": None,
                    "warnings": [],
                },
            )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        outbound.append(body)
        turn = len(outbound)
        if turn == 1:
            parts = [
                {"text": "Plan step 1", "thought": True},
                {
                    "functionCall": {"id": "req-1", "name": "get_request_details", "args": {"request_ref": "lab-demo:request:1"}},
                    "thoughtSignature": base64.b64encode(sig1).decode(),
                },
                {"functionCall": {"id": "sd-1", "name": "search_docs", "args": {"api_version": "v1", "query": "first query"}}},
            ]
        elif turn == 2:
            parts = [
                {
                    "functionCall": {"id": "sd-2", "name": "search_docs", "args": {"api_version": "v1", "query": "second query"}},
                    "thoughtSignature": base64.b64encode(sig2).decode(),
                },
                {"functionCall": {"id": "re-dup-req", "name": "read_evidence", "args": {"evidence_ref": "lab-demo:request:1"}}},
                {"functionCall": {"id": "re-dup-c5", "name": "read_evidence", "args": {"evidence_ref": c5}}},
                {"functionCall": {"id": "re-big-c1", "name": "read_evidence", "args": {"evidence_ref": c1}}},
            ]
        elif turn == 3:
            parts = [
                {"functionCall": {"id": "re-offset", "name": "read_evidence", "args": {"evidence_ref": c1, "offset": 2048}}},
            ]
        else:
            parts = [
                {
                    "functionCall": {
                        "id": "finish-1",
                        "name": "finish_investigation",
                        "args": {
                            "outcome_proposal": "diagnosis",
                            "explanation": "Diagnosed from bounded evidence.",
                            "evidence_refs": ["lab-demo:request:1", c1, c6],
                        },
                    },
                },
            ]
        return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}]})

    async def run():
        settings = _settings()
        client = _stub_client(settings, handler)
        try:
            context = RunContext(integration_ref="lab-demo", corpus_snapshot_id=SNAPSHOT, model_id="stub-model")
            state: InvestigationState = {
                "user_goal": "Customer updates missing.",
                "context": context,
                "provider_history": [pack_content(types.Content(role="user", parts=[types.Part(text="Customer updates missing.")]))],
                "accepted_action": None,
                "previous_actions": {},
                "evidence": {},
                "counters": Counters(),
                "terminal_reason": None,
                "action_trace": [],
                "evidence_received": [],
            }
            graph = investigation_graph(Session(), _catalog(), client, settings, LocalAttemptLimits(settings), context, CANARY)
            return build_report(await graph.ainvoke(state))
        finally:
            await client.aio.aclose()
            client.close()

    report = asyncio.run(run())
    assert report.status == "diagnosed"
    assert len(outbound) == 4

    # Turn 2 outbound preserves Turn 1 thought part, binary thoughtSignature, and function-call order.
    turn2_contents = outbound[1]["contents"]
    assert turn2_contents[1]["parts"][0] == {"text": "Plan step 1", "thought": True}
    assert base64.urlsafe_b64decode(turn2_contents[1]["parts"][1]["thoughtSignature"]) == sig1
    turn2_resps = [part["functionResponse"] for part in turn2_contents[2]["parts"]]
    assert [item["id"] for item in turn2_resps] == ["req-1", "sd-1"]
    sd1_obs = turn2_resps[1]["response"]["observation"]
    assert len(json.dumps(sd1_obs, ensure_ascii=True).encode()) <= MODEL_SEARCH_MAX_BYTES
    assert sd1_obs["evidence_refs"] == [c1, c2, c3, c4, c5]
    assert sd1_obs["data"]["results"][-1]["excerpt"] == small_chunk_text
    assert sd1_obs["data"]["results"][-1]["excerpt_truncated"] is False
    assert sd1_obs["data"]["results"][0]["excerpt_truncated"] is True

    # Turn 3 outbound preserves Turn 2 signature/order, deduplicates repeated search hits & full refs, bounds large read.
    turn3_contents = outbound[2]["contents"]
    assert turn3_contents[1] == turn2_contents[1]
    assert turn3_contents[2] == turn2_contents[2]
    assert base64.urlsafe_b64decode(turn3_contents[3]["parts"][0]["thoughtSignature"]) == sig2
    turn3_resps = [part["functionResponse"] for part in turn3_contents[4]["parts"]]
    assert [item["id"] for item in turn3_resps] == ["sd-2", "re-dup-req", "re-dup-c5", "re-big-c1"]

    sd2_obs = turn3_resps[0]["response"]["observation"]
    assert sd2_obs["evidence_refs"] == [c1, c2, c3, c5, c6]
    assert [hit.get("already_seen", False) for hit in sd2_obs["data"]["results"]] == [True, True, True, True, False]
    assert sd2_obs["data"]["results"][-1]["excerpt"] == "C" * 300

    dup_req_obs = turn3_resps[1]["response"]["observation"]
    assert dup_req_obs["data"]["already_seen"] is True
    assert dup_req_obs["evidence_refs"] == ["lab-demo:request:1"]
    assert CANARY not in json.dumps(dup_req_obs)

    dup_c5_obs = turn3_resps[2]["response"]["observation"]
    assert dup_c5_obs["data"]["already_seen"] is True
    assert dup_c5_obs["evidence_refs"] == [c5]

    big_c1_obs = turn3_resps[3]["response"]["observation"]
    assert len(big_c1_obs["data"]["excerpt"].encode("utf-8")) == MODEL_READ_EVIDENCE_EXCERPT_BYTES
    assert big_c1_obs["data"]["next_offset"] == MODEL_READ_EVIDENCE_EXCERPT_BYTES
    assert big_c1_obs["truncated"] is True

    # Turn 4 outbound confirms non-zero offset read_evidence still returns bounded excerpt (not already_seen stub).
    turn4_resp = outbound[3]["contents"][6]["parts"][0]["functionResponse"]
    assert turn4_resp["id"] == "re-offset"
    offset_obs = turn4_resp["response"]["observation"]
    assert offset_obs["data"].get("already_seen") is not True
    assert offset_obs["data"]["offset"] == 2048
    assert len(offset_obs["data"]["excerpt"].encode("utf-8")) == MODEL_READ_EVIDENCE_EXCERPT_BYTES
    assert offset_obs["data"]["next_offset"] == 2048 + MODEL_READ_EVIDENCE_EXCERPT_BYTES

    # Existing storage (evidence_received, citations, saved_artifacts) keeps full sanitized evidence and refs.
    assert report.evidence_received is not None
    stored_sd1 = next(item for item in report.evidence_received if item.tool == "search_docs")
    assert stored_sd1.observation["data"]["results"][0]["excerpt"] == big_chunk_text
    stored_big_read = [item for item in report.evidence_received if item.tool == "read_evidence"][2]
    assert stored_big_read.observation["data"]["excerpt"] == large_read_text
    assert all(CANARY not in json.dumps(item.observation) for item in report.evidence_received)

    artifacts = saved_artifacts(report, None)
    assert c1 in artifacts and c6 in artifacts and "lab-demo:request:1" in artifacts
    assert artifacts[c1][1]["excerpt"] == big_chunk_text


def test_fixed_workflow_bounds_model_facing_docs_while_retaining_full_receipt():
    c1, c2, c3, c4, c5 = (f"{idx}" * 64 for idx in range(1, 6))
    big_chunk_text = "X" * 1_400
    outbound: list[dict] = []

    class Session:
        async def call_tool(self, name: str, arguments: dict) -> CallToolResult:
            if name == "get_integration_context":
                return CallToolResult(
                    content=[],
                    structuredContent={
                        "status": "ok",
                        "data": {"integration_ref": "lab-demo"},
                        "evidence_refs": ["lab-demo:request:1"],
                        "truncated": False,
                        "next_cursor": None,
                        "warnings": [],
                    },
                )
            if name == "get_request_details":
                return CallToolResult(
                    content=[],
                    structuredContent={
                        "status": "ok",
                        "data": {"request_ref": "lab-demo:request:1", "http_status": 200},
                        "evidence_refs": ["lab-demo:request:1"],
                        "truncated": False,
                        "next_cursor": None,
                        "warnings": [],
                    },
                )
            hits = [
                _chunk_hit(c1, "#h1", big_chunk_text),
                _chunk_hit(c2, "#h2", big_chunk_text),
                _chunk_hit(c3, "#h3", big_chunk_text),
                _chunk_hit(c4, "#h4", big_chunk_text),
                _chunk_hit(c5, "#h5", big_chunk_text),
            ]
            return CallToolResult(
                content=[],
                structuredContent={
                    "status": "ok",
                    "data": {"snapshot_id": SNAPSHOT, "results": hits},
                    "evidence_refs": [c1, c2, c3, c4, c5],
                    "truncated": False,
                    "next_cursor": None,
                    "warnings": [],
                },
            )

    def handler(request: httpx.Request) -> httpx.Response:
        outbound.append(json.loads(request.content))
        return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [{
            "functionCall": {
                "id": "finish-fixed",
                "name": "finish_investigation",
                "args": {
                    "outcome_proposal": "diagnosis",
                    "explanation": "Fixed diagnosis.",
                    "evidence_refs": ["lab-demo:request:1", c1],
                },
            },
        }]}, "finishReason": "STOP"}]})

    async def run():
        settings = _settings()
        client = _stub_client(settings, handler)
        try:
            context = RunContext(
                integration_ref="lab-demo",
                corpus_snapshot_id=SNAPSHOT,
                model_id="stub-model",
                required_api_version="v1",
            )
            state: InvestigationState = {
                "user_goal": "Missing pagination.",
                "context": context,
                "provider_history": [pack_content(types.Content(role="user", parts=[types.Part(text="Missing pagination.")]))],
                "accepted_action": None,
                "previous_actions": {},
                "evidence": {},
                "counters": Counters(),
                "terminal_reason": None,
                "action_trace": [],
                "evidence_received": [],
            }
            plan = FixedEvidencePlan(observation="request", documentation_query="pagination", allow_followup=False)
            graph = investigation_graph(
                Session(), _catalog(), client, settings, LocalAttemptLimits(settings), context, CANARY,
                fixed_evidence=plan,
            )
            return build_report(await graph.ainvoke(state))
        finally:
            await client.aio.aclose()
            client.close()

    report = asyncio.run(run())
    assert report.status == "diagnosed"
    prefetched_text = outbound[0]["contents"][0]["parts"][1]["text"]
    model_docs = json.loads(prefetched_text.split("\n", 1)[1])["search_docs"]
    assert len(json.dumps(model_docs, ensure_ascii=True).encode()) <= MODEL_SEARCH_MAX_BYTES
    assert model_docs["evidence_refs"] == [c1, c2, c3, c4, c5]
    assert report.evidence_received is not None
    stored_docs = next(item for item in report.evidence_received if item.tool == "search_docs")
    assert stored_docs.observation["data"]["results"][0]["excerpt"] == big_chunk_text


def test_named_live_webhook_smoke_profile_keeps_total_limits():
    profile = Path("scripts/profile-live-webhook-smoke.sh").read_text(encoding="utf-8")
    env: dict[str, str] = {}
    for line in profile.splitlines():
        stripped = line.strip()
        if not stripped.startswith("export "):
            continue
        for token in stripped.removeprefix("export ").split():
            if "=" in token:
                key, value = token.split("=", 1)
                env[key] = value
    env["GOOGLE_CLOUD_PROJECT"] = "demo-project"
    settings = LiveProbeSettings(**env)
    assert settings.probe_input_token_allowance == 64_000
    assert settings.max_run_tokens == 300_000
    assert str(settings.max_estimated_run_cost) == "0.30"
    assert settings.max_model_turns == 15
    assert settings.max_tool_calls == 25
    assert settings.max_trials == 3
    assert settings.max_lab_http_requests == 100
    assert settings.max_attempts_per_request == 3
    assert settings.max_model_output_tokens == 4_096
    assert settings.artifact_backend == "local"


def test_patch_declaration_converts_const_branches_to_enum():
    schema = patch_declaration().parameters_json_schema
    assert schema is not None
    assert '"const"' not in json.dumps(schema)
    branches = schema["properties"]["changes"]["items"]["anyOf"]
    paths = [path for branch in branches for path in branch["properties"]["path"]["enum"]]
    assert paths == [
        "/pagination/records_path",
        "/pagination/continuation_token_field",
        "/pagination/cursor_parameter",
        "/pagination/max_requests",
        "/event_type",
    ]
