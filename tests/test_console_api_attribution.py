"""Offline tests for console API backend attribution and operation sequences."""

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from api_debugger import console_api
from api_debugger.config import InvestigationConnectionSettings, OperatorAuthSettings
from api_debugger.console_api import create_app
from api_debugger.console_views import decision_model_id, operation_sequences
from api_debugger.durable_execution import OperationSummary, ReviewProposalView
from api_debugger.investigation_trial import AppliedChange
from api_debugger.lab.cases import compute_revision, config_fingerprint, load_saved_integration

pytestmark = pytest.mark.offline

PRIMARY_OP_TOKEN = "primary-operator-token-24chars"
SECONDARY_OP_TOKEN = "secondary-operator-token-24ch"
MCP_TOKEN = "local-mcp-service-token-24chars"
DB_URL = "postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe"
SNAPSHOT = "a" * 64


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self._rows = rows or []

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _FakeConn:
    def __init__(self, run_row: dict[str, Any]) -> None:
        self._run_row = run_row

    @contextmanager
    def transaction(self):
        yield

    def execute(self, sql_text: str, _params: Any = ()) -> _FakeResult:
        q = " ".join(sql_text.split())
        if q.startswith("SET TRANSACTION"):
            return _FakeResult()
        if "FROM app.runs r JOIN app.investigation_threads t USING (run_ref)" in q:
            return _FakeResult([self._run_row])
        if q.startswith("SELECT 1 FROM app.jobs WHERE run_ref"):
            return _FakeResult([])
        if "FROM app.run_exports" in q:
            return _FakeResult([])
        raise AssertionError(f"Unexpected SQL in offline attribution test: {q}")


def _build_app(run_row: dict[str, Any], monkeypatch) -> httpx.ASGITransport:
    settings = OperatorAuthSettings(
        database_url=SecretStr(DB_URL),
        app_operator_credential=SecretStr(PRIMARY_OP_TOKEN),
        app_operator_id="op-primary",
        app_operator_scopes=("primary",),
        app_secondary_operator_credential=SecretStr(SECONDARY_OP_TOKEN),
        app_secondary_operator_id="op-secondary",
        app_secondary_operator_scopes=("secondary",),
        mcp_service_credential=SecretStr(MCP_TOKEN),
    )
    connection = InvestigationConnectionSettings(
        mcp_server_url="http://127.0.0.1:8765/mcp",
        mcp_service_credential=SecretStr(MCP_TOKEN),
        investigation_integration_ref="lab-demo",
        corpus_snapshot_id=SNAPSHOT,
    )

    @contextmanager
    def fake_conn(*_args, **_kwargs):
        yield _FakeConn(run_row)

    monkeypatch.setattr(console_api, "execution_connection", fake_conn)
    monkeypatch.setattr("api_debugger.investigation_worker.execution_connection", fake_conn)
    app = create_app(settings, connection)
    return httpx.ASGITransport(app=app)


def _base_run_row(
    *,
    status: str = "queued",
    agent_backend: str | None = None,
    model_id: str = "scripted-gemini",
    report: dict[str, Any] | None = None,
    scope: str = "primary",
) -> dict[str, Any]:
    saved = load_saved_integration("lab-demo", "events")
    return {
        "run_ref": "run-attr-1",
        "integration_ref": "lab-demo",
        "authorized_scope": scope,
        "corpus_snapshot_id": SNAPSHOT,
        "model_id": model_id,
        "agent_backend": agent_backend,
        "fixture": "events",
        "baseline_revision": saved.revision,
        "required_api_version": "v1",
        "expected_event": "customer.updated",
        "status": status,
        "terminal_reason": "" if status == "queued" else "diagnosis_accepted",
        "summary": "" if status == "queued" else "Summary text",
        "diagnosis_explanation": "",
        "report": report if report is not None else {},
        "resolved_revision": None,
        "report_version": 1,
        "goal": "A customer event is missing from the sync.",
        "budget": {
            "max_model_turns": 4,
            "max_tool_calls": 8,
            "max_trials": 2,
            "max_lab_http_requests": 40,
            "max_run_tokens": 50000,
            "max_estimated_run_cost": "0.10",
            "max_active_seconds": 120.0,
        },
        "remaining_active_seconds": 120.0,
        "question_id": None,
        "reservations": None,
    }


def _legacy_report_without_agent_backend(model_id: str = "gemini-3.8-flash") -> dict[str, Any]:
    saved = load_saved_integration("lab-demo", "events")
    return {
        "status": "diagnosed",
        "terminal_reason": "diagnosis_accepted",
        "context": {
            "integration_ref": "lab-demo",
            "corpus_snapshot_id": SNAPSHOT,
            "model_id": model_id,
            "run_ref": "run-attr-1",
            "fixture": "events",
            "baseline_revision": saved.revision,
            "required_api_version": "v1",
            "expected_event": "customer.updated",
        },
        "counters": {},
        "action_trace": [],
        "citations": [],
        "summary": "Legacy report without explicit context.agent_backend",
    }


