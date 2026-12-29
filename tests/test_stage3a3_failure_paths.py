"""Offline Stage 3A.3 mocked-transport failure-path regression tests.

Covers uncovered Stage 3A.3 scenarios without sockets, databases, cloud credentials,
or Vertex requests: invalid patch arguments, missing/wrong-version documentation,
corrected/repeated/exhausted proposal retries, unavailable delivery evidence leading
to insufficient_evidence, post-dispatch baseline drift in trial_node, and token/cost
plus pre-trial lab budget exhaustion.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from decimal import Decimal
import json
import logging
from typing import Any, Literal, cast

from google.genai import types
from google.oauth2.credentials import Credentials
import httpx
from mcp.types import CallToolResult, Tool
import pytest

from api_debugger.config import LiveProbeSettings
from api_debugger.evaluation_scoring import (
    Attempt, case_version, score_attempt, summarize_progression,
)
from api_debugger.evaluation_suite import build_fixture, load_suite
from api_debugger.investigation import (
    Counters,
    DocumentCitation,
    Evidence,
    EvidenceReceipt,
    InvestigationState,
    RunContext,
    build_report,
    investigation_graph,
)
from api_debugger.investigation_cli import DemoTransport
from api_debugger.lab.cases import SavedIntegration, load_saved_integration
from api_debugger.live_probe import LocalAttemptLimits, model_client, pack_content
from api_debugger.schema_bridge import ToolCatalog, function_declaration

pytestmark = pytest.mark.offline

SNAPSHOT = "a" * 64
CHUNK = "b" * 64
SECRET_CANARY = "mcp-secret-canary-token-32chars!!"
PROMPT_CANARY = "RAW_PROMPT_STAGE3A3_CANARY_4242"


def _settings(**overrides: Any) -> LiveProbeSettings:
    values: dict[str, Any] = dict(
        agent_model_id="gemini-3.8-flash",
        agent_model_api_version="v1",
        google_cloud_project="mock-project",
        google_cloud_location="global",
        langgraph_strict_msgpack="true",
        max_model_turns=4,
        max_tool_calls=4,
        max_trials=1,
        max_lab_http_requests=18,
        max_run_tokens=200_000,
        max_model_output_tokens=1_024,
        max_attempts_per_request=1,
        max_active_seconds=30,
        max_estimated_run_cost=Decimal("0.30"),
        probe_request_timeout_seconds=5,
        probe_input_token_allowance=45_000,
        probe_input_usd_per_million=Decimal("0.75"),
        probe_output_usd_per_million=Decimal("3.75"),
        probe_pricing_revision="mock-pricing-v1",
    )
    return LiveProbeSettings(**(values | overrides))


def _catalog(*names: str) -> ToolCatalog:
    tools: dict[str, Tool] = {}
    for name in names or ("read_evidence",):
        schema: dict[str, Any] = (
            {
                "type": "object",
                "properties": {"delivery_ref": {"type": "string"}},
                "required": ["delivery_ref"],
                "additionalProperties": False,
            }
            if name == "inspect_event_delivery"
            else {
                "type": "object",
                "properties": {"evidence_ref": {"type": "string"}},
                "required": ["evidence_ref"],
                "additionalProperties": False,
            }
        )
        tools[name] = Tool(name=name, description=f"Mock {name}", inputSchema=schema)
    return ToolCatalog(tools, tuple(function_declaration(t) for t in tools.values()), "fp-stage3a3")


class _UnusedSession:
    async def call_tool(self, name: str, args: dict[str, Any]) -> CallToolResult:
        pytest.fail(f"Unexpected MCP call {name}({args})")


def _evidence_ledger(
    *,
    obs_ref: str = "lab-demo:request:1",
    obs_via: str = "get_request_details",
    doc_version: Literal["v1", "v2"] = "v1",
    doc_snapshot: str = SNAPSHOT,
    include_obs: bool = True,
    include_doc: bool = True,
) -> dict[str, Evidence]:
    ledger: dict[str, Evidence] = {}
    if include_obs:
        ledger[obs_ref] = Evidence(evidence_ref=obs_ref, observed_via=obs_via)
    if include_doc:
        ledger[CHUNK] = Evidence(
            evidence_ref=CHUNK,
            observed_via="search_docs",
            document=DocumentCitation(
                chunk_id=CHUNK, snapshot_id=doc_snapshot, api_version=doc_version,
                source_path="corpus/customers.md", source_revision="rev1", section_anchor="#contract",
            ),
        )
    return ledger


def _initial_state(
    context: RunContext,
    evidence: dict[str, Evidence],
    *,
    goal: str = f"Customer sync issue {PROMPT_CANARY}",
    evidence_received: list[EvidenceReceipt] | None = None,
) -> InvestigationState:
    state: InvestigationState = {
        "user_goal": goal,
        "context": context,
        "provider_history": [pack_content(types.Content(
            role="user", parts=[types.Part(text=goal)],
        ))],
        "evidence": evidence,
        "previous_actions": {},
        "counters": Counters(),
        "action_trace": [],
        "terminal_reason": None,
        "accepted_action": None,
    }
    if evidence_received is not None:
        state["evidence_received"] = evidence_received
    return state


def _scripted_transport(
    replies: list[list[dict[str, Any]]],
    outbound: list[dict[str, Any]],
    *,
    usage: dict[str, int] | None = None,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        outbound.append(json.loads(request.content))
        parts = replies[len(outbound) - 1]
        payload: dict[str, Any] = {
            "candidates": [{
                "content": {"role": "model", "parts": parts},
                "finishReason": "STOP",
            }],
        }
        if usage is not None:
            payload["usageMetadata"] = usage
        return httpx.Response(200, json=payload)

    return httpx.MockTransport(handler)


def _patch_args(
    revision: str,
    changes: list[dict[str, Any]],
    refs: list[str],
    *,
    explanation: str = "Adjust configuration to match observed contract.",
    expected_effect: str = "Sync imports all expected records.",
) -> dict[str, Any]:
    return {
        "base_config_revision": revision,
        "changes": changes,
        "evidence_refs": refs,
        "explanation": explanation,
        "expected_effect": expected_effect,
    }


def _attempt_from_report(case_id: str, report: Any, *, integration_ref: str = "lab-demo") -> Attempt:
    suite = load_suite()
    case, = suite.select(ids=[case_id])
    return Attempt(
        attempt_id=f"att-{case_id}-3a3",
        case_id=case.id,
        case_version=case_version(suite, case),
        fixture_version="fv-3a3",
        category=case.category,
        split=case.split,
        workflow="adaptive",
        trial=1,
        integration_ref=integration_ref,
        investigation=report,
    )


@pytest.mark.parametrize(
    "case,expected_code",
    [
        ("empty_diff_events", "EMPTY_DIFF"),
        ("empty_diff_pagination", "EMPTY_DIFF"),
        ("out_of_range_max_requests", "INVALID_PATCH"),
        ("invalid_selector_pattern", "INVALID_PATCH"),
        ("empty_evidence_refs", "INVALID_PATCH"),
        ("duplicate_patch_path_pagination", "DUPLICATE_PATCH_PATH"),
        ("missing_doc_obs_only", "PATCH_REQUIRES_SCOPED_EVIDENCE"),
        ("missing_obs_doc_only", "PATCH_REQUIRES_SCOPED_EVIDENCE"),
        ("wrong_doc_api_version", "PATCH_REQUIRES_SCOPED_EVIDENCE"),
    ],
)
def test_invalid_patch_arguments_and_missing_or_wrong_version_docs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case: str,
    expected_code: str,
) -> None:
    caplog.set_level(logging.INFO, logger="api_debugger.investigation")
    if case == "empty_diff_events":
        saved = load_saved_integration("lab-demo", "events")
        intended_event: str | None = "customer.created"
        obs_ref, obs_via = "lab-demo:delivery:1", "inspect_event_delivery"
        changes: list[dict[str, Any]] = [{"path": "/event_type", "value": "customer.created"}]
        refs = [obs_ref, CHUNK]
        doc_version: Literal["v1", "v2"] = "v1"
    elif case == "wrong_doc_api_version":
        saved = load_saved_integration("lab-demo", "version")
        intended_event = None
        obs_ref, obs_via = "lab-demo:request:1", "get_request_details"
        changes = [{"path": "/pagination/records_path", "value": "data.customers"}]
        refs = [obs_ref, CHUNK]
        doc_version = "v1"  # version fixture requires v2
    else:
        saved = load_saved_integration("lab-demo", "pagination")
        intended_event = None
        obs_ref, obs_via = "lab-demo:request:1", "get_request_details"
        doc_version = "v1"
        refs = [obs_ref, CHUNK]
        if case == "empty_diff_pagination":
            changes = [{"path": "/pagination/max_requests", "value": saved.config.pagination.max_requests}]
        elif case == "out_of_range_max_requests":
            changes = [{"path": "/pagination/max_requests", "value": 0}]
        elif case == "invalid_selector_pattern":
            changes = [{"path": "/pagination/records_path", "value": "data..customers"}]
        elif case == "empty_evidence_refs":
            changes = [{"path": "/pagination/continuation_token_field", "value": "next_cursor"}]
            refs = []
        elif case == "duplicate_patch_path_pagination":
            changes = [
                {"path": "/pagination/continuation_token_field", "value": "next_cursor"},
                {"path": "/pagination/continuation_token_field", "value": "cursor_next"},
            ]
        elif case == "missing_doc_obs_only":
            changes = [{"path": "/pagination/continuation_token_field", "value": "next_cursor"}]
            refs = [obs_ref]
        else:
            changes = [{"path": "/pagination/continuation_token_field", "value": "next_cursor"}]
            refs = [CHUNK]

    original_revision = saved.revision
    original_config = saved.config.model_dump(mode="json")

    def unexpected_trial(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("Rejected proposal reached run_trial")

    monkeypatch.setattr("api_debugger.investigation.run_trial", unexpected_trial)
    evidence = _evidence_ledger(obs_ref=obs_ref, obs_via=obs_via, doc_version=doc_version)
    context = RunContext(
        integration_ref=saved.integration_ref,
        corpus_snapshot_id=SNAPSHOT,
        model_id="gemini-3.8-flash",
        agent_backend="live",
        fixture=saved.fixture,
        baseline_revision=saved.revision,
        required_api_version=saved.config.pagination.api_version,
        expected_event=intended_event,  # type: ignore[arg-type]
    )
    settings = _settings(max_model_turns=1)
    outbound: list[dict[str, Any]] = []
    client = model_client(
        settings,
        credentials=Credentials(token="mock-auth-canary"),
        transport=_scripted_transport(
            [[DemoTransport.call("propose_config_patch", _patch_args(saved.revision, changes, refs), "p1")]],
            outbound,
        ),
    )
    graph = investigation_graph(
        _UnusedSession(), _catalog(), client, settings, LocalAttemptLimits(settings),  # type: ignore[arg-type]
        context, SECRET_CANARY, saved,
    )
    try:
        report = build_report(cast(InvestigationState, asyncio.run(
            graph.ainvoke(_initial_state(context, evidence)),
        )))
    finally:
        client.close()

    assert len(outbound) == 1
    assert report.action_trace[-1].action == "propose_config_patch"
    assert report.action_trace[-1].outcome == expected_code
    assert report.counters.trial_attempts == 0
    assert report.counters.trial_http_attempts == 0
    assert report.proposals == []
    assert report.trials == []
    assert saved.revision == original_revision
    assert saved.config.model_dump(mode="json") == original_config
    # Authorized evidence remains inspectable on the report even after rejection.
    citation_refs = {item.evidence_ref for item in report.citations}
    assert citation_refs == {obs_ref, CHUNK}
    assert report.terminal_reason == "budget_exhausted"
    assert report.model_dispatch_diagnostics is not None
    assert len(report.model_dispatch_diagnostics) == 2
    first_diag, second_diag = report.model_dispatch_diagnostics
    assert first_diag.reserved is True
    assert first_diag.dispatched is True
    assert first_diag.response_received is True
    assert first_diag.refusal_code is None
    assert second_diag.reserved is False
    assert second_diag.dispatched is False
    assert second_diag.response_received is False
    assert second_diag.refusal_code == "budget_exhausted"
    assert report.model_input_diagnostic == second_diag
    diag_and_logs = (
        first_diag.model_dump_json() + second_diag.model_dump_json() + json.dumps(caplog.messages)
    )
    for canary in (PROMPT_CANARY, SECRET_CANARY, "mock-auth-canary", obs_ref, CHUNK):
        assert canary not in diag_and_logs


def test_rejected_proposal_retries_terminate_on_repeat_and_exhausted_model_turns() -> None:
    saved = load_saved_integration("lab-demo", "pagination")
    evidence = _evidence_ledger()
    context = RunContext(
        integration_ref=saved.integration_ref,
        corpus_snapshot_id=SNAPSHOT,
        model_id="gemini-3.8-flash",
        agent_backend="live",
        fixture=saved.fixture,
        baseline_revision=saved.revision,
        required_api_version=saved.config.pagination.api_version,
    )
    noop = _patch_args(saved.revision, [{"path": "/pagination/max_requests", "value": 3}], ["lab-demo:request:1", CHUNK])
    bad_range = _patch_args(saved.revision, [{"path": "/pagination/max_requests", "value": 0}], ["lab-demo:request:1", CHUNK])

    # Subcase A: repeating the exact same rejected proposal terminates with repeated_action.
    settings_a = _settings(max_model_turns=4)
    outbound_a: list[dict[str, Any]] = []
    client_a = model_client(
        settings_a,
        credentials=Credentials(token="mock-auth"),
        transport=_scripted_transport(
            [
                [DemoTransport.call("propose_config_patch", noop, "p1")],
                [DemoTransport.call("propose_config_patch", noop, "p2")],
            ],
            outbound_a,
        ),
    )
    graph_a = investigation_graph(
        _UnusedSession(), _catalog(), client_a, settings_a, LocalAttemptLimits(settings_a),  # type: ignore[arg-type]
        context, SECRET_CANARY, saved,
    )
    try:
        report_a = build_report(cast(InvestigationState, asyncio.run(
            graph_a.ainvoke(_initial_state(context, evidence)),
        )))
    finally:
        client_a.close()

    assert len(outbound_a) == 2
    turn2_fb = outbound_a[1]["contents"][-1]["parts"][0]["functionResponse"]
    assert turn2_fb["id"] == "p1"
    assert turn2_fb["response"] == {"status": "failed", "error": {"type": "EMPTY_DIFF"}}
    assert report_a.status == "partial"
    assert report_a.terminal_reason == "repeated_action"
    assert report_a.counters.model_attempts == 2
    assert report_a.counters.trial_attempts == 0
    assert report_a.proposals == []
    assert report_a.trials == []

    # Subcase B: distinct invalid proposals exhaust max_model_turns=2 before turn 3 dispatches.
    settings_b = _settings(max_model_turns=2)
    outbound_b: list[dict[str, Any]] = []
    client_b = model_client(
        settings_b,
        credentials=Credentials(token="mock-auth"),
        transport=_scripted_transport(
            [
                [DemoTransport.call("propose_config_patch", bad_range, "p1")],
                [DemoTransport.call("propose_config_patch", noop, "p2")],
            ],
            outbound_b,
        ),
    )
    graph_b = investigation_graph(
        _UnusedSession(), _catalog(), client_b, settings_b, LocalAttemptLimits(settings_b),  # type: ignore[arg-type]
        context, SECRET_CANARY, saved,
    )
    try:
        report_b = build_report(cast(InvestigationState, asyncio.run(
            graph_b.ainvoke(_initial_state(context, evidence)),
        )))
    finally:
        client_b.close()

    assert len(outbound_b) == 2
    fb_b = outbound_b[1]["contents"][-1]["parts"][0]["functionResponse"]
    assert fb_b["id"] == "p1"
    assert fb_b["response"] == {"status": "failed", "error": {"type": "INVALID_PATCH"}}
    assert report_b.status == "partial"
    assert report_b.terminal_reason == "budget_exhausted"
    assert report_b.model_error == "budget_exhausted"
    assert report_b.counters.model_attempts == 2
    assert report_b.counters.trial_attempts == 0
    assert report_b.model_dispatch_diagnostics is not None
    assert len(report_b.model_dispatch_diagnostics) == 3
    assert report_b.model_dispatch_diagnostics[0].dispatched is True
    assert report_b.model_dispatch_diagnostics[1].dispatched is True
    refused = report_b.model_dispatch_diagnostics[2]
    assert refused.reserved is False
    assert refused.dispatched is False
    assert refused.response_received is False
    assert refused.refusal_code == "budget_exhausted"
    assert report_b.model_input_diagnostic == refused

    suite = load_suite()
    case, = suite.select(ids=["pg-first-batch"])
    attempt = _attempt_from_report(case.id, report_b)
    scored = score_attempt(attempt, case, None)
    assert scored["verified_resolution"] is False
    assert scored["false_resolution"] is False
    prog = summarize_progression(suite, [attempt], report_model={"mode": "live"}, apply_enabled=True)
    row = prog["by_workflow"]["adaptive"]
    assert row["run_level"]["proposed_changes"]["runs_with_proposal_call"] == 1
    assert row["run_level"]["accepted_proposals"] == 0
    assert row["run_level"]["passing_candidate_trials"] == 0
    assert row["run_level"]["applies"]["value"] == 0
    assert row["run_level"]["verified_resolutions"]["value"] == 0
    assert row["action_level"]["proposal_calls"] == 2
    assert row["action_level"]["proposal_retries"] == 1
    assert row["action_level"]["argument_errors"] == {
        "total": 1,
        "by_action_and_code": {"propose_config_patch:INVALID_PATCH": 1},
    }


@pytest.mark.parametrize("attempt_patch", [True, False])
def test_unavailable_delivery_evidence_leads_to_partial_insufficient_evidence(
    monkeypatch: pytest.MonkeyPatch,
    attempt_patch: bool,
) -> None:
    suite = load_suite()
    case, = suite.select(ids=["amb-no-update-receipts"])
    saved = build_fixture(suite.fixtures[case.fixture], "lab-demo")
    evidence = _evidence_ledger(include_obs=False, include_doc=True)
    context = RunContext(
        integration_ref=saved.integration_ref,
        corpus_snapshot_id=SNAPSHOT,
        model_id="gemini-3.8-flash",
        agent_backend="live",
        fixture=saved.fixture,
        baseline_revision=saved.revision,
        required_api_version=saved.config.pagination.api_version,
        expected_event=case.intended_event,
    )

    class _UnavailableDeliverySession:
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
            assert name == "inspect_event_delivery"
            assert arguments == {"delivery_ref": "lab-demo:delivery:missing"}
            return CallToolResult(
                isError=True,
                content=[],
                structuredContent={"status": "failed", "error": {"type": "NOT_FOUND", "detail": SECRET_CANARY}},
            )

    def unexpected_trial(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("Unavailable evidence must not trigger a trial")

    monkeypatch.setattr("api_debugger.investigation.run_trial", unexpected_trial)
    finish_call = DemoTransport.call(
        "finish_investigation",
        {
            "outcome_proposal": "insufficient_evidence",
            "explanation": f"Delivery receipt unavailable ({SECRET_CANARY}); cannot verify topic filtering.",
            "evidence_refs": [CHUNK],
            "unresolved_questions": ["Did upstream emit customer.updated?"],
        },
        "finish",
    )
    replies: list[list[dict[str, Any]]] = [
        [DemoTransport.call("inspect_event_delivery", {"delivery_ref": "lab-demo:delivery:missing"}, "deliv")],
    ]
    if attempt_patch:
        replies.append([DemoTransport.call(
            "propose_config_patch",
            _patch_args(
                saved.revision,
                [{"path": "/event_type", "value": "customer.updated"}],
                ["lab-demo:delivery:missing", CHUNK],
            ),
            "p-missing",
        )])
    replies.append([finish_call])

    settings = _settings(max_model_turns=4, max_tool_calls=2)
    outbound: list[dict[str, Any]] = []
    client = model_client(
        settings,
        credentials=Credentials(token="mock-auth"),
        transport=_scripted_transport(replies, outbound),
    )
    graph = investigation_graph(
        _UnavailableDeliverySession(), _catalog("inspect_event_delivery"), client, settings,  # type: ignore[arg-type]
        LocalAttemptLimits(settings), context, SECRET_CANARY, saved,
    )
    try:
        report = build_report(cast(InvestigationState, asyncio.run(
            graph.ainvoke(_initial_state(context, evidence)),
        )))
    finally:
        client.close()

    assert SECRET_CANARY not in report.model_dump_json()
    assert report.status == "partial"
    assert report.terminal_reason == "insufficient_evidence"
    assert report.summary == "Delivery receipt unavailable ([redacted]); cannot verify topic filtering."
    assert report.unresolved_questions == ["Did upstream emit customer.updated?"]
    assert [item.evidence_ref for item in report.citations] == [CHUNK]
    assert report.counters.trial_attempts == 0
    assert report.proposals == []
    assert report.action_trace[0].action == "inspect_event_delivery"
    assert report.action_trace[0].outcome == "MCP_TOOL_ERROR"
    if attempt_patch:
        assert report.action_trace[1].outcome == "UNOBSERVED_EVIDENCE"
        patch_fb = outbound[2]["contents"][-1]["parts"][0]["functionResponse"]
        assert patch_fb["response"] == {"status": "failed", "error": {"type": "UNOBSERVED_EVIDENCE"}}
    attempt = _attempt_from_report(case.id, report)
    scored = score_attempt(attempt, case, None)
    assert scored["verified_resolution"] is None
    assert scored["false_resolution"] is False
    assert scored["clarification_or_escalation"] is (not attempt_patch)


def test_trial_node_refuses_stale_baseline_changed_after_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = load_saved_integration("lab-demo", "pagination")
    drifted = replace(saved, revision_override="9" * 64)
    calls = 0

    def load_drifted(_ref: str, _fix: Any) -> SavedIntegration:
        nonlocal calls
        calls += 1
        return drifted

    def unexpected_trial(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("Stale baseline must not reach run_trial")

    monkeypatch.setattr("api_debugger.investigation.run_trial", unexpected_trial)
    evidence = _evidence_ledger()
    context = RunContext(
        integration_ref=saved.integration_ref,
        corpus_snapshot_id=SNAPSHOT,
        model_id="gemini-3.8-flash",
        agent_backend="live",
        fixture=saved.fixture,
        baseline_revision=saved.revision,
        required_api_version=saved.config.pagination.api_version,
    )
    settings = _settings(max_model_turns=2)
    outbound: list[dict[str, Any]] = []
    client = model_client(
        settings,
        credentials=Credentials(token="mock-auth"),
        transport=_scripted_transport(
            [[DemoTransport.call(
                "propose_config_patch",
                _patch_args(
                    saved.revision,
                    [{"path": "/pagination/continuation_token_field", "value": "next_cursor"}],
                    ["lab-demo:request:1", CHUNK],
                ),
                "p-drift",
            )]],
            outbound,
        ),
    )
    graph = investigation_graph(
        _UnusedSession(), _catalog(), client, settings, LocalAttemptLimits(settings),  # type: ignore[arg-type]
        context, SECRET_CANARY, saved, load_integration=load_drifted,
    )
    try:
        report = build_report(cast(InvestigationState, asyncio.run(
            graph.ainvoke(_initial_state(context, evidence)),
        )))
    finally:
        client.close()

    assert calls == 1
    assert report.status == "partial"
    assert report.terminal_reason == "trial_failed"
    assert report.action_trace[-1].action == "verify_candidate"
    assert report.action_trace[-1].outcome == "failed"
    assert report.trials == []
    assert report.counters.trial_attempts == 0
    assert report.counters.trial_http_attempts == 0
    suite = load_suite()
    case, = suite.select(ids=["pg-first-batch"])
    scored = score_attempt(_attempt_from_report(case.id, report), case, None)
    assert scored["verified_resolution"] is False
    assert scored["false_resolution"] is False


@pytest.mark.parametrize("exhaust_kind", ["tokens", "cost"])
def test_run_token_and_cost_exhaustion_block_second_model_dispatch(exhaust_kind: str) -> None:
    base = _settings()
    probe_limits = LocalAttemptLimits(base)
    settings = _settings(
        max_model_turns=3,
        max_run_tokens=probe_limits.per_request_tokens if exhaust_kind == "tokens" else 400_000,
        max_estimated_run_cost=probe_limits.per_request_cost if exhaust_kind == "cost" else Decimal("1.00"),
    )
    limits = LocalAttemptLimits(settings)

    class _ReceiptSession:
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
            assert name == "read_evidence"
            assert arguments == {"evidence_ref": "lab-demo:request:1"}
            return CallToolResult(content=[], structuredContent={
                "status": "ok",
                "data": {"excerpt": "Observed customer request", "route": "/v1/customers", "http_status": 200},
                "evidence_refs": ["lab-demo:request:1"],
            })

    context = RunContext(
        integration_ref="lab-demo",
        corpus_snapshot_id=SNAPSHOT,
        model_id="gemini-3.8-flash",
        agent_backend="live",
    )
    outbound: list[dict[str, Any]] = []
    client = model_client(
        settings,
        credentials=Credentials(token="mock-auth"),
        # Omit usageMetadata so conservative full per_request reservation stays charged.
        transport=_scripted_transport(
            [[DemoTransport.call("read_evidence", {"evidence_ref": "lab-demo:request:1"}, "r1")]],
            outbound,
            usage=None,
        ),
    )
    graph = investigation_graph(
        _ReceiptSession(), _catalog("read_evidence"), client, settings, limits, context, SECRET_CANARY,  # type: ignore[arg-type]
    )
    try:
        report = build_report(cast(InvestigationState, asyncio.run(
            graph.ainvoke(_initial_state(context, {}, evidence_received=[])),
        )))
    finally:
        client.close()

    assert len(outbound) == 1
    assert report.terminal_reason == "budget_exhausted"
    assert report.model_error == "budget_exhausted"
    assert report.counters.model_attempts == 1
    assert report.counters.tokens_charged == limits.per_request_tokens
    assert report.counters.estimated_cost_reserved_usd == limits.per_request_cost
    assert report.model_dispatch_diagnostics is not None
    assert len(report.model_dispatch_diagnostics) == 2
    first, second = report.model_dispatch_diagnostics
    assert first.reserved is True and first.dispatched is True and first.response_received is True
    assert second.reserved is False and second.dispatched is False and second.response_received is False
    assert second.refusal_code == "budget_exhausted"
    assert report.model_input_diagnostic == second
    if exhaust_kind == "tokens":
        assert second.remaining_tokens == 0
        assert second.remaining_cost_usd > 0
    else:
        assert second.remaining_cost_usd == Decimal(0)
        assert second.remaining_tokens > 0
    assert report.evidence_received is not None
    assert len(report.evidence_received) == 1
    assert report.evidence_received[0].first_model_attempt is None


def test_lab_budget_exhausted_before_trial_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    saved = load_saved_integration("lab-demo", "pagination")
    settings = _settings(max_model_turns=1, max_lab_http_requests=1)
    limits = LocalAttemptLimits(settings)
    limits.reserve_lab()  # Lab budget is already spent before trial_node runs.

    def unexpected_trial(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("Exhausted lab budget must not enter run_trial")

    monkeypatch.setattr("api_debugger.investigation.run_trial", unexpected_trial)
    context = RunContext(
        integration_ref=saved.integration_ref,
        corpus_snapshot_id=SNAPSHOT,
        model_id="gemini-3.8-flash",
        agent_backend="live",
        fixture=saved.fixture,
        baseline_revision=saved.revision,
        required_api_version=saved.config.pagination.api_version,
    )
    outbound: list[dict[str, Any]] = []
    client = model_client(
        settings,
        credentials=Credentials(token="mock-auth"),
        transport=_scripted_transport(
            [[DemoTransport.call(
                "propose_config_patch",
                _patch_args(
                    saved.revision,
                    [{"path": "/pagination/continuation_token_field", "value": "next_cursor"}],
                    ["lab-demo:request:1", CHUNK],
                ),
                "p-lab",
            )]],
            outbound,
        ),
    )
    graph = investigation_graph(
        _UnusedSession(), _catalog(), client, settings, limits, context, SECRET_CANARY, saved,  # type: ignore[arg-type]
    )
    try:
        report = build_report(cast(InvestigationState, asyncio.run(
            graph.ainvoke(_initial_state(context, _evidence_ledger())),
        )))
    finally:
        client.close()

    assert len(outbound) == 1
    assert report.terminal_reason == "budget_exhausted"
    assert report.action_trace[-1].action == "verify_candidate"
    assert report.action_trace[-1].outcome == "failed"
    assert report.trials == []
    assert report.counters.trial_attempts == 0
    assert report.counters.trial_http_attempts == 0
    assert report.counters.lab_http_attempts_reserved == 1
