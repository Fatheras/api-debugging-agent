"""Integration tests for Phase 5 durable review, guarded apply, verification, and restore."""

import asyncio
import json
from pathlib import Path

import httpx
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import SecretStr
import pytest

from api_debugger.cli import main
from api_debugger.config import (
    CorpusIndexSettings, CorpusReadSettings, InvestigationConnectionSettings, OperatorAuthSettings,
)
from api_debugger.corpus_index import index_corpus
from api_debugger.corpus_retrieval import CorpusRetriever
from api_debugger.durable_execution import (
    VerificationOutcome, apply_approved_proposal, get_proposal_for_review, record_proposal_decision,
    submit_candidate_for_review,
)
from api_debugger.execution_database import (
    ExecutionError, apply_durable_execution_migrations, load_runtime_integration, seed_integration,
)
from api_debugger.investigation import investigate
from api_debugger.investigation_cli import DEMO_SYMPTOM, demo_settings
from api_debugger.lab.cases import compute_revision, load_saved_integration
from api_debugger.live_probe import model_client
from api_debugger.mcp_server import IntegrationScope, observation_app
from api_debugger.mcp_transport import serve_loopback_mcp
from api_debugger.phase4_smoke import CASES, SmokeTransport
from test_observation_mcp import PRIMARY, observation_server

pytestmark = pytest.mark.integration

PRIMARY_OP_TOKEN = "primary-operator-token-24chars"
SECONDARY_OP_TOKEN = "secondary-operator-token-24ch"


def _operator_settings(database_url: str, **overrides) -> OperatorAuthSettings:
    params = {
        "database_url": SecretStr(database_url),
        "app_operator_credential": SecretStr(PRIMARY_OP_TOKEN),
        "app_operator_id": "op-alice",
        "app_operator_scopes": ("primary",),
        "app_secondary_operator_credential": SecretStr(SECONDARY_OP_TOKEN),
        "app_secondary_operator_id": "op-bob",
        "app_secondary_operator_scopes": ("secondary",),
        "mcp_local_token": SecretStr(PRIMARY),
    } | overrides
    return OperatorAuthSettings(**params)


def _setup_execution_db(checkpoint_database: str, *, with_corpus: bool = False) -> str | None:
    if with_corpus:
        with psycopg.connect(checkpoint_database, autocommit=True) as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA app")
    apply_durable_execution_migrations(SecretStr(checkpoint_database), include_corpus=with_corpus)
    if with_corpus:
        res = index_corpus(Path("knowledge/manifest.yaml"), CorpusIndexSettings(
            corpus_database_url=SecretStr(checkpoint_database),
        ))
        return str(res["snapshot_id"])
    return None


def _run_demo_webhook_investigation(
    checkpoint_database: str, snapshot_id: str, monkeypatch, capsys, *, save_review: bool = False,
) -> dict:
    with observation_server(settings={
        "CORPUS_READ_DATABASE_URL": checkpoint_database,
        "CORPUS_SNAPSHOT_ID": snapshot_id,
        "DATABASE_URL": checkpoint_database,
    }) as url:
        monkeypatch.setenv("MCP_SERVER_URL", url)
        monkeypatch.setenv("MCP_SERVICE_CREDENTIAL", PRIMARY)
        monkeypatch.setenv("INVESTIGATION_INTEGRATION_REF", "lab-demo")
        monkeypatch.setenv("INVESTIGATION_EXPECTED_EVENT", "customer.updated")
        monkeypatch.setenv("CORPUS_SNAPSHOT_ID", snapshot_id)
        monkeypatch.setenv("DATABASE_URL", checkpoint_database)
        args = ["investigate", "--demo"]
        if save_review:
            args.append("--save-review")
        args.append(DEMO_SYMPTOM)
        assert main(args) == 0
        return json.loads(capsys.readouterr().out)


