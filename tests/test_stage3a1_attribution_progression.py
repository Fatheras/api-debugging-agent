"""Offline Stage 3A.1 tests for backend attribution and evaluation progression counts."""

from __future__ import annotations

import asyncio
from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from google.oauth2.credentials import Credentials
from pydantic import SecretStr
import pytest

from api_debugger import investigation, investigation_cli, investigation_worker, phase4_smoke
from api_debugger.config import InvestigationConnectionSettings, LiveProbeSettings
from api_debugger.evaluation_baselines import run_baseline
from api_debugger.evaluation_run import load_report, progression_report, score_evaluation_cli
from api_debugger.evaluation_scoring import (
    Attempt, ReviewAnnotation, case_version, resolve_backend_attribution,
    score_attempts, summarize_progression,
)
from api_debugger.evaluation_suite import build_fixture, load_suite
from api_debugger.execution_database import ExecutionError
from api_debugger.investigation import (
    Counters, Evidence, InvestigationReport, RunContext, TraceEntry,
    investigate, validate_model_backend,
)
from api_debugger.investigation_cli import DEMO_SYMPTOM, demo_settings, run_investigation_cli
from api_debugger.live_probe import LocalAttemptLimits, model_client
from api_debugger.phase4_smoke import run_case, run_smoke_cli, suite_public
from api_debugger.schema_bridge import ToolCatalog

pytestmark = pytest.mark.offline

SNAPSHOT = "0" * 64
BASELINE_REV = "1" * 40 + "0" * 24
LIVE_MODEL_ID = "gemini-3.8-flash"
REPO_ROOT = Path(__file__).resolve().parents[1]


def _live_settings(*, model_id: str = LIVE_MODEL_ID) -> LiveProbeSettings:
    return LiveProbeSettings(
        agent_model_id=model_id,
        agent_model_api_version="v1",
        google_cloud_project="mock-project",
        google_cloud_location="global",
        langgraph_strict_msgpack="true",
        max_model_turns=3,
        max_tool_calls=3,
        max_trials=1,
        max_lab_http_requests=18,
        max_run_tokens=150_000,
        max_model_output_tokens=1_024,
        max_attempts_per_request=1,
        max_active_seconds=30,
        max_estimated_run_cost=Decimal("0.30"),
        probe_request_timeout_seconds=5,
        probe_input_token_allowance=45_000,
        probe_input_usd_per_million=Decimal("0.75"),
        probe_output_usd_per_million=Decimal("3.75"),
        probe_pricing_revision="mock-vertex-pricing",
    )


class _DummySession:
    async def call_tool(self, name: str, args: dict[str, Any]):
        pytest.fail(f"Unexpected MCP call {name}({args})")


def _patch_fast_mcp_setup(monkeypatch: pytest.MonkeyPatch, saved) -> None:
    from contextlib import asynccontextmanager
    from mcp.types import Tool

    @asynccontextmanager
    async def fake_open_mcp_session(*_args, **_kwargs):
        yield _DummySession()

    meta = {
        investigation.INVESTIGATION_SCOPE_META: {
            "integration_ref": saved.integration_ref,
            "corpus_snapshot_id": SNAPSHOT,
            "fixture": saved.fixture,
            "baseline_revision": saved.revision,
        }
    }
    tool = Tool(
        name="get_integration_context",
        description="Context",
        inputSchema={"type": "object", "properties": {"integration_ref": {"type": "string"}}, "required": ["integration_ref"]},
        _meta=meta,
    )

    async def fake_discover_tools(_session, _allowed):
        return ToolCatalog({"get_integration_context": tool}, (), "fp")

    monkeypatch.setattr(investigation, "open_mcp_session", fake_open_mcp_session)
    monkeypatch.setattr(investigation, "discover_tools", fake_discover_tools)


def _patch_loopback_mcp(monkeypatch: pytest.MonkeyPatch, saved) -> None:
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def fake_serve(_app):
        yield "http://127.0.0.1:1/mcp"

    monkeypatch.setattr(phase4_smoke, "serve_loopback_mcp", fake_serve)
    _patch_fast_mcp_setup(monkeypatch, saved)


def _ask_user_transport(usage: dict[str, int] | None = None) -> httpx.MockTransport:
    def handler(_request: httpx.Request) -> httpx.Response:
        payload: dict[str, Any] = {
            "candidates": [{
                "content": {
                    "role": "model",
                    "parts": [{
                        "functionCall": {
                            "name": "ask_user",
                            "id": "ask-1",
                            "args": {
                                "question": "Which customer event should this integration consume?",
                                "missing_fact": "Intended customer event topic",
                                "allowed_choices": ["customer.created", "customer.updated"],
                            },
                        }
                    }],
                },
                "finishReason": "STOP",
            }]
        }
        if usage is not None:
            payload["usageMetadata"] = usage
        return httpx.Response(200, json=payload)

    return httpx.MockTransport(handler)


class _StubCorpus:
    def __init__(self, snapshot_id: str = SNAPSHOT):
        self.snapshot_id = snapshot_id

    def search(self, *_args, **_kwargs):
        return []


