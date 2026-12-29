"""Stage 3A.3 mocked-transport failure-path tests exercising real loopback HTTP trials."""

from __future__ import annotations

import asyncio
from decimal import Decimal
import json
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
    InvestigationState,
    RunContext,
    build_report,
    investigation_graph,
)
from api_debugger.investigation_cli import DemoTransport
from api_debugger.lab.cases import load_saved_integration
from api_debugger.live_probe import LocalAttemptLimits, model_client, pack_content
from api_debugger.schema_bridge import ToolCatalog, function_declaration

pytestmark = pytest.mark.integration

SNAPSHOT = "a" * 64
CHUNK = "b" * 64
SECRET_CANARY = "mcp-secret-canary-token-32chars!!"


def _settings(**overrides: Any) -> LiveProbeSettings:
    values: dict[str, Any] = dict(
        agent_model_id="gemini-3.8-flash",
        agent_model_api_version="v1",
        google_cloud_project="mock-project",
        google_cloud_location="global",
        langgraph_strict_msgpack="true",
        max_model_turns=4,
        max_tool_calls=4,
        max_trials=2,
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


def _unused_catalog() -> ToolCatalog:
    tool = Tool(
        name="read_evidence",
        description="Unused mock tool",
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
    )
    return ToolCatalog({tool.name: tool}, (function_declaration(tool),), "fp-stage3a3-int")


class _UnusedSession:
    async def call_tool(self, name: str, args: dict[str, Any]) -> CallToolResult:
        pytest.fail(f"Unexpected MCP call {name}({args})")


def _evidence(obs_ref: str, *, doc_version: Literal["v1", "v2"] = "v1") -> dict[str, Evidence]:
    return {
        obs_ref: Evidence(evidence_ref=obs_ref, observed_via="get_request_details"),
        CHUNK: Evidence(
            evidence_ref=CHUNK,
            observed_via="search_docs",
            document=DocumentCitation(
                chunk_id=CHUNK, snapshot_id=SNAPSHOT, api_version=doc_version,
                source_path="corpus/customers.md", source_revision="rev1", section_anchor="#contract",
            ),
        ),
    }


def _initial_state(context: RunContext, evidence: dict[str, Evidence], goal: str) -> InvestigationState:
    return {
        "user_goal": goal,
        "context": context,
        "provider_history": [pack_content(types.Content(role="user", parts=[types.Part(text=goal)]))],
        "evidence": evidence,
        "previous_actions": {},
        "counters": Counters(),
        "action_trace": [],
        "terminal_reason": None,
        "accepted_action": None,
    }


def _scripted_transport(
    replies: list[list[dict[str, Any]]],
    outbound: list[dict[str, Any]],
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        outbound.append(json.loads(request.content))
        return httpx.Response(200, json={
            "candidates": [{
                "content": {"role": "model", "parts": replies[len(outbound) - 1]},
                "finishReason": "STOP",
            }],
        })

    return httpx.MockTransport(handler)


def _patch(revision: str, changes: list[dict[str, Any]], obs_ref: str) -> dict[str, Any]:
    return {
        "base_config_revision": revision,
        "changes": changes,
        "evidence_refs": [obs_ref, CHUNK],
        "explanation": "Synthetic test patch against observed response.",
        "expected_effect": "Test candidate behavior over loopback HTTP.",
    }


def _attempt(case_id: str, report: Any, integration_ref: str) -> Attempt:
    suite = load_suite()
    case, = suite.select(ids=[case_id])
    return Attempt(
        attempt_id=f"att-{case_id}-3a3-int",
        case_id=case.id,
        case_version=case_version(suite, case),
        fixture_version="fv-3a3-int",
        category=case.category,
        split=case.split,
        workflow="adaptive",
        trial=1,
        integration_ref=integration_ref,
        investigation=report,
    )


def test_invalid_proposal_corrected_retry_passes_real_trial() -> None:
    saved = load_saved_integration("lab-demo", "pagination")
    original_revision = saved.revision
    obs_ref = "lab-demo:request:1"
    context = RunContext(
        integration_ref=saved.integration_ref,
        corpus_snapshot_id=SNAPSHOT,
        model_id="gemini-3.8-flash",
        agent_backend="live",
        fixture=saved.fixture,
        baseline_revision=saved.revision,
        required_api_version=saved.config.pagination.api_version,
    )
    bad = _patch(
        saved.revision,
        [
            {"path": "/pagination/continuation_token_field", "value": "next_cursor"},
            {"path": "/pagination/continuation_token_field", "value": "cursor_next"},
        ],
        obs_ref,
    )
    fixed = _patch(
        saved.revision,
        [{"path": "/pagination/continuation_token_field", "value": "next_cursor"}],
        obs_ref,
    )
    settings = _settings(max_model_turns=2, max_trials=1, max_lab_http_requests=6)
    outbound: list[dict[str, Any]] = []
    client = model_client(
        settings,
        credentials=Credentials(token="mock-auth"),
        transport=_scripted_transport(
            [
                [DemoTransport.call("propose_config_patch", bad, "p-bad")],
                [DemoTransport.call("propose_config_patch", fixed, "p-ok")],
            ],
            outbound,
        ),
    )
    graph = investigation_graph(
        _UnusedSession(), _unused_catalog(), client, settings, LocalAttemptLimits(settings),  # type: ignore[arg-type]
        context, SECRET_CANARY, saved,
    )
    try:
        report = build_report(cast(InvestigationState, asyncio.run(
            graph.ainvoke(_initial_state(context, _evidence(obs_ref), "Pagination stops early")),
        )))
    finally:
        client.close()

    assert len(outbound) == 2
    fb = outbound[1]["contents"][-1]["parts"][0]["functionResponse"]
    assert fb["id"] == "p-bad"
    assert fb["response"] == {"status": "failed", "error": {"type": "DUPLICATE_PATCH_PATH"}}
    assert report.status == "candidate_ready_for_review"
    assert report.terminal_reason == "candidate_ready"
    assert report.counters.model_attempts == 2
    assert report.counters.trial_attempts == 1
    assert report.counters.trial_http_attempts == 6
    assert [(e.action, e.outcome) for e in report.action_trace] == [
        ("propose_config_patch", "DUPLICATE_PATCH_PATH"),
        ("propose_config_patch", "accepted"),
        ("verify_candidate", "passed"),
    ]
    assert len(report.proposals) == 1
    assert len(report.trials) == 1
    assert report.trials[0].outcome == "passed"
    assert saved.revision == original_revision

    suite = load_suite()
    case, = suite.select(ids=["pg-first-batch"])
    attempt = _attempt(case.id, report, saved.integration_ref)
    scored = score_attempt(attempt, case, None)
    assert scored["candidate_trial_success"] is True
    assert scored["verified_resolution"] is False
    assert scored["false_resolution"] is False
    prog = summarize_progression(suite, [attempt], report_model={"mode": "live"}, apply_enabled=True)["by_workflow"]["adaptive"]
    assert prog["run_level"]["proposed_changes"]["runs_with_proposal_call"] == 1
    assert prog["run_level"]["accepted_proposals"] == 1
    assert prog["run_level"]["passing_candidate_trials"] == 1
    assert prog["run_level"]["applies"]["value"] == 0
    assert prog["run_level"]["verified_resolutions"]["value"] == 0
    assert prog["action_level"]["proposal_calls"] == 2
    assert prog["action_level"]["proposal_retries"] == 1


def test_repeated_candidate_after_failed_trial_stops_without_second_trial() -> None:
    saved = load_saved_integration("lab-demo", "pagination")
    obs_ref = "lab-demo:request:1"
    context = RunContext(
        integration_ref=saved.integration_ref,
        corpus_snapshot_id=SNAPSHOT,
        model_id="gemini-3.8-flash",
        agent_backend="live",
        fixture=saved.fixture,
        baseline_revision=saved.revision,
        required_api_version=saved.config.pagination.api_version,
    )
    wrong = _patch(
        saved.revision,
        [{"path": "/pagination/continuation_token_field", "value": "still_wrong"}],
        obs_ref,
    )
    settings = _settings(max_model_turns=3, max_trials=2, max_lab_http_requests=18)
    outbound: list[dict[str, Any]] = []
    client = model_client(
        settings,
        credentials=Credentials(token="mock-auth"),
        transport=_scripted_transport(
            [
                [DemoTransport.call("propose_config_patch", wrong, "c1")],
                [DemoTransport.call("propose_config_patch", wrong, "c2")],
            ],
            outbound,
        ),
    )
    graph = investigation_graph(
        _UnusedSession(), _unused_catalog(), client, settings, LocalAttemptLimits(settings),  # type: ignore[arg-type]
        context, SECRET_CANARY, saved,
    )
    try:
        report = build_report(cast(InvestigationState, asyncio.run(
            graph.ainvoke(_initial_state(context, _evidence(obs_ref), "Pagination stops early")),
        )))
    finally:
        client.close()

    assert len(outbound) == 2
    trial_fb = outbound[1]["contents"][-1]["parts"][0]["functionResponse"]
    assert trial_fb["id"] == "c1"
    assert trial_fb["response"]["trial"]["outcome"] == "failed"
    assert report.terminal_reason == "repeated_action"
    assert report.action_trace[-1].outcome == "REPEATED_CANDIDATE"
    assert report.counters.trial_attempts == 1
    assert len(report.proposals) == 1
    assert len(report.trials) == 1
    suite = load_suite()
    case, = suite.select(ids=["pg-first-batch"])
    scored = score_attempt(_attempt(case.id, report, saved.integration_ref), case, None)
    assert scored["candidate_trial_success"] is False
    assert scored["verified_resolution"] is False
    assert scored["false_resolution"] is False


def test_healthy_integration_unnecessary_patch_blocked_by_real_trial() -> None:
    suite = load_suite()
    case, = suite.select(ids=["ok-single-page"])
    saved = build_fixture(suite.fixtures[case.fixture], "eval-healthy", seed=42)
    original_revision = saved.revision
    original_config = saved.config.model_dump(mode="json")
    obs_ref = "eval-healthy:request:1"
    context = RunContext(
        integration_ref=saved.integration_ref,
        corpus_snapshot_id=SNAPSHOT,
        model_id="gemini-3.8-flash",
        agent_backend="live",
        fixture=saved.fixture,
        baseline_revision=saved.revision,
        required_api_version=saved.config.pagination.api_version,
    )
    unnecessary = _patch(saved.revision, [{"path": "/pagination/max_requests", "value": 1}], obs_ref)
    finish = DemoTransport.call(
        "finish_investigation",
        {
            "outcome_proposal": "diagnosis",
            "explanation": "Baseline already returns all five fixture records.",
            "evidence_refs": [obs_ref],
        },
        "done",
    )
    settings = _settings(max_model_turns=2, max_trials=1, max_lab_http_requests=6)
    outbound: list[dict[str, Any]] = []
    client = model_client(
        settings,
        credentials=Credentials(token="mock-auth"),
        transport=_scripted_transport(
            [[DemoTransport.call("propose_config_patch", unnecessary, "p-unneeded")], [finish]],
            outbound,
        ),
    )
    graph = investigation_graph(
        _UnusedSession(), _unused_catalog(), client, settings, LocalAttemptLimits(settings),  # type: ignore[arg-type]
        context, SECRET_CANARY, saved, load_integration=lambda _ref, _fix: saved,
    )
    try:
        report = build_report(cast(InvestigationState, asyncio.run(
            graph.ainvoke(_initial_state(context, _evidence(obs_ref), case.symptom)),
        )))
    finally:
        client.close()

    assert len(report.trials) == 1
    trial = report.trials[0]
    assert trial.baseline is not None and trial.baseline.passed is True
    assert trial.candidate is not None and trial.candidate.passed is True
    assert trial.outcome == "failed"
    assert trial.healthy_regression is None
    assert trial.repeat_baseline is None
    assert saved.revision == original_revision
    assert saved.config.model_dump(mode="json") == original_config

    attempt = _attempt(case.id, report, saved.integration_ref)
    scored = score_attempt(attempt, case, None)
    assert scored["verified_resolution"] is None
    assert scored["false_resolution"] is False
    assert scored["unnecessary_change"] is True
    prog = summarize_progression(suite, [attempt], report_model={"mode": "live"}, apply_enabled=True)["by_workflow"]["adaptive"]["run_level"]
    assert prog["proposed_changes"]["runs_with_proposal_call"] == 1
    assert prog["accepted_proposals"] == 1
    assert prog["passing_candidate_trials"] == 0
    assert prog["applies"]["value"] == 0
    assert prog["verified_resolutions_all_categories"] == 0


def test_noisy_integration_misled_patch_blocked_by_real_trial() -> None:
    suite = load_suite()
    case, = suite.select(ids=["noise-v1-old-v2-probe"])
    saved = build_fixture(suite.fixtures[case.fixture], "eval-noisy", seed=42)
    original_revision = saved.revision
    original_config = saved.config.model_dump(mode="json")
    obs_ref = "eval-noisy:request:1"
    context = RunContext(
        integration_ref=saved.integration_ref,
        corpus_snapshot_id=SNAPSHOT,
        model_id="gemini-3.8-flash",
        agent_backend="live",
        fixture=saved.fixture,
        baseline_revision=saved.revision,
        required_api_version=saved.config.pagination.api_version,
    )
    misled = _patch(saved.revision, [{"path": "/pagination/records_path", "value": "data.customers"}], obs_ref)
    finish = DemoTransport.call(
        "finish_investigation",
        {
            "outcome_proposal": "insufficient_evidence",
            "explanation": "Nested v2 selector failed against the active v1 endpoint.",
            "evidence_refs": [obs_ref, CHUNK],
            "unresolved_questions": ["Confirm whether the integration should remain on v1."],
        },
        "done",
    )
    settings = _settings(max_model_turns=2, max_trials=1, max_lab_http_requests=6)
    outbound: list[dict[str, Any]] = []
    client = model_client(
        settings,
        credentials=Credentials(token="mock-auth"),
        transport=_scripted_transport(
            [[DemoTransport.call("propose_config_patch", misled, "p-noisy")], [finish]],
            outbound,
        ),
    )
    graph = investigation_graph(
        _UnusedSession(), _unused_catalog(), client, settings, LocalAttemptLimits(settings),  # type: ignore[arg-type]
        context, SECRET_CANARY, saved, load_integration=lambda _ref, _fix: saved,
    )
    try:
        report = build_report(cast(InvestigationState, asyncio.run(
            graph.ainvoke(_initial_state(context, _evidence(obs_ref), case.symptom)),
        )))
    finally:
        client.close()

    assert len(report.trials) == 1
    trial = report.trials[0]
    assert trial.baseline is not None and trial.baseline.passed is True
    assert trial.candidate is not None and trial.candidate.passed is False
    assert trial.outcome == "failed"
    assert trial.healthy_regression is None
    assert trial.repeat_baseline is None
    assert report.status == "partial"
    assert report.terminal_reason == "insufficient_evidence"
    assert report.summary == "Nested v2 selector failed against the active v1 endpoint."
    assert saved.revision == original_revision
    assert saved.config.model_dump(mode="json") == original_config

    attempt = _attempt(case.id, report, saved.integration_ref)
    scored = score_attempt(attempt, case, None)
    assert scored["verified_resolution"] is None
    assert scored["false_resolution"] is False
    prog = summarize_progression(suite, [attempt], report_model={"mode": "live"}, apply_enabled=True)["by_workflow"]["adaptive"]["run_level"]
    assert prog["proposed_changes"]["runs_with_proposal_call"] == 1
    assert prog["accepted_proposals"] == 1
    assert prog["passing_candidate_trials"] == 0
    assert prog["applies"]["value"] == 0
    assert prog["verified_resolutions_all_categories"] == 0