def test_webhook_cli_happy_path_replay_and_conflict(checkpoint_database, tmp_path, monkeypatch, capsys):
    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    assert snapshot is not None

    monkeypatch.setenv("OPERATOR_DATABASE_URL", checkpoint_database)
    monkeypatch.setenv("DATABASE_URL", checkpoint_database)
    monkeypatch.setenv("APP_OPERATOR_CREDENTIAL", PRIMARY_OP_TOKEN)
    monkeypatch.setenv("APP_OPERATOR_ID", "stas")
    monkeypatch.setenv("APP_SECONDARY_OPERATOR_CREDENTIAL", SECONDARY_OP_TOKEN)

    assert main(["db-migrate"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "passed"

    assert main([
        "seed-integration", "--integration", "lab-demo", "--fixture", "events",
        "--expected-event", "customer.updated", "--required-version", "v1",
    ]) == 0
    seed_out = json.loads(capsys.readouterr().out)
    assert seed_out["status"] == "passed" and seed_out["config_seq"] == 1
    initial_revision = seed_out["config_revision"]

    # Phase 4 investigation stays read-only with respect to saved configuration.
    report = _run_demo_webhook_investigation(checkpoint_database, snapshot, monkeypatch, capsys, save_review=False)
    assert report["status"] == "candidate_ready_for_review"
    proposal = report["proposals"][0]
    assert proposal["diff"] == [{"path": "/event_type", "before": "customer.created", "after": "customer.updated"}]

    with psycopg.connect(checkpoint_database, row_factory=dict_row) as conn:
        int_row = conn.execute("SELECT * FROM app.integrations WHERE integration_ref = 'lab-demo'").fetchone()
        assert int_row["config_revision"] == initial_revision and int_row["config_seq"] == 1
        assert conn.execute("SELECT count(*) AS cnt FROM app.proposals").fetchone()["cnt"] == 0

    report_file = tmp_path / "phase4-report.json"
    report_file.write_text(json.dumps(report), encoding="utf-8")

    # Persist tested proposal for review (and verify idempotent resubmit).
    assert main(["review", "submit", "--report", str(report_file)]) == 0
    submitted = json.loads(capsys.readouterr().out)
    assert not submitted["reused"]
    assert submitted["proposal_ref"] == proposal["proposal_ref"]
    assert submitted["proposal_revision"] == 1
    assert submitted["baseline_revision"] == initial_revision

    assert main(["review", "submit", "--report", str(report_file)]) == 0
    resubmitted = json.loads(capsys.readouterr().out)
    assert resubmitted["reused"] and resubmitted["proposal_fingerprint"] == submitted["proposal_fingerprint"]

    # Secondary operator cannot view, approve, reject, or apply primary proposal.
    with monkeypatch.context() as ctx:
        ctx.setenv("APP_OPERATOR_BEARER_TOKEN", SECONDARY_OP_TOKEN)
        for cmd in (
            ["review", "show", "--proposal-ref", proposal["proposal_ref"]],
            ["review", "approve", "--proposal-ref", proposal["proposal_ref"]],
            ["review", "reject", "--proposal-ref", proposal["proposal_ref"]],
            ["review", "apply", "--proposal-ref", proposal["proposal_ref"], "--operation-id", "op-unauth"],
        ):
            assert main(cmd) == 1
            assert json.loads(capsys.readouterr().out)["error"] == "NOT_AUTHORIZED"

    # Primary operator inspects diff and evidence via CLI.
    assert main(["review", "list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed["proposals"]) == 1 and listed["proposals"][0]["proposal_ref"] == proposal["proposal_ref"]

    assert main(["review", "show", "--proposal-ref", proposal["proposal_ref"]]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["diff"] == [{"path": "/event_type", "before": "customer.created", "after": "customer.updated"}]
    assert shown["baseline_revision"] == initial_revision
    assert shown["candidate_fingerprint"] == proposal["candidate_fingerprint"]
    assert shown["trial_summary"]["outcome"] == "passed"
    assert shown["baseline_matches_current"] is True

    # Apply before approval fails cleanly without mutating saved configuration.
    assert main([
        "review", "apply", "--proposal-ref", proposal["proposal_ref"], "--operation-id", "op-before-approval",
    ]) == 1
    before_app = json.loads(capsys.readouterr().out)
    assert before_app["status"] == "apply_rejected" and before_app["error_code"] == "APPROVAL_REQUIRED"

    # Approve exact proposal revision, plus duplicate approval idempotency.
    assert main([
        "review", "approve", "--proposal-ref", proposal["proposal_ref"],
        "--proposal-revision", "1", "--reason", "Matches v1 delivery contract",
    ]) == 0
    approved = json.loads(capsys.readouterr().out)
    assert approved["decision"] == "approved" and approved["operator_id"] == "stas" and not approved["reused"]

    assert main(["review", "approve", "--proposal-ref", proposal["proposal_ref"], "--proposal-revision", "1"]) == 0
    dup_approved = json.loads(capsys.readouterr().out)
    assert dup_approved["reused"] and dup_approved["approval_ref"] == approved["approval_ref"]

    # Apply and verify via loopback lab + independent invariants.
    assert main([
        "review", "apply", "--proposal-ref", proposal["proposal_ref"],
        "--proposal-revision", "1", "--operation-id", "op-webhook-happy",
    ]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["status"] == "resolved_verified"
    assert applied["operation_status"] == "verified_resolved"
    assert applied["applied_now"] is True and applied["verified_now"] is True and applied["replayed"] is False
    assert applied["previous_revision"] == initial_revision
    assert applied["applied_revision"] == applied["verified_revision"] != initial_revision
    assert applied["restore_outcome"] == "not_needed"
    assert applied["http_attempts"] == 8
    assert applied["checks"]["saved"]["event_delivered"] is True
    assert applied["checks"]["saved"]["event_consumed"] is True
    assert applied["checks"]["saved"]["received_topics"] == ["customer.updated"]
    assert applied["checks"]["healthy_regression"]["passed"] is True

    # Replay same operation ID -> returns stored result without re-applying or re-verifying.
    assert main([
        "review", "apply", "--proposal-ref", proposal["proposal_ref"],
        "--proposal-revision", "1", "--operation-id", "op-webhook-happy",
    ]) == 0
    replayed = json.loads(capsys.readouterr().out)
    assert replayed["replayed"] is True
    assert replayed["applied_now"] is False and replayed["verified_now"] is False
    assert replayed["applied_revision"] == applied["applied_revision"]
    assert replayed["verification_ref"] == applied["verification_ref"]

    # Reusing the same operation ID with different inputs returns a conflict.
    assert main([
        "review", "apply", "--proposal-ref", proposal["proposal_ref"],
        "--proposal-revision", "2", "--operation-id", "op-webhook-happy",
    ]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "OPERATION_CONFLICT"

    with psycopg.connect(checkpoint_database, row_factory=dict_row) as conn:
        int_row = conn.execute("SELECT * FROM app.integrations WHERE integration_ref = 'lab-demo'").fetchone()
        assert int_row["config_seq"] == 2
        assert int_row["config_revision"] == applied["applied_revision"]
        assert int_row["config"]["event_type"] == "customer.updated"
        run_row = conn.execute("SELECT * FROM app.runs WHERE run_ref = %s", (report["context"]["run_ref"],)).fetchone()
        assert run_row["status"] == "resolved_verified" and run_row["resolved_revision"] == applied["applied_revision"]
        verif_rows = conn.execute("SELECT * FROM app.verification_results").fetchall()
        assert len(verif_rows) == 1 and verif_rows[0]["passed"] is True
        assert verif_rows[0]["verified_revision"] == applied["applied_revision"]

    # Read-only runtime loader sees the applied config and new revision.
    reloaded = load_runtime_integration("lab-demo", "events", SecretStr(checkpoint_database))
    assert reloaded.config.event_type == "customer.updated"
    assert reloaded.revision == applied["applied_revision"]


@pytest.mark.parametrize("case_index", [0, 1])
def test_supported_pagination_and_version_proposals_apply_and_verify(checkpoint_database, case_index):
    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    assert snapshot is not None
    case = CASES[case_index]
    seed_integration(
        SecretStr(checkpoint_database), "lab-demo", case.fixture,
        required_api_version=case.public.api_version,
    )
    from google.oauth2.credentials import Credentials
    saved = load_saved_integration("lab-demo", case.fixture)

    async def run_case():
        obs = await asyncio.to_thread(saved.observe)
        scope = IntegrationScope(obs, saved.seed, fixture=saved.fixture)
        corpus = CorpusRetriever(CorpusReadSettings(
            corpus_read_database_url=SecretStr(checkpoint_database), corpus_snapshot_id=snapshot,
        ))
        app = observation_app({PRIMARY: scope}, corpus)
        async with serve_loopback_mcp(app) as url:
            conn_settings = InvestigationConnectionSettings(
                mcp_server_url=url, mcp_service_credential=SecretStr(PRIMARY),
                investigation_integration_ref="lab-demo", corpus_snapshot_id=snapshot,
                investigation_required_api_version=case.public.api_version,
            )
            settings = demo_settings().model_copy(update={"max_model_turns": 5, "max_run_tokens": 250_000})
            client = model_client(
                settings, credentials=Credentials(token="nonbillable-smoke"),
                transport=httpx.MockTransport(SmokeTransport(case.public)),
            )
            try:
                return await investigate(
                    case.public.symptom, conn_settings, settings, client, agent_backend="stub",
                )
            finally:
                await client.aio.aclose()
                client.close()

    report = asyncio.run(run_case())
    assert report.status == "candidate_ready_for_review"
    op_settings = _operator_settings(checkpoint_database)
    sub = submit_candidate_for_review(report, op_settings)
    record_proposal_decision(
        sub.proposal_ref, "approved", proposal_revision=sub.proposal_revision,
        credential=op_settings.app_operator_credential, settings=op_settings,
    )
    outcome = apply_approved_proposal(
        sub.proposal_ref, proposal_revision=sub.proposal_revision,
        operation_id=f"op-{case.fixture}",
        credential=op_settings.app_operator_credential, settings=op_settings,
    )
    assert outcome.status == "resolved_verified"
    assert outcome.checks["saved"]["passed"] is True
    assert outcome.checks["healthy_regression"]["passed"] is True


def test_rejected_proposal_preserves_diagnosis_and_blocks_apply(checkpoint_database, monkeypatch, capsys):
    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    assert snapshot is not None
    seed_integration(
        SecretStr(checkpoint_database), "lab-demo", "events",
        expected_event="customer.updated", required_api_version="v1",
    )
    report = _run_demo_webhook_investigation(checkpoint_database, snapshot, monkeypatch, capsys, save_review=True)
    proposal_ref = report["proposals"][0]["proposal_ref"]
    op_settings = _operator_settings(checkpoint_database)

    rejected = record_proposal_decision(
        proposal_ref, "rejected", proposal_revision=1,
        credential=op_settings.app_operator_credential, settings=op_settings,
        reason="Need window signoff",
    )
    assert rejected.decision == "rejected"
    assert rejected.proposal_status == "rejected"
    assert rejected.run_status == "diagnosed"

    # Duplicate rejection is idempotent; subsequent approval conflicts.
    dup = record_proposal_decision(
        proposal_ref, "rejected", proposal_revision=1,
        credential=op_settings.app_operator_credential, settings=op_settings,
    )
    assert dup.reused and dup.approval_ref == rejected.approval_ref
    with pytest.raises(ExecutionError) as err:
        record_proposal_decision(
            proposal_ref, "approved", proposal_revision=1,
            credential=op_settings.app_operator_credential, settings=op_settings,
        )
    assert err.value.code == "PROPOSAL_ALREADY_DECIDED"

    apply_outcome = apply_approved_proposal(
        proposal_ref, proposal_revision=1, operation_id="op-after-reject",
        credential=op_settings.app_operator_credential, settings=op_settings,
    )
    assert apply_outcome.status == "apply_rejected" and apply_outcome.error_code == "PROPOSAL_REJECTED"

    view = get_proposal_for_review(proposal_ref, credential=op_settings.app_operator_credential, settings=op_settings)
    assert view.status == "rejected"
    assert view.run_status == "diagnosed"
    assert view.terminal_reason == "proposal_rejected"
    assert "customer.updated" in view.explanation
    assert len(view.citations) == 2
    assert view.current_config_revision == view.baseline_revision


def test_stale_baseline_and_tampered_proposal_rejected(checkpoint_database, monkeypatch, capsys):
    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    assert snapshot is not None
    seed_integration(
        SecretStr(checkpoint_database), "lab-demo", "events",
        expected_event="customer.updated", required_api_version="v1",
    )
    op_settings = _operator_settings(checkpoint_database)

    # Case A: Baseline changes AFTER approval, BEFORE apply -> apply rejected inside write tx.
    report_a = _run_demo_webhook_investigation(checkpoint_database, snapshot, monkeypatch, capsys, save_review=True)
    prop_a = report_a["proposals"][0]["proposal_ref"]
    record_proposal_decision(
        prop_a, "approved", proposal_revision=1,
        credential=op_settings.app_operator_credential, settings=op_settings,
    )
    seed_integration(
        SecretStr(checkpoint_database), "lab-demo", "events",
        expected_event="customer.updated", required_api_version="v1", reset=True,
    )
    outcome_a = apply_approved_proposal(
        prop_a, proposal_revision=1, operation_id="op-stale-baseline",
        credential=op_settings.app_operator_credential, settings=op_settings,
    )
    assert outcome_a.status == "apply_rejected" and outcome_a.error_code == "STALE_BASELINE"
    replayed_a = apply_approved_proposal(
        prop_a, proposal_revision=1, operation_id="op-stale-baseline",
        credential=op_settings.app_operator_credential, settings=op_settings,
    )
    assert replayed_a.replayed and replayed_a.error_code == "STALE_BASELINE"

    # Case B: Proposal tampered with in DB after approval -> fingerprint mismatch caught inside write tx.
    report_b = _run_demo_webhook_investigation(checkpoint_database, snapshot, monkeypatch, capsys, save_review=True)
    prop_b = report_b["proposals"][0]["proposal_ref"]
    record_proposal_decision(
        prop_b, "approved", proposal_revision=1,
        credential=op_settings.app_operator_credential, settings=op_settings,
    )
    with psycopg.connect(checkpoint_database, autocommit=True) as conn:
        conn.execute("UPDATE app.proposals SET explanation = 'tampered' WHERE proposal_ref = %s", (prop_b,))
    outcome_b = apply_approved_proposal(
        prop_b, proposal_revision=1, operation_id="op-tampered",
        credential=op_settings.app_operator_credential, settings=op_settings,
    )
    assert outcome_b.status == "apply_rejected" and outcome_b.error_code == "PROPOSAL_FINGERPRINT_MISMATCH"


def test_stale_proposal_can_be_rejected_but_not_approved(checkpoint_database, monkeypatch, capsys):
    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    assert snapshot is not None
    seed_integration(
        SecretStr(checkpoint_database), "lab-demo", "events",
        expected_event="customer.updated", required_api_version="v1",
    )
    op_settings = _operator_settings(checkpoint_database)
    report = _run_demo_webhook_investigation(checkpoint_database, snapshot, monkeypatch, capsys, save_review=True)
    proposal_ref = report["proposals"][0]["proposal_ref"]

    # Mutate saved integration so proposal rev 1 becomes stale before any decision.
    changed = seed_integration(
        SecretStr(checkpoint_database), "lab-demo", "events",
        expected_event="customer.updated", required_api_version="v1", reset=True,
    )
    assert changed["config_seq"] == 2

    with pytest.raises(ExecutionError) as err:
        record_proposal_decision(
            proposal_ref, "approved", proposal_revision=1,
            credential=op_settings.app_operator_credential, settings=op_settings,
        )
    assert err.value.code == "STALE_BASELINE"

    stale_view = get_proposal_for_review(
        proposal_ref, credential=op_settings.app_operator_credential, settings=op_settings,
    )
    assert stale_view.status == "stale"
    assert stale_view.baseline_matches_current is False

    # Backend permits rejecting a stale proposal without changing the current saved config.
    rejected = record_proposal_decision(
        proposal_ref, "rejected", proposal_revision=1,
        credential=op_settings.app_operator_credential, settings=op_settings,
        reason="Config moved ahead; discard stale candidate",
    )
    assert rejected.decision == "rejected"
    assert rejected.proposal_status == "rejected"

    blocked = apply_approved_proposal(
        proposal_ref, proposal_revision=1, operation_id="op-after-stale-reject",
        credential=op_settings.app_operator_credential, settings=op_settings,
    )
    assert blocked.status == "apply_rejected" and blocked.error_code == "PROPOSAL_REJECTED"

    with psycopg.connect(checkpoint_database) as conn:
        assert conn.execute(
            "SELECT config_seq, config_revision FROM app.integrations WHERE integration_ref = 'lab-demo'",
        ).fetchone() == (2, changed["config_revision"])


@pytest.mark.parametrize("failure_mode", ["budget", "invariant"])
def test_failed_verification_restores_as_new_revision_and_blocks_stale_reapply(
    checkpoint_database, monkeypatch, capsys, failure_mode,
):
    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    assert snapshot is not None
    seed = seed_integration(
        SecretStr(checkpoint_database), "lab-demo", "events",
        expected_event="customer.updated", required_api_version="v1",
    )
    initial_rev = seed["config_revision"]
    report = _run_demo_webhook_investigation(checkpoint_database, snapshot, monkeypatch, capsys, save_review=True)
    prop_ref = report["proposals"][0]["proposal_ref"]

    # Exercise both a real loopback HTTP budget failure and a real loopback invariant failure.
    if failure_mode == "budget":
        op_settings = _operator_settings(checkpoint_database, max_lab_http_requests=1)
        expected_error = "BUDGET_EXHAUSTED"
        expected_attempts = 1
    else:
        op_settings = _operator_settings(checkpoint_database)
        expected_error = "SAVED_CHECKS_FAILED"
        expected_attempts = 5
        from api_debugger.lab.event_scenario import EventScenario

        orig_reset = EventScenario.reset

        def stale_lab_event(self):
            orig_reset(self)
            # Omit customer.updated from the lab so independent event_delivered/consumed invariants fail.
            self.api.events = [event for event in self.api.events if event["type"] != "customer.updated"]

        monkeypatch.setattr(EventScenario, "reset", stale_lab_event)

    record_proposal_decision(
        prop_ref, "approved", proposal_revision=1,
        credential=op_settings.app_operator_credential, settings=op_settings,
    )
    op_id = f"op-fail-restore-{failure_mode}"
    outcome = apply_approved_proposal(
        prop_ref, proposal_revision=1, operation_id=op_id,
        credential=op_settings.app_operator_credential, settings=op_settings,
    )
    assert outcome.status == "unresolved"
    assert outcome.operation_status == "verification_failed_restored"
    assert outcome.restore_outcome == "restored"
    assert outcome.error_code == expected_error
    assert outcome.previous_revision == initial_rev
    assert outcome.applied_revision != initial_rev
    assert outcome.restored_revision is not None
    assert outcome.restored_revision != initial_rev
    assert outcome.restored_revision != outcome.applied_revision
    assert outcome.http_attempts == expected_attempts
    if failure_mode == "invariant":
        assert outcome.checks["saved"]["passed"] is False
        assert outcome.checks["saved"]["event_delivered"] is False
        assert outcome.checks["saved"]["event_consumed"] is False

    with psycopg.connect(checkpoint_database, row_factory=dict_row) as conn:
        int_row = conn.execute("SELECT * FROM app.integrations WHERE integration_ref = 'lab-demo'").fetchone()
        assert int_row["config_seq"] == 3
        assert int_row["config_revision"] == outcome.restored_revision
        assert int_row["config"]["event_type"] == "customer.created"
        run_row = conn.execute("SELECT * FROM app.runs WHERE run_ref = %s", (report["context"]["run_ref"],)).fetchone()
        assert run_row["status"] == "unresolved" and run_row["resolved_revision"] is None

    # Replay returns stored restore outcome; new operation with old approval is rejected as stale.
    replayed = apply_approved_proposal(
        prop_ref, proposal_revision=1, operation_id=op_id,
        credential=op_settings.app_operator_credential, settings=op_settings,
    )
    assert replayed.replayed and replayed.restored_revision == outcome.restored_revision
    retry_new_op = apply_approved_proposal(
        prop_ref, proposal_revision=1, operation_id=f"op-new-after-restore-{failure_mode}",
        credential=op_settings.app_operator_credential, settings=op_settings,
    )
    assert retry_new_op.status == "apply_rejected" and retry_new_op.error_code == "STALE_BASELINE"


def test_failed_verification_skips_restore_when_cas_sees_intervening_edit_and_resumes_pending_verification(
    checkpoint_database, monkeypatch, capsys,
):
    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    assert snapshot is not None
    seed_integration(
        SecretStr(checkpoint_database), "lab-demo", "events",
        expected_event="customer.updated", required_api_version="v1",
    )
    op_settings = _operator_settings(checkpoint_database)

    # Part 1: Crash after apply commit (before verification completes), then retry picks up pending verification.
    report1 = _run_demo_webhook_investigation(checkpoint_database, snapshot, monkeypatch, capsys, save_review=True)
    prop1 = report1["proposals"][0]["proposal_ref"]
    record_proposal_decision(
        prop1, "approved", proposal_revision=1,
        credential=op_settings.app_operator_credential, settings=op_settings,
    )

    def crash_during_verify(*args):
        # Confirm apply already committed outside this verifier call.
        with psycopg.connect(checkpoint_database, row_factory=dict_row) as conn:
            op = conn.execute("SELECT * FROM app.operations WHERE operation_id = 'op-pending-resume'").fetchone()
            assert op["status"] == "applied_pending_verification"
        raise RuntimeError("simulated worker crash before verification recorded")

    with pytest.raises(RuntimeError):
        apply_approved_proposal(
            prop1, proposal_revision=1, operation_id="op-pending-resume",
            credential=op_settings.app_operator_credential, settings=op_settings,
            verify_fn=crash_during_verify,
        )

    resumed = apply_approved_proposal(
        prop1, proposal_revision=1, operation_id="op-pending-resume",
        credential=op_settings.app_operator_credential, settings=op_settings,
    )
    assert resumed.status == "resolved_verified"
    assert resumed.applied_now is False and resumed.verified_now is True
    with psycopg.connect(checkpoint_database, row_factory=dict_row) as conn:
        assert conn.execute("SELECT config_seq FROM app.integrations WHERE integration_ref = 'lab-demo'").fetchone()["config_seq"] == 2

    # Part 2: Intervening edit occurs while verification runs outside DB transaction -> CAS refuses restore.
    seed_integration(
        SecretStr(checkpoint_database), "lab-demo", "events",
        expected_event="customer.updated", required_api_version="v1", reset=True,
    )
    report2 = _run_demo_webhook_investigation(checkpoint_database, snapshot, monkeypatch, capsys, save_review=True)
    prop2 = report2["proposals"][0]["proposal_ref"]
    record_proposal_decision(
        prop2, "approved", proposal_revision=1,
        credential=op_settings.app_operator_credential, settings=op_settings,
    )

    intervening_revision = None

    def concurrent_edit_and_fail(saved, applied_config, expected_event, required_version, settings):
        nonlocal intervening_revision
        edited_config = applied_config.model_copy(
            update={"pagination": applied_config.pagination.model_copy(update={"max_requests": 7})},
        )
        with psycopg.connect(checkpoint_database, autocommit=True, row_factory=dict_row) as conn:
            cur = conn.execute("SELECT config_seq, fixture_version, seed FROM app.integrations WHERE integration_ref = 'lab-demo'").fetchone()
            next_seq = int(cur["config_seq"]) + 1
            intervening_revision = compute_revision("lab-demo", cur["fixture_version"], int(cur["seed"]), edited_config, seq=next_seq)
            conn.execute(
                "UPDATE app.integrations SET config = %s, config_seq = %s, config_revision = %s WHERE integration_ref = 'lab-demo'",
                (Jsonb(edited_config.model_dump(mode="json")), next_seq, intervening_revision),
            )
        return VerificationOutcome(passed=False, http_attempts=2, checks={"failure_reason": "INJECTED_FAIL"}, failure_reason="INJECTED_FAIL")

    cas_outcome = apply_approved_proposal(
        prop2, proposal_revision=1, operation_id="op-cas-conflict",
        credential=op_settings.app_operator_credential, settings=op_settings,
        verify_fn=concurrent_edit_and_fail,
    )
    assert cas_outcome.status == "unresolved"
    assert cas_outcome.operation_status == "verification_failed_needs_attention"
    assert cas_outcome.restore_outcome == "needs_operator_attention"
    assert cas_outcome.restored_revision is None

    with psycopg.connect(checkpoint_database, row_factory=dict_row) as conn:
        int_row = conn.execute("SELECT * FROM app.integrations WHERE integration_ref = 'lab-demo'").fetchone()
        assert int_row["config_revision"] == intervening_revision
        assert int_row["config"]["pagination"]["max_requests"] == 7