def test_explicit_stub_and_live_attribution_in_investigate(monkeypatch: pytest.MonkeyPatch) -> None:
    suite = load_suite()
    case, = suite.select(ids=["amb-event-wrong-kind"])
    saved = build_fixture(suite.fixtures[case.fixture], "lab-demo")
    _patch_fast_mcp_setup(monkeypatch, saved)
    connection = InvestigationConnectionSettings(
        mcp_server_url="http://127.0.0.1:1/mcp",
        mcp_service_credential=SecretStr("mock-mcp-service-token-24chars"),
        investigation_integration_ref=saved.integration_ref,
        corpus_snapshot_id=SNAPSHOT,
        investigation_required_api_version="v1",
    )

    # agent_backend is mandatory keyword-only so callers cannot silently default to stub.
    stub_settings = demo_settings()
    stub_client = model_client(
        stub_settings, credentials=Credentials(token="mock-stub"), transport=_ask_user_transport(),
    )
    with pytest.raises(TypeError, match="agent_backend"):
        asyncio.run(investigate(case.symptom, connection, stub_settings, stub_client))  # type: ignore[call-arg]
    stub_client.close()

    # Explicit stub execution.
    stub_client = model_client(
        stub_settings, credentials=Credentials(token="mock-stub"), transport=_ask_user_transport(),
    )
    try:
        stub_report = asyncio.run(investigate(
            case.symptom, connection, stub_settings, stub_client,
            agent_backend="stub", load_integration=lambda _ref, _fix: saved,
        ))
    finally:
        stub_client.close()
    assert stub_report.context.agent_backend == "stub"
    assert "agent_backend" in stub_report.context.model_fields_set
    assert stub_report.context.model_id == "scripted-gemini"
    assert stub_report.status == "clarification_required"

    # Explicit live execution using mocked transport (zero network/Vertex calls).
    live_settings = _live_settings()
    seen_urls: list[str] = []

    class RecordingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            return _ask_user_transport({
                "promptTokenCount": 500,
                "candidatesTokenCount": 40,
                "totalTokenCount": 540,
            }).handle_request(request)

    live_client = model_client(
        live_settings, credentials=Credentials(token="mock-vertex"), transport=RecordingTransport(),
    )
    try:
        live_report = asyncio.run(investigate(
            case.symptom, connection, live_settings, live_client,
            agent_backend="live", load_integration=lambda _ref, _fix: saved,
        ))
    finally:
        live_client.close()
    assert live_report.context.agent_backend == "live"
    assert "agent_backend" in live_report.context.model_fields_set
    assert live_report.context.model_id == LIVE_MODEL_ID
    assert live_report.counters.provider_usage == {
        "responses": 1, "prompt_token_count": 500, "candidates_token_count": 40, "total_token_count": 540,
    }
    assert len(seen_urls) == 1
    assert f"models/{LIVE_MODEL_ID}:generateContent" in seen_urls[0]


def test_cli_and_smoke_propagate_backend_and_reject_mismatches(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    suite = load_suite()
    case, = suite.select(ids=["amb-event-wrong-kind"])
    saved = build_fixture(suite.fixtures[case.fixture], "lab-demo")
    _patch_loopback_mcp(monkeypatch, saved)

    # investigation_cli --demo => explicit stub.
    monkeypatch.setenv("MCP_SERVER_URL", "http://127.0.0.1:1/mcp")
    monkeypatch.setenv("MCP_SERVICE_CREDENTIAL", "mock-mcp-service-token-24chars")
    monkeypatch.setenv("INVESTIGATION_INTEGRATION_REF", "lab-demo")
    monkeypatch.setenv("CORPUS_SNAPSHOT_ID", SNAPSHOT)
    monkeypatch.setattr(investigation_cli, "load_saved_integration", lambda _ref, _fix: saved)
    monkeypatch.setattr(
        investigation_cli, "model_client",
        lambda settings, *, credentials=None, transport=None: model_client(
            settings, credentials=credentials or Credentials(token="mock"),
            transport=transport or _ask_user_transport(),
        ),
    )
    assert run_investigation_cli(DEMO_SYMPTOM.replace("The integration should consume customer.updated.", ""), demo=True) == 0
    cli_stub = json.loads(capsys.readouterr().out)
    assert cli_stub["context"]["agent_backend"] == "stub"
    assert cli_stub["context"]["model_id"] == "scripted-gemini"

    # investigation_cli --live with mocked transport => explicit live.
    live_env = {
        "AGENT_MODEL_ID": LIVE_MODEL_ID,
        "AGENT_MODEL_API_VERSION": "v1",
        "GOOGLE_CLOUD_PROJECT": "mock-project",
        "GOOGLE_CLOUD_LOCATION": "global",
        "LANGGRAPH_STRICT_MSGPACK": "true",
        "MAX_MODEL_TURNS": "3",
        "MAX_TOOL_CALLS": "3",
        "MAX_TRIALS": "1",
        "MAX_LAB_HTTP_REQUESTS": "18",
        "MAX_RUN_TOKENS": "150000",
        "MAX_MODEL_OUTPUT_TOKENS": "1024",
        "MAX_ATTEMPTS_PER_REQUEST": "1",
        "MAX_ACTIVE_SECONDS": "30",
        "MAX_ESTIMATED_RUN_COST": "0.30",
        "PROBE_REQUEST_TIMEOUT_SECONDS": "5",
        "PROBE_INPUT_TOKEN_ALLOWANCE": "45000",
        "PROBE_INPUT_USD_PER_MILLION": "0.75",
        "PROBE_OUTPUT_USD_PER_MILLION": "3.75",
        "PROBE_PRICING_REVISION": "mock-vertex-pricing",
    }
    for key, value in live_env.items():
        monkeypatch.setenv(key, value)
    assert run_investigation_cli("Which event?", demo=False) == 0
    cli_live = json.loads(capsys.readouterr().out)
    assert cli_live["context"]["agent_backend"] == "live"
    assert cli_live["context"]["model_id"] == LIVE_MODEL_ID

    # investigation_cli --live rejects scripted-gemini before constructing ADC.
    monkeypatch.setenv("AGENT_MODEL_ID", "scripted-gemini")
    def fail_if_called(*_args, **_kwargs):
        pytest.fail("model_client must not be called on backend_model_mismatch")
    monkeypatch.setattr(investigation_cli, "model_client", fail_if_called)
    assert run_investigation_cli("Which event?", demo=False) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "backend_model_mismatch"}

    # phase4_smoke.run_case propagates both stub and live explicitly.
    monkeypatch.setattr(
        phase4_smoke, "model_client",
        lambda settings, *, credentials=None, transport=None: model_client(
            settings, credentials=credentials or Credentials(token="mock"),
            transport=transport or _ask_user_transport(),
        ),
    )
    corpus = _StubCorpus()
    stub_result = asyncio.run(run_case(case, "adaptive", corpus, demo_settings(), live=False, fixture=saved))  # type: ignore[arg-type]
    assert stub_result["investigation"]["context"]["agent_backend"] == "stub"
    live_result = asyncio.run(run_case(case, "adaptive", corpus, _live_settings(), live=True, fixture=saved))  # type: ignore[arg-type]
    assert live_result["investigation"]["context"]["agent_backend"] == "live"
    assert live_result["investigation"]["context"]["model_id"] == LIVE_MODEL_ID

    # phase4_smoke.run_smoke_cli --live rejects scripted-gemini cleanly.
    monkeypatch.setenv("CORPUS_READ_DATABASE_URL", "postgresql://user:pass@127.0.0.1:5432/db")
    assert run_smoke_cli(live=True, max_runs=2, case_ids=["amb-event-wrong-kind"]) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "backend_model_mismatch"}


