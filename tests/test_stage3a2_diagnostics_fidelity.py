"""Offline Stage 3A.2 tests for refusal diagnostics, insufficient-evidence fidelity, and explanations."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from decimal import Decimal
import importlib.util
import json
import logging
from pathlib import Path
import time
from typing import Any, cast

from google.genai import types
from google.oauth2.credentials import Credentials
import httpx
from mcp.types import CallToolResult, Tool
import pytest

from api_debugger import investigation as investigation_mod
from api_debugger.accounting import reported_usage_charge
from api_debugger.config import LiveProbeSettings
from api_debugger.evaluation_baselines import candidate_changes, run_baseline
from api_debugger.evaluation_run import load_report
from api_debugger.evaluation_scoring import Attempt, case_version, score_attempt
from api_debugger.evaluation_suite import build_fixture, load_suite
from api_debugger.investigation import (
    MAX_DISPATCH_DIAGNOSTICS,
    PARTIAL_SUMMARIES,
    Counters,
    DocumentCitation,
    Evidence,
    EvidenceReceipt,
    FinishInvestigation,
    InvestigationReport,
    InvestigationState,
    RunContext,
    accept_action,
    build_report,
    investigation_graph,
    summarize_evidence_categories,
)
from api_debugger.investigation_worker import _build_strict_serializer
from api_debugger.live_probe import (
    InputAllowanceExceeded,
    LocalAttemptLimits,
    ModelBudgetRefused,
    ModelInputDiagnostic,
    model_client,
    model_input_material,
    pack_content,
    serialized_model_input_bytes,
)
from api_debugger.phase4_smoke import suite_public
from api_debugger.schema_bridge import ToolCatalog, function_declaration

pytestmark = pytest.mark.offline

SNAPSHOT = "a" * 64
REPO_ROOT = Path(__file__).resolve().parents[1]
SECRET_CANARY = "mcp-secret-canary-token-32chars!!"
PROMPT_CANARY = "RAW_PROMPT_PRIVATE_CANARY_98765"
SIG_CANARY = b"RAW_THOUGHT_SIG_BYTES_CANARY_111"
REASON_CANARY = "PRIVATE_REASONING_CANARY_55555"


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


def _catalog() -> ToolCatalog:
    tool = Tool(
        name="get_request_details",
        description="Inspect one request",
        inputSchema={
            "type": "object",
            "properties": {"request_ref": {"type": "string"}},
            "required": ["request_ref"],
            "additionalProperties": False,
        },
    )
    return ToolCatalog({tool.name: tool}, (function_declaration(tool),), "fp-stage3a2")


class _UnusedSession:
    async def call_tool(self, name: str, args: dict[str, Any]) -> CallToolResult:
        pytest.fail(f"Unexpected MCP call {name}({args})")


def _base_state(
    goal: str,
    *,
    evidence: dict[str, Evidence] | None = None,
    history: list[str] | None = None,
    diagnostics: list[dict[str, Any]] | None = None,
    evidence_received: list[EvidenceReceipt] | None = None,
) -> InvestigationState:
    context = RunContext(
        integration_ref="lab-demo", corpus_snapshot_id=SNAPSHOT,
        model_id="gemini-3.8-flash", agent_backend="live",
    )
    state: InvestigationState = {
        "user_goal": goal,
        "context": context,
        "provider_history": history if history is not None else [pack_content(types.Content(
            role="user", parts=[types.Part(text=goal)],
        ))],
        "evidence": evidence or {},
        "previous_actions": {},
        "counters": Counters(),
        "action_trace": [],
        "terminal_reason": None,
        "accepted_action": None,
    }
    if diagnostics is not None:
        state["model_dispatch_diagnostics"] = diagnostics
    if evidence_received is not None:
        state["evidence_received"] = evidence_received
    return state


def _sample_receipt() -> list[EvidenceReceipt]:
    return [EvidenceReceipt(
        tool="get_request_details", trace_index=0,
        observation={"data": {"route": "/v1/customers", "http_status": 200}, "evidence_refs": ["lab-demo:request:1"]},
    )]


def _parse_diag_logs(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for record in caplog.records:
        msg = record.getMessage()
        if msg.startswith("model_dispatch_diagnostic "):
            entries.append(json.loads(msg.removeprefix("model_dispatch_diagnostic ")))
    return entries


def _load_test_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sample_evidence() -> dict[str, Evidence]:
    chunk_id = "b" * 64
    return {
        "lab-demo:request:1": Evidence(evidence_ref="lab-demo:request:1", observed_via="get_request_details"),
        "lab-demo:delivery:1": Evidence(evidence_ref="lab-demo:delivery:1", observed_via="inspect_event_delivery"),
        chunk_id: Evidence(
            evidence_ref=chunk_id,
            observed_via="search_docs",
            document=DocumentCitation(
                chunk_id=chunk_id, snapshot_id=SNAPSHOT, api_version="v1",
                source_path="corpus/customers-v1.md", source_revision="rev1", section_anchor="#pagination",
            ),
        ),
    }


def test_insufficient_evidence_preserves_sanitized_explanation_questions_and_validated_refs() -> None:
    ledger = _sample_evidence()
    explanation = f"Delivery receipt missing after {SECRET_CANARY}; cannot confirm subscription filter."
    unresolved = [f"Did upstream emit an event for {SECRET_CANARY}?"]
    call = types.FunctionCall(
        name="finish_investigation",
        args={
            "outcome_proposal": "insufficient_evidence",
            "explanation": explanation,
            "evidence_refs": ["lab-demo:request:1", "lab-demo:request:1"],
            "unresolved_questions": unresolved,
        },
    )
    reason, action = accept_action("finish_investigation", call, ledger, SECRET_CANARY)
    assert reason == "insufficient_evidence"
    assert isinstance(action, FinishInvestigation)

    state = _base_state("Updates are missing", evidence=ledger)
    state["terminal_reason"] = reason
    state["accepted_action"] = action
    report = build_report(state)

    assert report.status == "partial"
    assert report.terminal_reason == "insufficient_evidence"
    assert report.summary == "Delivery receipt missing after [redacted]; cannot confirm subscription filter."
    assert report.unresolved_questions == ["Did upstream emit an event for [redacted]?"]
    assert SECRET_CANARY not in report.model_dump_json()
    # Retains only validated cited references (deduplicated), not uncited ledger entries.
    assert [item.evidence_ref for item in report.citations] == ["lab-demo:request:1"]

    # Partial insufficient_evidence never counts as a diagnosed/verified resolution.
    suite = load_suite()
    case, = suite.select(ids=["pg-first-batch"])
    attempt = Attempt(
        attempt_id="att-insuff", case_id=case.id, case_version=case_version(suite, case),
        fixture_version="fv", category=case.category, split=case.split,
        workflow="adaptive", trial=1, integration_ref="lab-demo", investigation=report,
    )
    scores = score_attempt(attempt, case, None)
    assert scores["verified_resolution"] is False
    assert scores["false_resolution"] is False
    assert report.status != "diagnosed"

    # Also verify a fabricated ref inside a direct FinishInvestigation state is excluded by build_report().
    malformed_state = _base_state("Updates are missing", evidence=ledger)
    malformed_state["terminal_reason"] = "insufficient_evidence"
    malformed_state["accepted_action"] = FinishInvestigation(
        outcome_proposal="insufficient_evidence",
        explanation="Specific gap explanation.",
        evidence_refs=["lab-demo:request:1", "fabricated-ref"],
        unresolved_questions=["Need logs."],
    )
    malformed_report = build_report(malformed_state)
    assert [item.evidence_ref for item in malformed_report.citations] == ["lab-demo:request:1"]


def test_fabricated_and_unsupported_refs_rejected_without_disclosing_secrets() -> None:
    ledger = _sample_evidence()
    doc_only = "b" * 64

    # Fabricated ref containing secret canary is rejected as unsupported_claim.
    fab_call = types.FunctionCall(
        name="finish_investigation",
        args={
            "outcome_proposal": "insufficient_evidence",
            "explanation": f"Missing {SECRET_CANARY}",
            "evidence_refs": [f"fabricated-{SECRET_CANARY}"],
        },
    )
    reason, action = accept_action("finish_investigation", fab_call, ledger, SECRET_CANARY)
    assert reason == "unsupported_claim"
    assert action is None
    state = _base_state("Symptom", evidence=ledger)
    state["terminal_reason"] = reason
    state["accepted_action"] = action
    report = build_report(state)
    assert report.status == "partial"
    assert report.summary == PARTIAL_SUMMARIES["unsupported_claim"]
    assert SECRET_CANARY not in report.model_dump_json()

    # Existing diagnosis acceptance rule unchanged: doc-only diagnosis is still unsupported_claim.
    doc_diag = types.FunctionCall(
        name="finish_investigation",
        args={
            "outcome_proposal": "diagnosis",
            "explanation": "Docs say v1.",
            "evidence_refs": [doc_only],
        },
    )
    assert accept_action("finish_investigation", doc_diag, ledger, SECRET_CANARY) == ("unsupported_claim", None)


def test_exact_unicode_byte_accounting_and_pre_dispatch_refusal_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="api_debugger.investigation")
    unicode_goal = f"日本語 🚀 café {PROMPT_CANARY} {SECRET_CANARY}"
    contents = [types.Content(
        role="user",
        parts=[
            types.Part(text=unicode_goal, thought_signature=SIG_CANARY),
            types.Part(text=REASON_CANARY, thought=True),
        ],
    )]
    cfg = types.GenerateContentConfig(max_output_tokens=1024)
    material = model_input_material(contents, cfg)
    expected_bytes = len(json.dumps([c.model_dump(mode="json") for c in material]).encode("utf-8"))
    assert serialized_model_input_bytes(material) == expected_bytes

    # Exact boundary: limit == expected_bytes admits; limit == expected_bytes - 1 refuses before send.
    admit_limits = LocalAttemptLimits(_settings(probe_input_token_allowance=expected_bytes))
    assert admit_limits.reserve_model(material) == 1
    refuse_limits = LocalAttemptLimits(_settings(probe_input_token_allowance=expected_bytes - 1))
    with pytest.raises(InputAllowanceExceeded) as exc_info:
        refuse_limits.reserve_model(material)
    assert exc_info.value.diagnostic.estimate == expected_bytes
    assert exc_info.value.diagnostic.limit == expected_bytes - 1
    assert exc_info.value.diagnostic.reserved is False
    assert exc_info.value.diagnostic.dispatched is False
    assert exc_info.value.diagnostic.response_received is False
    assert exc_info.value.diagnostic.model_attempt == 1
    assert exc_info.value.diagnostic.refusal_code == "input_allowance_exceeded"
    assert refuse_limits.model_requests == 0

    # End-to-end graph refusal before provider dispatch (zero Vertex/mocked HTTP calls).
    requests_sent: list[httpx.Request] = []

    def transport(request: httpx.Request) -> httpx.Response:
        requests_sent.append(request)
        return httpx.Response(200, json={"candidates": []})

    client = model_client(
        _settings(probe_input_token_allowance=1),
        credentials=Credentials(token="mock-auth-header-canary"),
        transport=httpx.MockTransport(transport),
    )
    ledger = _sample_evidence()
    state = _base_state(
        unicode_goal, evidence=ledger, history=[pack_content(contents[0])],
        evidence_received=_sample_receipt(),
    )
    settings = _settings(probe_input_token_allowance=1)
    limits = LocalAttemptLimits(settings)
    graph = investigation_graph(_UnusedSession(), _catalog(), client, settings, limits, state["context"], SECRET_CANARY)  # type: ignore[arg-type]
    try:
        report = build_report(cast(InvestigationState, asyncio.run(graph.ainvoke(state))))
    finally:
        client.close()

    assert requests_sent == []
    assert report.counters.model_attempts == 0
    assert report.counters.tokens_reserved == 0
    assert report.status == "partial"
    assert report.terminal_reason == "budget_exhausted"
    assert report.model_error == "input_allowance_exceeded"
    assert report.model_input_diagnostic is not None
    assert report.model_dispatch_diagnostics is not None
    assert len(report.model_dispatch_diagnostics) == 1
    diag = report.model_input_diagnostic
    assert diag == report.model_dispatch_diagnostics[0]
    assert diag.reserved is False
    assert diag.dispatched is False
    assert diag.response_received is False
    assert diag.model_attempt == 1
    assert diag.refusal_code == "input_allowance_exceeded"
    assert diag.estimate > diag.limit == 1
    assert diag.evidence_categories == {"delivery": 1, "document": 1, "request": 1}
    assert diag.evidence_ref_count == 3
    assert diag.message_count == 1
    assert diag.remaining_model_attempts == settings.max_model_turns
    assert diag.remaining_tokens == settings.max_run_tokens
    assert report.evidence_received is not None
    assert report.evidence_received[0].first_model_attempt is None
    log_entries = _parse_diag_logs(caplog)
    assert [entry["phase"] for entry in log_entries] == ["outcome"]

    # Sensitive values never appear in diagnostics or INFO logs.
    diag_blob = report.model_input_diagnostic.model_dump_json() + json.dumps(caplog.messages)
    for canary in (PROMPT_CANARY, SECRET_CANARY, REASON_CANARY, "mock-auth-header-canary", "lab-demo:request:1", "b" * 64):
        assert canary not in diag_blob
    assert SIG_CANARY.decode("ascii") not in diag_blob


def test_diagnostics_distinguish_dispatched_from_refused_and_stay_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Turn 1 dispatches and receives finish_investigation? Instead emit one MCP call,
    # then hit max_model_turns=1 on Turn 2 so attempted=2 vs dispatched=1.
    requests_sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_sent.append(request)
        return httpx.Response(200, json={"candidates": [{
            "content": {
                "role": "model",
                "parts": [{"functionCall": {
                    "name": "get_request_details", "id": "call-1", "args": {"request_ref": "lab-demo:request:1"},
                }}],
            },
            "finishReason": "STOP",
        }]})

    class _ReqSession:
        async def call_tool(self, _name: str, _args: dict[str, Any]) -> CallToolResult:
            return CallToolResult(content=[], structuredContent={
                "status": "ok",
                "data": {"route": "/v1/customers", "http_status": 200},
                "evidence_refs": ["lab-demo:request:1"],
            })

    settings = _settings(max_model_turns=1, max_attempts_per_request=1)
    client = model_client(settings, credentials=Credentials(token="mock"), transport=httpx.MockTransport(handler))
    # Pre-seed MAX_DISPATCH_DIAGNOSTICS entries to prove the list stays bounded.
    seeded_diags = [
        ModelInputDiagnostic(
            estimate=10, limit=45000, remaining_model_attempts=1, remaining_tokens=1000,
            remaining_cost_usd=Decimal("0.10"), remaining_active_seconds=10.0,
            model_attempt=i, dispatched=True,
        ).model_dump(mode="json", exclude_none=True)
        for i in range(1, MAX_DISPATCH_DIAGNOSTICS + 1)
    ]
    state = _base_state("Check requests", diagnostics=seeded_diags)
    limits = LocalAttemptLimits(settings)
    graph = investigation_graph(_ReqSession(), _catalog(), client, settings, limits, state["context"], SECRET_CANARY)  # type: ignore[arg-type]
    try:
        report = build_report(cast(InvestigationState, asyncio.run(graph.ainvoke(state))))
    finally:
        client.close()

    assert len(requests_sent) == 1
    assert report.counters.model_attempts == 1
    assert report.terminal_reason == "budget_exhausted"
    assert report.model_error == "budget_exhausted"
    assert report.model_dispatch_diagnostics is not None
    assert len(report.model_dispatch_diagnostics) == MAX_DISPATCH_DIAGNOSTICS
    last_two = report.model_dispatch_diagnostics[-2:]
    assert last_two[0].reserved is True
    assert last_two[0].dispatched is True
    assert last_two[0].response_received is True
    assert last_two[0].refusal_code is None
    assert last_two[1].reserved is False
    assert last_two[1].dispatched is False
    assert last_two[1].response_received is False
    assert last_two[1].refusal_code == "budget_exhausted"
    assert last_two[1].model_attempt == 2
    assert report.model_input_diagnostic == last_two[1]
    assert summarize_evidence_categories(_sample_evidence()) == (
        {"delivery": 1, "document": 1, "request": 1}, 3,
    )

    # Also verify direct ModelBudgetRefused from reserve_model carries diagnostic.
    empty_limits = LocalAttemptLimits(_settings(max_model_turns=1, max_attempts_per_request=1))
    empty_limits.reserve_model([])
    with pytest.raises(ModelBudgetRefused, match="probe_budget_exhausted") as exc_info:
        empty_limits.reserve_model([])
    assert exc_info.value.diagnostic.reserved is False
    assert exc_info.value.diagnostic.dispatched is False
    assert exc_info.value.diagnostic.response_received is False
    assert exc_info.value.diagnostic.remaining_model_attempts == 0

    # Strict msgpack checkpoint serializer accepts plain-dict diagnostics without new types.
    monkeypatch.setenv("LANGGRAPH_STRICT_MSGPACK", "true")
    from langgraph.checkpoint.serde import _msgpack
    monkeypatch.setattr(_msgpack, "STRICT_MSGPACK_ENABLED", True)
    serializer = _build_strict_serializer()
    raw_state = {"model_dispatch_diagnostics": [d.model_dump(mode="json", exclude_none=True) for d in last_two]}
    assert serializer.loads_typed(serializer.dumps_typed(raw_state)) == raw_state


def test_legacy_report_diagnostics_remain_compatible() -> None:
    live_path = REPO_ROOT / "eval/phase6-follow-up/held-out-live.json"
    report = load_report(live_path)
    diags = [a.investigation.model_input_diagnostic for a in report.attempts if a.investigation and a.investigation.model_input_diagnostic]
    assert len(diags) == 53
    for diag in diags:
        assert diag.model_attempt is None
        assert diag.dispatched is None
        assert diag.refusal_code is None
        assert diag.evidence_categories is None
    for att in report.attempts:
        if att.investigation is not None:
            assert att.investigation.model_dispatch_diagnostics is None

    legacy_inv = InvestigationReport.model_validate({
        "status": "partial",
        "terminal_reason": "insufficient_evidence",
        "context": {
            "integration_ref": "lab-demo",
            "corpus_snapshot_id": SNAPSHOT,
            "model_id": "scripted-gemini",
        },
        "counters": {},
        "action_trace": [],
        "citations": [],
        "summary": PARTIAL_SUMMARIES["insufficient_evidence"],
    })
    assert legacy_inv.model_input_diagnostic is None
    assert legacy_inv.model_dispatch_diagnostics is None
    assert legacy_inv.unresolved_questions == []


def test_deterministic_pg_cap_one_explanation_avoids_contract_mandate_claim() -> None:
    suite = load_suite()
    case, = suite.select(ids=["pg-cap-one"])
    fixture = build_fixture(suite.fixtures[case.fixture], "lab-demo")
    public = suite_public(case, fixture)

    # Candidate selection and order remain strictly unchanged.
    changes = list(candidate_changes(fixture, public, "deterministic"))
    assert [(ch.path, ch.value) for ch in changes] == [("/pagination/max_requests", 3)]

    class _StubCorpus:
        snapshot_id = SNAPSHOT

        def search(self, *_args: Any, **_kwargs: Any) -> list[Any]:
            return []

    report, _, _, _ = run_baseline(fixture, public, _StubCorpus(), "deterministic", LocalAttemptLimits(_settings()))  # type: ignore[arg-type]
    assert report.status == "candidate_ready_for_review"
    assert len(report.proposals) == 1
    explanation = report.proposals[0].explanation
    assert "cursor continuation" in explanation
    assert "seeded fixture" in explanation
    assert "differs from the contract value" not in explanation


def test_persist_failure_after_reservation_records_undispatched_and_retains_budget(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="api_debugger.investigation")
    requests_sent: list[httpx.Request] = []
    settings = _settings()

    def persist_boom(_limits: LocalAttemptLimits) -> None:
        raise RuntimeError(f"persist failed {SECRET_CANARY}")

    limits = LocalAttemptLimits(settings, persist=persist_boom)
    client = model_client(
        settings,
        credentials=Credentials(token="mock-auth-header-canary"),
        transport=httpx.MockTransport(lambda req: (requests_sent.append(req), httpx.Response(200, json={}))[1]),
    )
    state = _base_state(
        PROMPT_CANARY, evidence=_sample_evidence(), evidence_received=_sample_receipt(),
    )
    graph = investigation_graph(_UnusedSession(), _catalog(), client, settings, limits, state["context"], SECRET_CANARY)  # type: ignore[arg-type]
    try:
        report = build_report(cast(InvestigationState, asyncio.run(graph.ainvoke(state))))
    finally:
        client.close()

    assert requests_sent == []
    assert limits.model_requests == 1
    assert limits.tokens_charged == limits.per_request_tokens
    assert limits.cost_charged == limits.per_request_cost
    assert report.counters.model_attempts == 1
    assert report.counters.logical_model_decisions == 0
    assert report.terminal_reason == "model_failed"
    assert report.model_error == "invariant_failed"
    assert report.model_input_diagnostic is not None
    assert report.model_dispatch_diagnostics is not None
    assert len(report.model_dispatch_diagnostics) == 1
    diag = report.model_input_diagnostic
    assert diag == report.model_dispatch_diagnostics[0]
    assert diag.reserved is True
    assert diag.dispatched is False
    assert diag.response_received is False
    assert diag.refusal_code == "invariant_failed"
    assert report.evidence_received is not None
    assert report.evidence_received[0].first_model_attempt is None
    log_entries = _parse_diag_logs(caplog)
    assert [entry["phase"] for entry in log_entries] == ["outcome"]
    assert log_entries[0]["reserved"] is True
    assert log_entries[0]["dispatched"] is False
    assert log_entries[0]["response_received"] is False
    diag_blob = diag.model_dump_json() + json.dumps(caplog.messages)
    for canary in (PROMPT_CANARY, SECRET_CANARY, "mock-auth-header-canary", "lab-demo:request:1"):
        assert canary not in diag_blob
    report_blob = report.model_dump_json()
    for canary in (PROMPT_CANARY, SECRET_CANARY, "mock-auth-header-canary"):
        assert canary not in report_blob


def test_deadline_expiration_after_reservation_records_undispatched_and_retains_budget(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="api_debugger.investigation")
    requests_sent: list[httpx.Request] = []
    settings = _settings()

    def expire_after_reserve(lim: LocalAttemptLimits) -> None:
        lim.deadline = time.monotonic() - 1.0

    limits = LocalAttemptLimits(settings, persist=expire_after_reserve)
    client = model_client(
        settings,
        credentials=Credentials(token="mock-auth-header-canary"),
        transport=httpx.MockTransport(lambda req: (requests_sent.append(req), httpx.Response(200, json={}))[1]),
    )
    state = _base_state(
        PROMPT_CANARY, evidence=_sample_evidence(), evidence_received=_sample_receipt(),
    )
    graph = investigation_graph(_UnusedSession(), _catalog(), client, settings, limits, state["context"], SECRET_CANARY)  # type: ignore[arg-type]
    try:
        report = build_report(cast(InvestigationState, asyncio.run(graph.ainvoke(state))))
    finally:
        client.close()

    assert requests_sent == []
    assert limits.model_requests == 1
    assert limits.tokens_charged == limits.per_request_tokens
    assert report.counters.model_attempts == 1
    assert report.terminal_reason == "deadline_exhausted"
    assert report.model_error == "deadline_exhausted"
    assert report.model_input_diagnostic is not None
    assert report.model_dispatch_diagnostics is not None
    assert len(report.model_dispatch_diagnostics) == 1
    diag = report.model_input_diagnostic
    assert diag.reserved is True
    assert diag.dispatched is False
    assert diag.response_received is False
    assert diag.refusal_code == "deadline_exhausted"
    assert diag.remaining_active_seconds == 0.0
    assert report.evidence_received is not None
    assert report.evidence_received[0].first_model_attempt is None
    log_entries = _parse_diag_logs(caplog)
    assert [entry["phase"] for entry in log_entries] == ["outcome"]
    assert log_entries[0]["refusal_code"] == "deadline_exhausted"


def test_successful_sdk_dispatch_orders_pre_dispatch_log_and_measures_input_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="api_debugger.investigation")
    events: list[str] = []
    byte_calls = 0
    real_measure = investigation_mod.serialized_model_input_bytes

    def counting_measure(contents: Any) -> int:
        nonlocal byte_calls
        byte_calls += 1
        return real_measure(contents)

    monkeypatch.setattr(investigation_mod, "serialized_model_input_bytes", counting_measure)

    class _OrderHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            msg = record.getMessage()
            if msg.startswith("model_dispatch_diagnostic "):
                events.append(json.loads(msg.removeprefix("model_dispatch_diagnostic "))["phase"])

    inv_logger = logging.getLogger("api_debugger.investigation")
    order_handler = _OrderHandler()
    inv_logger.addHandler(order_handler)

    class _RecordingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            events.append("sdk_send")
            return httpx.Response(200, json={
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [{
                            "thoughtSignature": "UkFXX1RIT1VHSFRfU0lHX0JZVEVTX0NBTkFSWV8xMTE=",
                            "functionCall": {
                                "name": "finish_investigation",
                                "id": "call-finish",
                                "args": {
                                    "outcome_proposal": "diagnosis",
                                    "explanation": "Observed request route mismatch.",
                                    "evidence_refs": ["lab-demo:request:1"],
                                },
                            },
                        }],
                    },
                    "finishReason": "STOP",
                }],
                "usageMetadata": {
                    "promptTokenCount": 1000,
                    "candidatesTokenCount": 200,
                    "totalTokenCount": 1200,
                },
            })

    settings = _settings()
    limits = LocalAttemptLimits(settings)
    expected_charge = reported_usage_charge(
        {"prompt_token_count": 1000, "candidates_token_count": 200, "total_token_count": 1200},
        input_allowance=settings.probe_input_token_allowance,
        reserved_tokens=limits.per_request_tokens,
        reserved_cost=limits.per_request_cost,
        input_rate=settings.probe_input_usd_per_million,
        output_rate=settings.probe_output_usd_per_million,
    )
    assert expected_charge is not None
    client = model_client(
        settings,
        credentials=Credentials(token="mock-auth-header-canary"),
        transport=_RecordingTransport(),
    )
    state = _base_state(
        PROMPT_CANARY, evidence=_sample_evidence(), evidence_received=_sample_receipt(),
    )
    graph = investigation_graph(_UnusedSession(), _catalog(), client, settings, limits, state["context"], SECRET_CANARY)  # type: ignore[arg-type]
    try:
        report = build_report(cast(InvestigationState, asyncio.run(graph.ainvoke(state))))
    finally:
        inv_logger.removeHandler(order_handler)
        client.close()

    assert events == ["pre_dispatch", "sdk_send", "outcome"]
    assert byte_calls == 1
    assert limits.model_requests == 1
    assert limits.tokens_charged == expected_charge.tokens
    assert limits.cost_charged == expected_charge.cost
    assert report.status == "diagnosed"
    assert report.model_input_diagnostic is None
    assert report.model_dispatch_diagnostics is not None
    assert len(report.model_dispatch_diagnostics) == 1
    diag = report.model_dispatch_diagnostics[0]
    assert diag.reserved is True
    assert diag.dispatched is True
    assert diag.response_received is True
    assert diag.refusal_code is None
    assert diag.model_attempt == 1
    assert diag.remaining_model_attempts == settings.max_model_turns - 1
    assert diag.remaining_tokens == settings.max_run_tokens - expected_charge.tokens
    assert diag.remaining_cost_usd == settings.max_estimated_run_cost - expected_charge.cost
    assert report.evidence_received is not None
    assert report.evidence_received[0].first_model_attempt == 1
    log_entries = _parse_diag_logs(caplog)
    assert log_entries[0]["phase"] == "pre_dispatch"
    assert log_entries[0]["reserved"] is True
    assert log_entries[0]["dispatched"] is True
    assert log_entries[0]["response_received"] is False
    assert log_entries[0]["remaining_model_attempts"] == settings.max_model_turns - 1
    assert log_entries[0]["remaining_tokens"] == settings.max_run_tokens - limits.per_request_tokens
    assert Decimal(log_entries[0]["remaining_cost_usd"]) == settings.max_estimated_run_cost - limits.per_request_cost
    assert log_entries[1]["phase"] == "outcome"
    assert log_entries[1]["response_received"] is True
    assert log_entries[1]["remaining_tokens"] == settings.max_run_tokens - expected_charge.tokens
    assert Decimal(log_entries[1]["remaining_cost_usd"]) == settings.max_estimated_run_cost - expected_charge.cost
    assert diag.remaining_tokens > log_entries[0]["remaining_tokens"]
    assert diag.remaining_cost_usd > Decimal(log_entries[0]["remaining_cost_usd"])
    log_blob = json.dumps(caplog.messages)
    for canary in (PROMPT_CANARY, SECRET_CANARY, "mock-auth-header-canary", "UkFXX1RIT1VHSFRfU0lHX0JZVEVTX0NBTkFSWV8xMTE=", "lab-demo:request:1"):
        assert canary not in log_blob


def test_reported_usage_exceeded_reservation_records_response_received_and_retains_budget(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="api_debugger.investigation")
    events: list[str] = []
    sdk_calls = 0

    class _OrderHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            msg = record.getMessage()
            if msg.startswith("model_dispatch_diagnostic "):
                events.append(json.loads(msg.removeprefix("model_dispatch_diagnostic "))["phase"])

    class _OverUsageTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal sdk_calls
            sdk_calls += 1
            events.append("sdk_send")
            return httpx.Response(200, json={
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [{"functionCall": {
                            "name": "finish_investigation",
                            "id": "call-over",
                            "args": {
                                "outcome_proposal": "diagnosis",
                                "explanation": "Observed request route mismatch.",
                                "evidence_refs": ["lab-demo:request:1"],
                            },
                        }}],
                    },
                    "finishReason": "STOP",
                }],
                "usageMetadata": {
                    "promptTokenCount": 45001,
                    "candidatesTokenCount": 100,
                    "totalTokenCount": 45101,
                },
            })

    settings = _settings()
    limits = LocalAttemptLimits(settings)
    client = model_client(
        settings,
        credentials=Credentials(token="mock-auth-header-canary"),
        transport=_OverUsageTransport(),
    )
    state = _base_state(
        PROMPT_CANARY, evidence=_sample_evidence(), evidence_received=_sample_receipt(),
    )
    inv_logger = logging.getLogger("api_debugger.investigation")
    order_handler = _OrderHandler()
    inv_logger.addHandler(order_handler)
    graph = investigation_graph(_UnusedSession(), _catalog(), client, settings, limits, state["context"], SECRET_CANARY)  # type: ignore[arg-type]
    try:
        report = build_report(cast(InvestigationState, asyncio.run(graph.ainvoke(state))))
    finally:
        inv_logger.removeHandler(order_handler)
        client.close()

    assert sdk_calls == 1
    assert events == ["pre_dispatch", "sdk_send", "outcome"]
    assert limits.model_requests == 1
    assert limits.tokens_charged == limits.per_request_tokens
    assert limits.cost_charged == limits.per_request_cost
    assert report.terminal_reason == "budget_exhausted"
    assert report.model_error == "reported_usage_exceeded_reservation"
    assert report.model_input_diagnostic is None
    assert report.model_dispatch_diagnostics is not None
    assert len(report.model_dispatch_diagnostics) == 1
    diag = report.model_dispatch_diagnostics[0]
    assert diag.reserved is True
    assert diag.dispatched is True
    assert diag.response_received is True
    assert diag.refusal_code is None
    assert diag.remaining_model_attempts == settings.max_model_turns - 1
    assert diag.remaining_tokens == settings.max_run_tokens - limits.per_request_tokens
    assert diag.remaining_cost_usd == settings.max_estimated_run_cost - limits.per_request_cost
    assert report.evidence_received is not None
    assert report.evidence_received[0].first_model_attempt == 1
    log_entries = _parse_diag_logs(caplog)
    assert log_entries[0]["phase"] == "pre_dispatch"
    assert log_entries[0]["reserved"] is True
    assert log_entries[0]["dispatched"] is True
    assert log_entries[0]["response_received"] is False
    assert log_entries[1]["phase"] == "outcome"
    assert log_entries[1]["reserved"] is True
    assert log_entries[1]["dispatched"] is True
    assert log_entries[1]["response_received"] is True
    assert "refusal_code" not in log_entries[1]
    assert log_entries[1]["remaining_tokens"] == settings.max_run_tokens - limits.per_request_tokens


def test_settle_model_persist_failure_records_response_received_and_live_balances(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="api_debugger.investigation")
    events: list[str] = []
    sdk_calls = 0
    persist_calls = 0
    usage = {"prompt_token_count": 1000, "candidates_token_count": 200, "total_token_count": 1200}

    def persist_fail_on_settle(_lim: LocalAttemptLimits) -> None:
        nonlocal persist_calls
        persist_calls += 1
        if persist_calls == 2:
            raise RuntimeError(f"settlement persist failed {SECRET_CANARY}")

    class _OrderHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            msg = record.getMessage()
            if msg.startswith("model_dispatch_diagnostic "):
                events.append(json.loads(msg.removeprefix("model_dispatch_diagnostic "))["phase"])

    class _ValidUsageTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal sdk_calls
            sdk_calls += 1
            events.append("sdk_send")
            return httpx.Response(200, json={
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [{"functionCall": {
                            "name": "finish_investigation",
                            "id": "call-settle-fail",
                            "args": {
                                "outcome_proposal": "diagnosis",
                                "explanation": "Observed request route mismatch.",
                                "evidence_refs": ["lab-demo:request:1"],
                            },
                        }}],
                    },
                    "finishReason": "STOP",
                }],
                "usageMetadata": {
                    "promptTokenCount": 1000,
                    "candidatesTokenCount": 200,
                    "totalTokenCount": 1200,
                },
            })

    settings = _settings()
    limits = LocalAttemptLimits(settings, persist=persist_fail_on_settle)
    expected_charge = reported_usage_charge(
        usage,
        input_allowance=settings.probe_input_token_allowance,
        reserved_tokens=limits.per_request_tokens,
        reserved_cost=limits.per_request_cost,
        input_rate=settings.probe_input_usd_per_million,
        output_rate=settings.probe_output_usd_per_million,
    )
    assert expected_charge is not None
    client = model_client(
        settings,
        credentials=Credentials(token="mock-auth-header-canary"),
        transport=_ValidUsageTransport(),
    )
    state = _base_state(
        PROMPT_CANARY, evidence=_sample_evidence(), evidence_received=_sample_receipt(),
    )
    inv_logger = logging.getLogger("api_debugger.investigation")
    order_handler = _OrderHandler()
    inv_logger.addHandler(order_handler)
    graph = investigation_graph(_UnusedSession(), _catalog(), client, settings, limits, state["context"], SECRET_CANARY)  # type: ignore[arg-type]
    try:
        report = build_report(cast(InvestigationState, asyncio.run(graph.ainvoke(state))))
    finally:
        inv_logger.removeHandler(order_handler)
        client.close()

    assert sdk_calls == 1
    assert persist_calls == 2
    assert events == ["pre_dispatch", "sdk_send", "outcome"]
    assert limits.model_requests == 1
    assert limits.tokens_charged == expected_charge.tokens
    assert limits.cost_charged == expected_charge.cost
    # Calling settle_model again for the same attempt is a no-op (no duplicate settlement).
    limits.settle_model(1, usage)
    assert persist_calls == 2
    assert limits.tokens_charged == expected_charge.tokens
    assert limits.cost_charged == expected_charge.cost

    assert report.terminal_reason == "model_failed"
    assert report.model_error == "invariant_failed"
    assert report.model_input_diagnostic is None
    assert report.model_dispatch_diagnostics is not None
    assert len(report.model_dispatch_diagnostics) == 1
    diag = report.model_dispatch_diagnostics[0]
    assert diag.reserved is True
    assert diag.dispatched is True
    assert diag.response_received is True
    assert diag.refusal_code is None
    assert diag.remaining_model_attempts == settings.max_model_turns - 1
    assert diag.remaining_tokens == settings.max_run_tokens - expected_charge.tokens
    assert diag.remaining_cost_usd == settings.max_estimated_run_cost - expected_charge.cost
    assert report.evidence_received is not None
    assert report.evidence_received[0].first_model_attempt == 1
    log_entries = _parse_diag_logs(caplog)
    assert log_entries[0]["phase"] == "pre_dispatch"
    assert log_entries[0]["response_received"] is False
    assert log_entries[0]["remaining_tokens"] == settings.max_run_tokens - limits.per_request_tokens
    assert log_entries[1]["phase"] == "outcome"
    assert log_entries[1]["reserved"] is True
    assert log_entries[1]["dispatched"] is True
    assert log_entries[1]["response_received"] is True
    assert "refusal_code" not in log_entries[1]
    assert log_entries[1]["remaining_tokens"] == settings.max_run_tokens - expected_charge.tokens
    assert diag.remaining_tokens > log_entries[0]["remaining_tokens"]
    diag_blob = diag.model_dump_json() + json.dumps(caplog.messages)
    for canary in (PROMPT_CANARY, SECRET_CANARY, "mock-auth-header-canary", "lab-demo:request:1"):
        assert canary not in diag_blob


def test_provider_exception_after_sdk_dispatch_records_dispatched_and_retains_budget(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="api_debugger.investigation")
    events: list[str] = []

    class _OrderHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            msg = record.getMessage()
            if msg.startswith("model_dispatch_diagnostic "):
                events.append(json.loads(msg.removeprefix("model_dispatch_diagnostic "))["phase"])

    inv_logger = logging.getLogger("api_debugger.investigation")
    order_handler = _OrderHandler()
    inv_logger.addHandler(order_handler)

    class _ErrorTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            events.append("sdk_send")
            return httpx.Response(504, json={"error": {"message": f"upstream {SECRET_CANARY}"}})

    settings = _settings()
    limits = LocalAttemptLimits(settings)
    client = model_client(
        settings,
        credentials=Credentials(token="mock-auth-header-canary"),
        transport=_ErrorTransport(),
    )
    state = _base_state(
        PROMPT_CANARY, evidence=_sample_evidence(), evidence_received=_sample_receipt(),
    )
    graph = investigation_graph(_UnusedSession(), _catalog(), client, settings, limits, state["context"], SECRET_CANARY)  # type: ignore[arg-type]
    try:
        report = build_report(cast(InvestigationState, asyncio.run(graph.ainvoke(state))))
    finally:
        inv_logger.removeHandler(order_handler)
        client.close()

    assert events == ["pre_dispatch", "sdk_send", "outcome"]
    assert limits.model_requests == 1
    assert limits.tokens_charged == limits.per_request_tokens
    assert limits.cost_charged == limits.per_request_cost
    assert report.terminal_reason == "model_failed"
    assert report.model_error == "provider_http_504"
    assert report.model_input_diagnostic is None
    assert report.model_dispatch_diagnostics is not None
    assert len(report.model_dispatch_diagnostics) == 1
    diag = report.model_dispatch_diagnostics[0]
    assert diag.reserved is True
    assert diag.dispatched is True
    assert diag.response_received is False
    assert diag.refusal_code is None
    assert diag.remaining_model_attempts == settings.max_model_turns - 1
    assert diag.remaining_tokens == settings.max_run_tokens - limits.per_request_tokens
    assert diag.remaining_cost_usd == settings.max_estimated_run_cost - limits.per_request_cost
    assert report.evidence_received is not None
    assert report.evidence_received[0].first_model_attempt == 1
    blob = report.model_dump_json() + json.dumps(caplog.messages)
    for canary in (PROMPT_CANARY, SECRET_CANARY, "mock-auth-header-canary"):
        assert canary not in blob


def test_timeout_after_sdk_dispatch_records_dispatched_and_retains_budget(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="api_debugger.investigation")
    events: list[str] = []

    class _OrderHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            msg = record.getMessage()
            if msg.startswith("model_dispatch_diagnostic "):
                events.append(json.loads(msg.removeprefix("model_dispatch_diagnostic "))["phase"])

    inv_logger = logging.getLogger("api_debugger.investigation")
    order_handler = _OrderHandler()
    inv_logger.addHandler(order_handler)

    class _TimeoutTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            events.append("sdk_send")
            await asyncio.sleep(5.0)
            return httpx.Response(200, json={})

    settings = _settings(probe_request_timeout_seconds=1, max_active_seconds=1)
    limits = LocalAttemptLimits(settings)
    limits.deadline = time.monotonic() + 0.05
    client = model_client(
        settings,
        credentials=Credentials(token="mock-auth-header-canary"),
        transport=_TimeoutTransport(),
    )
    state = _base_state(
        PROMPT_CANARY, evidence=_sample_evidence(), evidence_received=_sample_receipt(),
    )
    graph = investigation_graph(_UnusedSession(), _catalog(), client, settings, limits, state["context"], SECRET_CANARY)  # type: ignore[arg-type]
    try:
        report = build_report(cast(InvestigationState, asyncio.run(graph.ainvoke(state))))
    finally:
        inv_logger.removeHandler(order_handler)
        client.close()

    assert events == ["pre_dispatch", "sdk_send", "outcome"]
    assert limits.model_requests == 1
    assert limits.tokens_charged == limits.per_request_tokens
    assert report.terminal_reason == "deadline_exhausted"
    assert report.model_error == "timeout"
    assert report.model_input_diagnostic is None
    assert report.model_dispatch_diagnostics is not None
    assert len(report.model_dispatch_diagnostics) == 1
    diag = report.model_dispatch_diagnostics[0]
    assert diag.reserved is True
    assert diag.dispatched is True
    assert diag.response_received is False
    assert diag.refusal_code is None
    assert diag.remaining_model_attempts == settings.max_model_turns - 1
    assert diag.remaining_tokens == settings.max_run_tokens - limits.per_request_tokens
    assert diag.remaining_cost_usd == settings.max_estimated_run_cost - limits.per_request_cost
    assert report.evidence_received is not None
    assert report.evidence_received[0].first_model_attempt == 1


def test_cancellation_while_stalled_logs_pre_dispatch_and_outcome_and_retains_budget(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="api_debugger.investigation")
    events: list[str] = []
    started = asyncio.Event()

    class _OrderHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            msg = record.getMessage()
            if msg.startswith("model_dispatch_diagnostic "):
                events.append(json.loads(msg.removeprefix("model_dispatch_diagnostic "))["phase"])

    class _StallTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            events.append("sdk_send")
            started.set()
            await asyncio.sleep(30.0)
            return httpx.Response(200, json={})

    settings = _settings()
    limits = LocalAttemptLimits(settings)
    client = model_client(
        settings,
        credentials=Credentials(token="mock-auth-header-canary"),
        transport=_StallTransport(),
    )
    state = _base_state(
        PROMPT_CANARY, evidence=_sample_evidence(), evidence_received=_sample_receipt(),
    )
    inv_logger = logging.getLogger("api_debugger.investigation")
    order_handler = _OrderHandler()
    inv_logger.addHandler(order_handler)

    async def _run() -> None:
        graph = investigation_graph(_UnusedSession(), _catalog(), client, settings, limits, state["context"], SECRET_CANARY)  # type: ignore[arg-type]
        task = asyncio.create_task(graph.ainvoke(state))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    try:
        asyncio.run(_run())
    finally:
        inv_logger.removeHandler(order_handler)
        client.close()

    assert events == ["pre_dispatch", "sdk_send", "outcome"]
    assert limits.model_requests == 1
    assert limits.tokens_charged == limits.per_request_tokens
    log_entries = _parse_diag_logs(caplog)
    assert log_entries[0]["phase"] == "pre_dispatch"
    assert log_entries[0]["dispatched"] is True
    assert log_entries[0]["response_received"] is False
    assert log_entries[1]["phase"] == "outcome"
    assert log_entries[1]["reserved"] is True
    assert log_entries[1]["dispatched"] is True
    assert log_entries[1]["response_received"] is False
    assert "refusal_code" not in log_entries[1]
    log_blob = json.dumps(caplog.messages)
    for canary in (PROMPT_CANARY, SECRET_CANARY, "mock-auth-header-canary"):
        assert canary not in log_blob


def _strip_dispatch_diagnostics(bundle: dict[str, dict[str, Any]], *, legacy_baseline: bool = False) -> dict[str, dict[str, Any]]:
    mutated = deepcopy(bundle)
    for split in ("development", "validation", "held-out"):
        for kind in ("checkpoint", "scored"):
            for att in mutated[f"{split}.{kind}.json"]["attempts"]:
                inv = att["investigation"]
                inv.pop("model_dispatch_diagnostics", None)
                if legacy_baseline and att["workflow"] in ("deterministic", "blind"):
                    inv["context"]["agent_backend"] = "stub"
    return mutated


def test_check_eval_legacy_diagnostics_compatibility_and_strict_rejections(tmp_path: Path) -> None:
    tce = _load_test_module("test_check_eval_stage3a2", REPO_ROOT / "tests" / "test_check_eval.py")
    checker = tce.checker
    base_bundle, _suite = tce._build_synthetic_bundle()

    # 1. Current checkpoint with explicit model_dispatch_diagnostics passes strictly.
    current_bundle = deepcopy(base_bundle)
    for split in ("development", "validation", "held-out"):
        for kind in ("checkpoint", "scored"):
            for att in current_bundle[f"{split}.{kind}.json"]["attempts"]:
                if att["workflow"] in ("adaptive", "fixed"):
                    att["investigation"]["model_dispatch_diagnostics"] = [
                        ModelInputDiagnostic(
                            estimate=128, limit=45000,
                            remaining_model_attempts=3, remaining_tokens=150000,
                            remaining_cost_usd=Decimal("0.30"), remaining_active_seconds=30.0,
                            model_attempt=1, reserved=True, dispatched=True, response_received=True,
                        ).model_dump(mode="json"),
                    ]
    current_dir = tmp_path / "current"
    tce._write_bundle(current_dir, current_bundle)
    current_res = checker.check_artifacts(current_dir, mode="semantic")
    assert current_res["status"] == "passed"
    assert current_res["provenance"]["allow_legacy_diagnostics"] is False
    assert current_res["provenance"]["legacy_missing_diagnostic_fields_attempts"] == 0

    # 2. Pre-Stage-3A.2 checkpoint missing model_dispatch_diagnostics fails strictly, passes opt-in.
    legacy_dir = tmp_path / "legacy-diag"
    tce._write_bundle(legacy_dir, _strip_dispatch_diagnostics(base_bundle))
    strict_res = checker.check_artifacts(legacy_dir, mode="semantic")
    assert strict_res["status"] == "failed"
    assert any(f["criterion"] == "invalid_schema" for f in strict_res["failures"])

    sum_json = tmp_path / "legacy-summary.json"
    sum_md = tmp_path / "legacy-summary.md"
    compat_res = checker.check_and_write_reports(
        legacy_dir, mode="semantic", allow_legacy_diagnostics=True,
        summary_json=sum_json, summary_md=sum_md,
    )
    assert compat_res["status"] == "passed"
    assert compat_res["provenance"]["allow_legacy_diagnostics"] is True
    assert compat_res["provenance"]["legacy_missing_diagnostic_fields_attempts"] == 144
    summary_payload = json.loads(sum_json.read_text(encoding="utf-8"))
    assert summary_payload["provenance"]["allow_legacy_diagnostics"] is True
    assert summary_payload["provenance"]["legacy_missing_diagnostic_fields_attempts"] == 144
    assert any("Pre-Stage-3A.2 compatibility" in item for item in summary_payload["evidence_limitations"])
    assert "Pre-Stage-3A.2 compatibility" in sum_md.read_text(encoding="utf-8")

    # 3. Combined legacy baseline + legacy diagnostics requires both flags.
    both_dir = tmp_path / "legacy-both"
    tce._write_bundle(both_dir, _strip_dispatch_diagnostics(base_bundle, legacy_baseline=True))
    assert checker.check_artifacts(both_dir, mode="semantic")["status"] == "failed"
    assert checker.check_artifacts(both_dir, mode="semantic", allow_legacy_baseline_backend=True)["status"] == "failed"
    assert checker.check_artifacts(both_dir, mode="semantic", allow_legacy_diagnostics=True)["status"] == "failed"
    both_json = tmp_path / "both-summary.json"
    both_res = checker.check_and_write_reports(
        both_dir, mode="semantic",
        allow_legacy_baseline_backend=True, allow_legacy_diagnostics=True,
        summary_json=both_json,
    )
    assert both_res["status"] == "passed"
    assert both_res["provenance"]["legacy_baseline_agent_backend_stub_attempts"] == 72
    assert both_res["provenance"]["legacy_missing_diagnostic_fields_attempts"] == 144
    both_lims = json.loads(both_json.read_text(encoding="utf-8"))["evidence_limitations"]
    assert any("Pre-Stage-3A.1 compatibility" in item for item in both_lims)
    assert any("Pre-Stage-3A.2 compatibility" in item for item in both_lims)

    # 4. Malformed diagnostic values still fail even with allow_legacy_diagnostics=True.
    bad_val_bundle = _strip_dispatch_diagnostics(base_bundle)
    for kind in ("checkpoint", "scored"):
        bad_val_bundle[f"development.{kind}.json"]["attempts"][0]["investigation"]["model_dispatch_diagnostics"] = "bad"
    bad_val_dir = tmp_path / "bad-val"
    tce._write_bundle(bad_val_dir, bad_val_bundle)
    bad_val_res = checker.check_artifacts(bad_val_dir, mode="semantic", allow_legacy_diagnostics=True)
    assert bad_val_res["status"] == "failed"
    assert any(f["criterion"] == "invalid_schema" for f in bad_val_res["failures"])

    bad_bool_bundle = deepcopy(current_bundle)
    for kind in ("checkpoint", "scored"):
        bad_bool_bundle[f"development.{kind}.json"]["attempts"][0]["investigation"]["model_dispatch_diagnostics"][0]["dispatched"] = "yes"
    bad_bool_dir = tmp_path / "bad-bool"
    tce._write_bundle(bad_bool_dir, bad_bool_bundle)
    bad_bool_res = checker.check_artifacts(bad_bool_dir, mode="semantic", allow_legacy_diagnostics=True)
    assert bad_bool_res["status"] == "failed"
    assert any(f["criterion"] == "invalid_schema" for f in bad_bool_res["failures"])

    # 5. Unrelated missing or modified fields still fail even with allow_legacy_diagnostics=True.
    missing_summary_bundle = _strip_dispatch_diagnostics(base_bundle)
    for kind in ("checkpoint", "scored"):
        missing_summary_bundle[f"development.{kind}.json"]["attempts"][0]["investigation"].pop("summary")
    missing_summary_dir = tmp_path / "missing-summary"
    tce._write_bundle(missing_summary_dir, missing_summary_bundle)
    missing_summary_res = checker.check_artifacts(missing_summary_dir, mode="semantic", allow_legacy_diagnostics=True)
    assert missing_summary_res["status"] == "failed"
    assert any(f["criterion"] == "invalid_schema" for f in missing_summary_res["failures"])

    modified_error_bundle = _strip_dispatch_diagnostics(base_bundle)
    for kind in ("checkpoint", "scored"):
        modified_error_bundle[f"development.{kind}.json"]["attempts"][0]["investigation"]["model_error"] = "timeout"
    modified_error_dir = tmp_path / "modified-error"
    tce._write_bundle(modified_error_dir, modified_error_bundle)
    modified_error_res = checker.check_artifacts(modified_error_dir, mode="semantic", allow_legacy_diagnostics=True)
    assert modified_error_res["status"] == "failed"
    assert any(f["criterion"] == "technical_failure" for f in modified_error_res["failures"])

    extra_field_bundle = _strip_dispatch_diagnostics(base_bundle)
    for kind in ("checkpoint", "scored"):
        extra_field_bundle[f"development.{kind}.json"]["attempts"][0]["investigation"]["unexpected_field"] = 1
    extra_field_dir = tmp_path / "extra-field"
    tce._write_bundle(extra_field_dir, extra_field_bundle)
    extra_field_res = checker.check_artifacts(extra_field_dir, mode="semantic", allow_legacy_diagnostics=True)
    assert extra_field_res["status"] == "failed"
    assert any(f["criterion"] == "invalid_schema" for f in extra_field_res["failures"])

    # 6. Inconsistent raw checkpoint vs scored evidence still fails even with allow_legacy_diagnostics=True.
    mismatch_bundle = _strip_dispatch_diagnostics(base_bundle)
    mismatch_bundle["development.scored.json"]["attempts"][0]["investigation"]["model_dispatch_diagnostics"] = []
    mismatch_dir = tmp_path / "mismatch"
    tce._write_bundle(mismatch_dir, mismatch_bundle)
    mismatch_res = checker.check_artifacts(mismatch_dir, mode="semantic", allow_legacy_diagnostics=True)
    assert mismatch_res["status"] == "failed"
    assert any(f["criterion"] == "scored_raw_evidence_mismatch" for f in mismatch_res["failures"])

    # 7. Legacy 7-key model_input_diagnostic & initial-3A.2 model_dispatch_diagnostics normalize narrowly;
    #    missing non-legacy key ("estimate") is NOT stripped.
    full_diag = ModelInputDiagnostic(
        estimate=42, limit=45000, remaining_model_attempts=2, remaining_tokens=100000,
        remaining_cost_usd=Decimal("0.20"), remaining_active_seconds=12.0,
    ).model_dump(mode="json")
    legacy_7key_diag = {
        k: v for k, v in full_diag.items()
        if k not in checker.LEGACY_OPTIONAL_DIAGNOSTIC_KEYS
    }
    initial_3a2_entry = {
        k: v for k, v in full_diag.items()
        if k not in ("reserved", "response_received")
    }
    raw_ckpt = {"attempts": [{"investigation": {
        "model_input_diagnostic": legacy_7key_diag,
        "model_dispatch_diagnostics": [initial_3a2_entry],
    }}]}
    exp_dump = {"attempts": [{"investigation": {
        "model_input_diagnostic": deepcopy(full_diag),
        "model_dispatch_diagnostics": [deepcopy(full_diag)],
    }}]}
    normalized, compat_count = checker._normalize_legacy_diagnostics_dump(raw_ckpt, exp_dump)
    assert compat_count == 1
    assert checker.strict_json_equal(raw_ckpt, normalized)

    missing_estimate_raw = {"attempts": [{"investigation": {
        "model_input_diagnostic": {k: v for k, v in legacy_7key_diag.items() if k != "estimate"},
        "model_dispatch_diagnostics": [initial_3a2_entry],
    }}]}
    norm_bad, _ = checker._normalize_legacy_diagnostics_dump(missing_estimate_raw, exp_dump)
    assert not checker.strict_json_equal(missing_estimate_raw, norm_bad)