@pytest.mark.parametrize(
    "status,backend,model_id,expected_backend,expected_model,legacy_report",
    [
        ("queued", None, "scripted-gemini", None, None, False),
        ("running", "stub", "scripted-gemini", "stub", "scripted-gemini", False),
        ("diagnosed", "live", "gemini-3.8-flash", "live", "gemini-3.8-flash", True),
        ("diagnosed", None, "scripted-gemini", None, None, True),
        ("diagnosed", "custom-future", "custom-model", "custom-future", "custom-model", False),
        ("diagnosed", "live", "   ", "live", None, True),
    ],
)
def test_console_status_exposes_persisted_backend_truthfully(
    monkeypatch,
    status,
    backend,
    model_id,
    expected_backend,
    expected_model,
    legacy_report,
):
    report = _legacy_report_without_agent_backend(model_id=model_id.strip() or "gemini-3.8-flash") if legacy_report else {}
    row = _base_run_row(status=status, agent_backend=backend, model_id=model_id, report=report)
    transport = _build_app(row, monkeypatch)

    async def exercise():
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.get(
                "/api/runs/run-attr-1",
                headers={"Authorization": f"Bearer {PRIMARY_OP_TOKEN}"},
            )
            assert resp.status_code == 200, resp.text
            payload = resp.json()
            assert payload["agent_backend"] == expected_backend
            assert payload["model_id"] == expected_model
            assert payload["symptom"] == "A customer event is missing from the sync."
            assert payload["operation_sequences"] is None
            for required_key in (
                "run_ref", "status", "integration_ref", "terminal_reason", "summary",
                "budget", "usage", "remaining_active_seconds", "clarification",
                "proposal", "artifacts", "export",
            ):
                assert required_key in payload

            # Secondary scope must remain denied.
            denied = await client.get(
                "/api/runs/run-attr-1",
                headers={"Authorization": f"Bearer {SECONDARY_OP_TOKEN}"},
            )
            assert denied.status_code == 403
            assert denied.json()["detail"] == "NOT_AUTHORIZED"

            # Canonical /report stays unmodified (no operation_sequences injected, evidence_received excluded).
            if legacy_report:
                rep_resp = await client.get(
                    "/api/runs/run-attr-1/report",
                    headers={"Authorization": f"Bearer {PRIMARY_OP_TOKEN}"},
                )
                assert rep_resp.status_code == 200
                rep_body = rep_resp.json()
                assert "operation_sequences" not in rep_body
                assert "evidence_received" not in rep_body["investigation"]

    asyncio.run(exercise())


def test_decision_model_id_and_operation_sequences_validation():
    assert decision_model_id({"agent_backend": None, "model_id": "scripted-gemini"}) is None
    assert decision_model_id({"agent_backend": "stub", "model_id": "scripted-gemini"}) == "scripted-gemini"
    assert decision_model_id({"agent_backend": "live", "model_id": "  "}) is None
    assert decision_model_id({"agent_backend": "live", "model_id": "gemini-3.8-flash"}) == "gemini-3.8-flash"

    saved = load_saved_integration("lab-demo", "events")
    candidate = saved.config.model_copy(update={"event_type": "customer.updated"})
    applied_rev = compute_revision("lab-demo", saved.fixture_version, saved.seed, candidate, seq=2)
    fp = config_fingerprint(candidate.model_dump(mode="json"))
    now = datetime.now(UTC)
    review = ReviewProposalView(
        proposal_ref="prop-1",
        proposal_revision=1,
        proposal_fingerprint="f" * 64,
        run_ref="run-seq-1",
        integration_ref="lab-demo",
        authorized_scope="primary",
        status="verified",
        run_status="resolved_verified",
        terminal_reason="resolved_verified",
        fixture="events",
        fixture_version=saved.fixture_version,
        required_api_version="v1",
        expected_event="customer.updated",
        baseline_revision=saved.revision,
        current_config_revision=applied_rev,
        baseline_matches_current=False,
        candidate_fingerprint=fp,
        diff=(AppliedChange(path="/event_type", before="customer.created", after="customer.updated"),),
        explanation="Update event topic.",
        expected_effect="Receive customer.updated.",
        evidence_refs=("lab-demo:delivery:1",),
        citations=[],
        trial_ref="trial-1",
        trial_summary={"outcome": "passed"},
        latest_operation=OperationSummary(
            operation_id="op-1",
            status="verified_resolved",
            applied_at=now,
            completed_at=now,
        ),
    )
    run = {"run_ref": "run-seq-1"}

    assert operation_sequences(
        {"operation_id": "op-1", "run_ref": "run-seq-1", "previous_seq": 1, "applied_seq": 2, "restored_seq": None},
        run,
        review,
    ) == {"operation_id": "op-1", "previous_seq": 1, "applied_seq": 2, "restored_seq": None}

    # Mismatched operation_id or run_ref yields None.
    assert operation_sequences(
        {"operation_id": "op-other", "run_ref": "run-seq-1", "previous_seq": 1, "applied_seq": 2},
        run,
        review,
    ) is None
    assert operation_sequences(
        {"operation_id": "op-1", "run_ref": "run-other", "previous_seq": 1, "applied_seq": 2},
        run,
        review,
    ) is None

    # Rejects booleans and non-positive integers; returns None when all sequences are absent/invalid.
    assert operation_sequences(
        {"operation_id": "op-1", "run_ref": "run-seq-1", "previous_seq": True, "applied_seq": 0, "restored_seq": -1},
        run,
        review,
    ) is None
    assert operation_sequences(
        {"operation_id": "op-1", "run_ref": "run-seq-1", "previous_seq": 1, "applied_seq": 2, "restored_seq": 3},
        run,
        review,
    ) == {"operation_id": "op-1", "previous_seq": 1, "applied_seq": 2, "restored_seq": 3}