def test_deterministic_and_blind_attribution_are_distinct_from_model_backends() -> None:
    suite = load_suite()
    case, = suite.select(ids=["amb-event-wrong-kind"])
    fixture = build_fixture(suite.fixtures[case.fixture], "lab-demo")
    corpus = _StubCorpus()
    for baseline in ("deterministic", "blind"):
        report, _, _, _ = run_baseline(
            fixture, suite_public(case, fixture), corpus, baseline, LocalAttemptLimits(demo_settings()),  # type: ignore[arg-type]
        )
        assert report.context.agent_backend == "deterministic_local"
        assert report.context.model_id == baseline
        assert "agent_backend" in report.context.model_fields_set
        attr = resolve_backend_attribution(
            report, workflow=baseline, report_model={"mode": "stub", "id": "scripted-gemini"},
        )
        assert attr["effective_backend"] == "deterministic_local"
        assert attr["recorded_backend"] == "deterministic_local"
        assert attr["attribution_source"] == "explicit_context"
        assert attr["workflow_kind"] == f"{baseline}_baseline"
        assert attr["inconsistencies"] == []
        assert attr["legacy_default_risk"] is False


def test_backend_model_workflow_inconsistency_detection() -> None:
    for bad_backend, bad_model in (
        ("stub", LIVE_MODEL_ID),
        ("live", "scripted-gemini"),
        ("live", "deterministic"),
        ("live", "blind"),
    ):
        with pytest.raises(ValueError, match="backend_model_mismatch"):
            validate_model_backend(bad_backend, bad_model)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="invalid_agent_backend"):
        validate_model_backend("deterministic_local", "deterministic")  # type: ignore[arg-type]

    def make_report(backend: str, model_id: str, *, model_attempts: int = 0, provider_usage=None) -> InvestigationReport:
        return InvestigationReport(
            status="partial",
            terminal_reason="insufficient_evidence",
            summary="Synthetic",
            context=RunContext(
                integration_ref="lab-demo",
                corpus_snapshot_id=SNAPSHOT,
                model_id=model_id,
                agent_backend=backend,  # type: ignore[arg-type]
            ),
            counters=Counters(model_attempts=model_attempts, provider_usage=provider_usage),
            action_trace=[],
            citations=[],
        )

    assert "baseline_labeled_as_model_backend" in resolve_backend_attribution(
        make_report("stub", "deterministic"), workflow="deterministic",
    )["inconsistencies"]
    assert "model_workflow_labeled_as_baseline" in resolve_backend_attribution(
        make_report("deterministic_local", "scripted-gemini"), workflow="adaptive",
    )["inconsistencies"]
    assert "backend_mode_mismatch" in resolve_backend_attribution(
        make_report("stub", "scripted-gemini"), workflow="adaptive",
        report_model={"mode": "live", "id": "scripted-gemini"},
    )["inconsistencies"]
    assert "model_id_workflow_mismatch" in resolve_backend_attribution(
        make_report("live", LIVE_MODEL_ID), workflow="fixed",
        report_model={"mode": "live", "id": "gemini-other"},
    )["inconsistencies"]
    assert "unexpected_model_activity_for_baseline" in resolve_backend_attribution(
        make_report("deterministic_local", "blind", model_attempts=1, provider_usage={"responses": 1}),
        workflow="blind",
    )["inconsistencies"]
    assert "invalid_header_model_mode" in resolve_backend_attribution(
        make_report("stub", "scripted-gemini"), workflow="adaptive",
        report_model={"mode": "bogus", "id": "scripted-gemini"},
    )["inconsistencies"]


def test_reconcile_archived_phase6_evidence_read_only(capsys: pytest.CaptureFixture[str]) -> None:
    suite = load_suite()

    # 1. Follow-up 72 live attempts.
    live_path = REPO_ROOT / "eval/phase6-follow-up/held-out-live.json"
    live_report = load_report(live_path)
    live_prog = progression_report(suite, live_report)["progression"]
    overall = live_prog["overall"]
    rl = overall["run_level"]
    al = overall["action_level"]
    ba = overall["backend_attribution"]

    assert rl["attempted_runs"] == 72
    assert rl["completed_attempts"] == 70
    assert rl["failed_attempts"] == 2
    assert rl["supported_runs"] == 42
    assert rl["terminal_reasons"] == {
        "budget_exhausted": 53,
        "diagnosis_accepted": 1,
        "model_failed": 2,
        "repeated_action": 16,
    }
    assert rl["model_errors"] == {"input_allowance_exceeded": 53, "provider_http_504": 2}
    assert rl["observations"]["value"] == 72
    assert rl["observations"]["status"] == "measured"
    assert rl["proposed_changes"]["runs_with_proposal_call"] == 39
    assert rl["proposed_changes"]["supported_runs_with_proposal_call"] == 30
    assert rl["proposed_changes"]["no_change_runs_with_proposal_call"] == 9
    assert rl["proposed_changes"]["by_category"] == {"ambiguous": 9, "supported": 30}
    assert rl["accepted_proposals"] == 0
    assert rl["runs_with_rejected_proposal"] == 39
    assert rl["runs_with_proposal_retry"] == 32
    assert rl["passing_candidate_trials"] == 0
    assert rl["applies"] == {"value": 0, "status": "measured", "available_runs": 72, "missing_runs": 0}
    assert rl["verified_resolutions"]["value"] == 0
    assert rl["verified_resolutions"]["status"] == "measured"

    assert al["proposal_calls"] == 128
    assert al["accepted_proposal_calls"] == 0
    assert al["rejected_proposal_calls"] == 128
    assert al["rejected_actions_by_code"] == {
        "DUPLICATE_PATCH_PATH": 10,
        "EMPTY_DIFF": 53,
        "EVENT_INTENT_MISMATCH": 1,
        "INVALID_PATCH": 4,
        "PATCH_REQUIRES_SCOPED_EVIDENCE": 60,
    }
    assert al["non_proposal_tool_errors"] == {"inspect_event_delivery:MCP_TOOL_ERROR": 8}
    assert al["proposal_retries"] == 89
    assert al["argument_errors"] == {
        "total": 4,
        "by_action_and_code": {"propose_config_patch:INVALID_PATCH": 4},
    }
    assert al["transport_retries"]["value"] is None
    assert al["transport_retries"]["status"] == "unavailable"
    assert al["transport_retries"]["configured_transport_attempts_per_decision"] == 1
    assert al["provider_requests"]["model_attempts_reserved"]["value"] == 525
    assert al["provider_requests"]["logical_model_decisions"]["value"] == 523
    assert al["provider_requests"]["unreturned_model_attempts"]["value"] == 2
    assert al["provider_requests"]["provider_usage_responses"]["value"] == 523
    assert ba["recorded_backends"] == {"missing": 72}
    assert ba["effective_backends"] == {"live": 72}
    assert ba["attribution_sources"] == {"inferred_legacy_report_model": 72}
    assert ba["legacy_default_risk_runs"] == 72
    assert ba["inconsistency_counts"] == {}
    assert ba["limitation_counts"] == {
        "legacy_default_would_read_stub": 72,
        "missing_context_agent_backend": 72,
    }
    assert live_prog["by_workflow"]["adaptive"]["action_level"]["provider_requests"]["model_attempts_reserved"]["value"] == 289
    assert live_prog["by_workflow"]["fixed"]["action_level"]["provider_requests"]["model_attempts_reserved"]["value"] == 236
    assert set(live_prog["by_workflow_and_family"]["adaptive"]) == {"pagination", "version", "events"}

    # CLI eval-score --progression exposes the same counts read-only.
    assert score_evaluation_cli(live_path, None, include_progression=True) == 0
    cli_prog = json.loads(capsys.readouterr().out)
    assert cli_prog["progression"]["overall"]["action_level"]["rejected_proposal_calls"] == 128

    # 2. Original 45,000-byte live archive: missing tokens_charged and 1 missing provider_usage.
    orig_report = load_report(REPO_ROOT / "eval/phase6-benchmark/held-out-45000.json")
    orig_prog = progression_report(suite, orig_report)["progression"]["overall"]
    assert orig_prog["evidence_availability"]["with_tokens_charged"] == 0
    assert orig_prog["action_level"]["provider_requests"]["model_attempts_reserved"]["value"] == 405
    assert orig_prog["action_level"]["provider_requests"]["provider_usage_responses"]["value"] == 403
    assert orig_prog["action_level"]["provider_requests"]["provider_usage_responses"]["status"] == "partial"
    assert orig_prog["action_level"]["provider_requests"]["missing_provider_usage_model_runs"] == 1

    # 3. Offline held-out baselines archive: header model.mode='live' quirk flagged explicitly.
    off_report = load_report(REPO_ROOT / "eval/phase6-benchmark/held-out.json")
    off_prog = progression_report(suite, off_report)["progression"]["overall"]
    assert off_prog["backend_attribution"]["recorded_backends"] == {"missing": 72}
    assert off_prog["backend_attribution"]["effective_backends"] == {"deterministic_local": 72}
    assert off_prog["backend_attribution"]["limitation_counts"] == {
        "baseline_report_model_mode_live": 72,
        "legacy_default_would_read_stub": 72,
        "missing_context_agent_backend": 72,
    }
    assert off_prog["action_level"]["evidence_receipts"]["status"] == "not_applicable"
    assert off_prog["action_level"]["evidence_receipts"]["value"] is None
    assert off_prog["action_level"]["provider_requests"]["provider_usage_responses"]["status"] == "not_applicable"
    assert off_prog["action_level"]["transport_retries"]["status"] == "not_applicable"
    assert off_prog["action_level"]["non_proposal_tool_errors"] == {}
    assert off_prog["action_level"]["rejected_actions_by_action_and_code"] == {}
    assert off_prog["run_level"]["verified_resolutions"]["value"] == 36


def test_progression_counts_missing_evidence_and_retries_without_zeroing() -> None:
    suite = load_suite()
    case, = suite.select(ids=["pg-first-batch"])
    cver = case_version(suite, case)

    # Attempt 1: model run with missing evidence_received, missing provider_usage, proposal retry, and arg error.
    inv1 = InvestigationReport(
        status="partial",
        terminal_reason="repeated_action",
        summary="Retry stop",
        context=RunContext(
            integration_ref="eval-1", corpus_snapshot_id=SNAPSHOT,
            model_id="scripted-gemini", agent_backend="stub",
        ),
        counters=Counters(model_attempts=3, logical_model_decisions=2, provider_usage=None),
        action_trace=[
            TraceEntry(action="get_request_details", outcome="passed"),
            TraceEntry(action="propose_config_patch", outcome="INVALID_PATCH"),
            TraceEntry(action="propose_config_patch", outcome="EMPTY_DIFF"),
            TraceEntry(action="inspect_event_delivery", outcome="MCP_TOOL_ERROR"),
        ],
        citations=[Evidence(evidence_ref="eval-1:request:1", observed_via="get_request_details")],
        evidence_received=None,
    )
    # Attempt 2: missing investigation entirely.
    attempts = [
        Attempt(
            attempt_id="a1", case_id=case.id, case_version=cver, fixture_version="fv",
            category=case.category, split=case.split, workflow="adaptive", trial=1,
            integration_ref="eval-1", state="completed", investigation=inv1,
            apply_state="skipped", apply_reason="apply_disabled",
        ),
        Attempt(
            attempt_id="a2", case_id=case.id, case_version=cver, fixture_version="fv",
            category=case.category, split=case.split, workflow="adaptive", trial=2,
            integration_ref="eval-2", state="failed", error="mcp_setup_failed", investigation=None,
            apply_state="skipped", apply_reason="apply_disabled",
        ),
    ]
    prog = summarize_progression(
        suite, attempts, report_model={"mode": "stub", "id": "scripted-gemini"},
        budgets={"transport_attempts_per_decision": 1}, apply_enabled=False,
    )["by_workflow"]["adaptive"]
    rl, al = prog["run_level"], prog["action_level"]
    assert rl["attempted_runs"] == 2
    assert rl["runs_missing_investigation"] == 1
    assert rl["observations"]["value"] is None
    assert rl["observations"]["status"] == "unavailable"
    assert rl["runs_with_evidence_receipts"]["value"] is None
    assert rl["runs_with_evidence_receipts"]["status"] == "unavailable"
    assert rl["proposed_changes"]["runs_with_proposal_call"] == 1
    assert rl["runs_with_proposal_retry"] == 1
    assert rl["runs_with_argument_error"] == 1
    assert rl["applies"]["value"] is None
    assert rl["applies"]["status"] == "not_applicable"
    assert rl["verified_resolutions"]["value"] is None
    assert rl["verified_resolutions"]["status"] == "not_applicable"
    assert al["proposal_calls"] == 2
    assert al["proposal_retries"] == 1
    assert al["rejected_proposal_calls"] == 2
    assert al["non_proposal_tool_errors"] == {"inspect_event_delivery:MCP_TOOL_ERROR": 1}
    assert al["argument_errors"] == {"total": 1, "by_action_and_code": {"propose_config_patch:INVALID_PATCH": 1}}
    assert al["provider_requests"]["model_attempts_reserved"] == {
        "value": 3, "status": "partial", "available_runs": 1, "missing_runs": 1,
    }
    assert al["provider_requests"]["unreturned_model_attempts"]["value"] == 1
    assert al["provider_requests"]["provider_usage_responses"]["value"] is None
    assert al["provider_requests"]["provider_usage_responses"]["status"] == "unavailable"
    assert al["transport_retries"]["value"] is None
    assert al["transport_retries"]["status"] == "unavailable"


def test_worker_backend_pinning_preserved_and_rejects_non_model_backend() -> None:
    def run_row(backend: str, model_id: str) -> dict[str, Any]:
        return {
            "run_ref": "run-1",
            "integration_ref": "lab-demo",
            "corpus_snapshot_id": SNAPSHOT,
            "fixture": "events",
            "baseline_revision": BASELINE_REV,
            "required_api_version": "v1",
            "expected_event": "customer.updated",
            "model_id": model_id,
            "agent_backend": backend,
            "goal": "Missing updates",
        }

    saved_live = RunContext(
        integration_ref="lab-demo", corpus_snapshot_id=SNAPSHOT, fixture="events",
        baseline_revision=BASELINE_REV, model_id=LIVE_MODEL_ID, agent_backend="live",
    )
    snap_mismatch = SimpleNamespace(values={"context": saved_live}, next=(), interrupts=())
    with pytest.raises(ExecutionError, match="CHECKPOINT_MISMATCH"):
        investigation_worker._checkpoint_input(
            snap_mismatch, run_row("stub", "scripted-gemini"), {"kind": "clarification"}, None, recovered=True,  # type: ignore[arg-type]
        )

    # Legacy checkpoint without agent_backend defaults to stub and cannot resume a live run.
    legacy_ctx = RunContext.model_validate({
        "run_ref": "run-1",
        "integration_ref": "lab-demo",
        "corpus_snapshot_id": SNAPSHOT,
        "fixture": "events",
        "baseline_revision": BASELINE_REV,
        "model_id": LIVE_MODEL_ID,
    })
    assert legacy_ctx.agent_backend == "stub"
    snap_legacy = SimpleNamespace(values={"context": legacy_ctx}, next=(), interrupts=())
    with pytest.raises(ExecutionError, match="CHECKPOINT_MISMATCH"):
        investigation_worker._checkpoint_input(
            snap_legacy, run_row("live", LIVE_MODEL_ID), {"kind": "clarification"}, None, recovered=True,  # type: ignore[arg-type]
        )

    # Non-model backend cannot be accepted by _checkpoint_input against a stub run.
    saved_baseline = RunContext(
        integration_ref="lab-demo", corpus_snapshot_id=SNAPSHOT, fixture="events",
        baseline_revision=BASELINE_REV, model_id="deterministic", agent_backend="deterministic_local",
    )
    snap_baseline = SimpleNamespace(values={"context": saved_baseline}, next=(), interrupts=())
    with pytest.raises(ExecutionError, match="CHECKPOINT_MISMATCH"):
        investigation_worker._checkpoint_input(
            snap_baseline, run_row("stub", "scripted-gemini"), {"kind": "clarification"}, None, recovered=True,  # type: ignore[arg-type]
        )


def test_check_eval_rejects_stub_baseline_by_default_and_allows_legacy_flag(tmp_path: Path) -> None:
    import sys
    sys.path.insert(0, str(REPO_ROOT / "tests"))
    import test_check_eval as tce

    bundle, suite = tce._build_synthetic_bundle()
    # Downgrade one baseline context to legacy agent_backend="stub".
    ckpt = bundle["held-out.checkpoint.json"]
    for att in ckpt["attempts"]:
        if att["workflow"] == "deterministic":
            att["investigation"]["context"]["agent_backend"] = "stub"
    bundle["held-out.scored.json"] = tce.score_report(
        suite, tce.EvaluationReport.model_validate(ckpt),
    )
    tce._write_bundle(tmp_path, bundle)

    strict = tce.checker.check_artifacts(
        tmp_path, expected_revision=tce.SYNTH_REVISION, expected_snapshot=tce.SYNTH_SNAPSHOT,
    )
    assert strict["status"] == "failed"
    assert "invalid_mode" in {f["criterion"] for f in strict["failures"]}

    out_json = tmp_path.parent / f"{tmp_path.name}-legacy-summary.json"
    out_md = tmp_path.parent / f"{tmp_path.name}-legacy-summary.md"
    legacy = tce.checker.check_and_write_reports(
        tmp_path, mode="semantic",
        expected_revision=tce.SYNTH_REVISION, expected_snapshot=tce.SYNTH_SNAPSHOT,
        allow_legacy_baseline_backend=True,
        summary_json=out_json, summary_md=out_md,
    )
    assert legacy["status"] == "passed"
    assert legacy["provenance"]["legacy_baseline_agent_backend_stub_attempts"] == 12
    summary = json.loads(out_json.read_text(encoding="utf-8"))
    md = out_md.read_text(encoding="utf-8")
    assert summary["provenance"]["allow_legacy_baseline_backend"] is True
    assert summary["provenance"]["legacy_baseline_agent_backend_stub_attempts"] == 12
    assert any("Pre-Stage-3A.1 compatibility" in note for note in summary["evidence_limitations"])
    assert "Pre-Stage-3A.1 compatibility" in md
    assert summary["progression"]["by_workflow"]["deterministic"]["backend_attribution"]["inconsistency_counts"] == {
        "baseline_labeled_as_model_backend": 12,
    }
    assert summary["progression"]["by_workflow"]["deterministic"]["backend_attribution"]["limitation_counts"] == {
        "legacy_baseline_agent_backend_stub": 12,
    }

    # Integrity-only Markdown must not label progression matches as verified.
    int_json = tmp_path.parent / f"{tmp_path.name}-integrity-summary.json"
    int_md = tmp_path.parent / f"{tmp_path.name}-integrity-summary.md"
    integrity = tce.checker.check_and_write_reports(
        tmp_path, mode="integrity",
        expected_revision=tce.SYNTH_REVISION, expected_snapshot=tce.SYNTH_SNAPSHOT,
        allow_legacy_baseline_backend=True,
        summary_json=int_json, summary_md=int_md,
    )
    assert integrity["status"] == "passed"
    int_md_text = int_md.read_text(encoding="utf-8")
    assert "Structural Verified Matches (Unverified)" in int_md_text
    assert "| Verified (Runs) |" not in int_md_text
    assert "(unverified)" in int_md_text


def test_progression_report_sanitizes_identifier_canaries_and_preserves_counts(tmp_path: Path) -> None:
    import importlib.util
    import sys

    sys.path.insert(0, str(REPO_ROOT / "tests"))
    import test_check_eval as tce

    eval_report_spec = importlib.util.spec_from_file_location("eval_report_under_test", REPO_ROOT / "scripts/eval_report.py")
    assert eval_report_spec is not None and eval_report_spec.loader is not None
    eval_report_mod = importlib.util.module_from_spec(eval_report_spec)
    eval_report_spec.loader.exec_module(eval_report_mod)

    # Full end-to-end passing semantic report with identifier-shaped canaries in action_trace.
    bundle, suite = tce._build_synthetic_bundle()
    ckpt = bundle["held-out.checkpoint.json"]
    target = next(att for att in ckpt["attempts"] if att["workflow"] == "adaptive" and att["category"] == "supported")
    trace = target["investigation"]["action_trace"]
    trace.extend([
        {"action": "CANARY_PRIVATE_TOKEN", "outcome": "CANARY_PRIVATE_VALUE", "selected_by_model_attempt": None},
        {"action": "propose_config_patch", "outcome": "CANARY_REJECT_CODE", "selected_by_model_attempt": None},
        {"action": "CANARY_ARG_ACTION", "outcome": "INVALID_PATCH", "selected_by_model_attempt": None},
        {"action": "propose_config_patch", "outcome": "EMPTY_DIFF", "selected_by_model_attempt": None},
        {"action": "inspect_event_delivery", "outcome": "MCP_TOOL_ERROR", "selected_by_model_attempt": None},
    ])
    bundle["held-out.scored.json"] = tce.score_report(
        suite, tce.EvaluationReport.model_validate(ckpt),
    )
    art_dir = tmp_path / "artifacts"
    art_dir.mkdir()
    tce._write_bundle(art_dir, bundle)

    out_json = tmp_path / "summary.json"
    out_md = tmp_path / "summary.md"
    result = tce.checker.check_and_write_reports(
        art_dir, mode="semantic",
        expected_revision=tce.SYNTH_REVISION, expected_snapshot=tce.SYNTH_SNAPSHOT,
        summary_json=out_json, summary_md=out_md,
    )
    assert result["status"] == "passed"
    assert result["semantic_correctness_verified"] is True

    json_text = out_json.read_text(encoding="utf-8")
    md_text = out_md.read_text(encoding="utf-8")
    for canary in ("CANARY_PRIVATE_TOKEN", "CANARY_PRIVATE_VALUE", "CANARY_REJECT_CODE", "CANARY_ARG_ACTION"):
        assert canary not in json_text
        assert canary not in md_text

    summary = json.loads(json_text)
    al = summary["progression"]["by_workflow"]["adaptive"]["action_level"]
    assert al["rejected_proposal_calls"] == 2
    assert al["rejected_actions_by_code"] == {"EMPTY_DIFF": 1, "redacted": 1}
    assert al["rejected_actions_by_action_and_code"] == {
        "inspect_event_delivery:MCP_TOOL_ERROR": 1,
        "propose_config_patch:EMPTY_DIFF": 1,
        "redacted": 3,
    }
    assert al["non_proposal_tool_errors"] == {
        "inspect_event_delivery:MCP_TOOL_ERROR": 1,
        "redacted": 2,
    }
    assert al["argument_errors"] == {
        "total": 1,
        "by_action_and_code": {"redacted": 1},
    }

    # Direct sanitizer audit covering every remaining progression field and nested key.
    raw_bucket = {
        "run_level": {
            "attempted_runs": 1, "completed_attempts": 1, "failed_attempts": 0, "skipped_attempts": 0,
            "runs_with_investigation": 1, "runs_missing_investigation": 0,
            "supported_runs": 1, "no_change_runs": 0,
            "observations": {"value": 1, "status": "measured", "available_runs": 1, "missing_runs": 0, "basis": "CANARY_BASIS"},
            "runs_with_evidence_receipts": {"value": 1, "status": "CANARY_STATUS", "available_runs": 1, "missing_runs": 0},
            "runs_with_citations": {"value": 1, "status": "measured", "available_runs": 1, "missing_runs": 0, "reason": "CANARY_REASON"},
            "proposed_changes": {
                "runs_with_proposal_call": 1, "runs_with_proposal_object": 0,
                "supported_runs_with_proposal_call": 1, "no_change_runs_with_proposal_call": 0,
                "by_category": {"supported": 1, "CANARY_CATEGORY": 2},
            },
            "accepted_proposals": 0, "runs_with_rejected_proposal": 1, "runs_with_proposal_retry": 0,
            "runs_with_argument_error": 1, "runs_with_any_trial": 0, "passing_candidate_trials": 0,
            "applies": {"value": 0, "status": "measured", "available_runs": 1, "missing_runs": 0},
            "verified_resolutions": {"value": 0, "status": "measured", "available_runs": 1, "missing_runs": 0},
            "verified_resolutions_all_categories": 0,
            "apply_states": {"completed": 0, "failed": 0, "skipped": 1, "CANARY_APPLY": 9},
            "statuses": {"partial": 1, "CANARY_RUN_STATUS": 2},
            "terminal_reasons": {"repeated_action": 1, "CANARY_TERM_REASON": 3},
            "runs_missing_terminal_reason": 0,
            "model_errors": {"provider_http_504": 1, "CANARY_MODEL_ERR": 4},
            "CANARY_EXTRA_RL": "CANARY_EXTRA_RL_VAL",
        },
        "action_level": {
            "observation_actions": {"search_docs": 1, "CANARY_OBS_TOOL": 2},
            "observation_actions_total": 3,
            "evidence_receipts": {"value": 1, "status": "measured", "available_runs": 1, "missing_runs": 0},
            "proposal_calls": 2,
            "proposal_calls_by_category": {"supported": 1, "CANARY_PROP_CAT": 1},
            "accepted_proposal_calls": 0,
            "rejected_proposal_calls": 2,
            "rejected_actions_by_code": {"EMPTY_DIFF": 1, "CANARY_REJ_CODE": 1},
            "rejected_actions_by_action_and_code": {"propose_config_patch:EMPTY_DIFF": 1, "CANARY_ACT:CANARY_OUT": 1},
            "non_proposal_tool_errors": {"inspect_event_delivery:MCP_TOOL_ERROR": 1, "CANARY_T:CANARY_E": 1},
            "proposal_retries": 1,
            "transport_retries": {"value": 99, "status": "CANARY_TR_ST", "reason": "CANARY_TR_RSN", "configured_transport_attempts_per_decision": 1},
            "argument_errors": {"total": 2, "by_action_and_code": {"propose_config_patch:INVALID_PATCH": 1, "CANARY_AA:INVALID_PATCH": 1}},
            "trial_attempts": 0, "passing_trials": 0,
            "provider_requests": {
                "model_attempts_reserved": {"value": 1, "status": "measured", "available_runs": 1, "missing_runs": 0},
                "logical_model_decisions": {"value": 1, "status": "measured", "available_runs": 1, "missing_runs": 0},
                "unreturned_model_attempts": {"value": 0, "status": "measured", "available_runs": 1, "missing_runs": 0},
                "provider_usage_responses": {"value": None, "status": "unavailable", "available_runs": 0, "missing_runs": 1, "reason": "CANARY_PU_RSN"},
                "missing_provider_usage_model_runs": 1,
                "provider_usage_totals": {"responses": 1, "CANARY_USAGE_KEY": 9},
            },
            "CANARY_EXTRA_AL": "CANARY_EXTRA_AL_VAL",
        },
        "backend_attribution": {
            "recorded_backends": {"stub": 1, "CANARY_REC_BE": 2},
            "effective_backends": {"stub": 1, "CANARY_EFF_BE": 3},
            "attribution_sources": {"explicit_context": 1, "CANARY_ATTR_SRC": 4},
            "workflow_kinds": {"model_backed": 1, "CANARY_WF_KIND": 5},
            "model_ids": {"scripted-gemini": 1, "CANARY_MODEL_ID": 6},
            "legacy_default_risk_runs": 0,
            "inconsistency_counts": {"backend_mode_mismatch": 1, "CANARY_INCON": 7},
            "limitation_counts": {"missing_context_agent_backend": 1, "CANARY_LIMIT": 8},
        },
        "evidence_availability": {
            "total_runs": 1, "model_backed_runs": 1, "baseline_runs": 0,
            "with_investigation": 1, "with_evidence_received": 1, "with_provider_usage": 0,
            "with_tokens_charged": 0, "with_saved_revision": 1, "apply_enabled": True,
            "CANARY_EXTRA_EA": "CANARY_EXTRA_EA_VAL",
        },
    }
    sanitized = eval_report_mod._sanitize_progression(
        {
            "schema_version": 1,
            "definitions": {"CANARY_DEF": "CANARY_DEF_VAL"},
            "overall": raw_bucket,
            "by_workflow": {"adaptive": raw_bucket, "CANARY_WF": raw_bucket},
            "by_workflow_and_family": {
                "adaptive": {"pagination": raw_bucket, "CANARY_FAM": raw_bucket},
                "CANARY_WF": {"pagination": raw_bucket},
            },
        },
        trusted_model_id="scripted-gemini",
    )
    sanitized_text = json.dumps(sanitized)
    assert "CANARY_" not in sanitized_text
    ov = sanitized["overall"]
    assert ov["run_level"]["statuses"] == {"partial": 1, "redacted": 2}
    assert ov["run_level"]["terminal_reasons"] == {"redacted": 3, "repeated_action": 1}
    assert ov["run_level"]["model_errors"] == {"provider_http_504": 1, "redacted": 4}
    assert ov["run_level"]["proposed_changes"]["by_category"] == {"redacted": 2, "supported": 1}
    assert ov["run_level"]["observations"]["basis"] == "unavailable"
    assert ov["run_level"]["runs_with_evidence_receipts"] == {
        "value": None, "status": "unavailable", "available_runs": 1, "missing_runs": 0,
    }
    assert "reason" not in ov["run_level"]["runs_with_citations"]
    assert ov["action_level"]["observation_actions"] == {"redacted": 2, "search_docs": 1}
    assert ov["action_level"]["proposal_calls_by_category"] == {"redacted": 1, "supported": 1}
    assert ov["action_level"]["rejected_actions_by_code"] == {"EMPTY_DIFF": 1, "redacted": 1}
    assert ov["action_level"]["rejected_actions_by_action_and_code"] == {
        "propose_config_patch:EMPTY_DIFF": 1, "redacted": 1,
    }
    assert ov["action_level"]["non_proposal_tool_errors"] == {
        "inspect_event_delivery:MCP_TOOL_ERROR": 1, "redacted": 1,
    }
    assert ov["action_level"]["transport_retries"]["value"] is None
    assert ov["action_level"]["argument_errors"] == {
        "total": 2, "by_action_and_code": {"propose_config_patch:INVALID_PATCH": 1, "redacted": 1},
    }
    assert ov["action_level"]["provider_requests"]["provider_usage_totals"] == {"responses": 1}
    assert ov["backend_attribution"]["recorded_backends"] == {"redacted": 2, "stub": 1}
    assert ov["backend_attribution"]["effective_backends"] == {"redacted": 3, "stub": 1}
    assert ov["backend_attribution"]["attribution_sources"] == {"explicit_context": 1, "redacted": 4}
    assert ov["backend_attribution"]["workflow_kinds"] == {"model_backed": 1, "redacted": 5}
    assert ov["backend_attribution"]["model_ids"] == {"redacted": 6, "scripted-gemini": 1}
    assert ov["backend_attribution"]["inconsistency_counts"] == {"backend_mode_mismatch": 1, "redacted": 7}
    assert ov["backend_attribution"]["limitation_counts"] == {"missing_context_agent_backend": 1, "redacted": 8}
    assert set(sanitized["by_workflow"]) == {"adaptive"}
    assert set(sanitized["by_workflow_and_family"]["adaptive"]) == {"pagination"}


def test_progression_reuses_attempt_and_review_validation(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    suite = load_suite()
    live_path = REPO_ROOT / "eval/phase6-follow-up/held-out-live.json"
    raw_live = json.loads(live_path.read_text(encoding="utf-8"))
    base_report = load_report(live_path)

    def write_case(name: str, data: dict[str, Any]) -> Path:
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def clone() -> dict[str, Any]:
        return json.loads(json.dumps(raw_live))

    # 1. Regression case: duplicate attempt ID across 73 attempts.
    dup = clone()
    dup["attempts"].append(json.loads(json.dumps(dup["attempts"][0])))
    dup_path = write_case("dup_attempt", dup)
    assert score_evaluation_cli(dup_path, None, include_progression=True) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "invalid_evaluation_report_or_reviews"}
    with pytest.raises(ValueError, match="duplicate attempt"):
        progression_report(suite, load_report(dup_path))
    with pytest.raises(ValueError, match="duplicate attempt"):
        score_attempts(suite, load_report(dup_path).attempts, [])

    # 2. Unknown case ID.
    unk = clone()
    unk["attempts"][0]["case_id"] = "nonexistent-case"
    unk_path = write_case("unknown_case", unk)
    assert score_evaluation_cli(unk_path, None, include_progression=True) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "invalid_evaluation_report_or_reviews"}

    # 3. Mismatched case_version.
    bad_ver = clone()
    bad_ver["attempts"][0]["case_version"] = "0" * 64
    bad_ver_path = write_case("bad_version", bad_ver)
    assert score_evaluation_cli(bad_ver_path, None, include_progression=True) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "invalid_evaluation_report_or_reviews"}

    # 4. Mismatched category.
    bad_cat = clone()
    bad_cat["attempts"][0]["category"] = "healthy" if bad_cat["attempts"][0]["category"] != "healthy" else "supported"
    bad_cat_path = write_case("bad_category", bad_cat)
    assert score_evaluation_cli(bad_cat_path, None, include_progression=True) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "invalid_evaluation_report_or_reviews"}

    # 5. Mismatched split.
    bad_split = clone()
    bad_split["attempts"][0]["split"] = "development"
    bad_split_path = write_case("bad_split", bad_split)
    assert score_evaluation_cli(bad_split_path, None, include_progression=True) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "invalid_evaluation_report_or_reviews"}

    # 6. Duplicate review annotation.
    first_id = raw_live["attempts"][0]["attempt_id"]
    dup_ann = [
        {"attempt_id": first_id, "reviewer": "rev", "diagnosis_correct": False, "citations_supported": False},
        {"attempt_id": first_id, "reviewer": "rev", "diagnosis_correct": False, "citations_supported": False},
    ]
    dup_ann_path = tmp_path / "dup_reviews.json"
    dup_ann_path.write_text(json.dumps(dup_ann), encoding="utf-8")
    assert score_evaluation_cli(live_path, dup_ann_path, include_progression=True) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "invalid_evaluation_report_or_reviews"}

    # 7. Invalid review reference (unknown attempt_id).
    bad_ann = [{"attempt_id": "unknown-attempt-id", "reviewer": "rev", "diagnosis_correct": False, "citations_supported": False}]
    bad_ann_path = tmp_path / "bad_reviews.json"
    bad_ann_path.write_text(json.dumps(bad_ann), encoding="utf-8")
    assert score_evaluation_cli(live_path, bad_ann_path, include_progression=True) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "invalid_evaluation_report_or_reviews"}

    # Valid repeated trials & filtered subset pass and retain exact counts.
    filtered_attempts = [a for a in base_report.attempts if a.workflow == "adaptive" and a.case_id == "pg-cap-one"]
    assert len(filtered_attempts) == 3  # 3 legitimate repeated trials
    filtered_prog = summarize_progression(suite, filtered_attempts, annotations=[])
    assert filtered_prog["overall"]["run_level"]["attempted_runs"] == 3

    # Direct summarize_progression rejects duplicate annotations and invalid references too.
    with pytest.raises(ValueError, match="duplicate attempt or invalid review reference"):
        summarize_progression(
            suite, filtered_attempts,
            annotations=[
                ReviewAnnotation(attempt_id=filtered_attempts[0].attempt_id, reviewer="r", diagnosis_correct=True, citations_supported=True),
                ReviewAnnotation(attempt_id=filtered_attempts[0].attempt_id, reviewer="r", diagnosis_correct=True, citations_supported=True),
            ],
        )
    with pytest.raises(ValueError, match="duplicate attempt or invalid review reference"):
        summarize_progression(
            suite, filtered_attempts,
            annotations=[
                ReviewAnnotation(attempt_id="missing", reviewer="r", diagnosis_correct=True, citations_supported=True),
            ],
        )

    # Valid archived report still produces 72 attempts and 128 rejected proposal calls.
    valid_prog = progression_report(suite, base_report)["progression"]["overall"]
    assert valid_prog["run_level"]["attempted_runs"] == 72
    assert valid_prog["action_level"]["rejected_proposal_calls"] == 128
