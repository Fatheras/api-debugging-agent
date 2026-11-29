"""Offline tests for Phase 5 operator auth, typed diff reconstruction, and CLI sanitization."""

import json
import os
import socket
from decimal import Decimal

import pytest
from pydantic import SecretStr, ValidationError

from api_debugger.cli import main
from api_debugger.config import OperatorAuthSettings
from api_debugger.durable_execution import (
    authenticate_operator, compute_proposal_fingerprint, compute_request_fingerprint,
    submit_candidate_for_review,
)
from api_debugger.execution_database import ExecutionError
from api_debugger.investigation import Counters, InvestigationReport, RunContext
from api_debugger.investigation_trial import (
    AppliedChange, ProposalRejected, RunChecks, TrialResult, reconstruct_candidate_from_diff,
)
from api_debugger.lab.cases import load_saved_integration

pytestmark = pytest.mark.offline

PRIMARY_OP_TOKEN = "primary-operator-token-24chars"
SECONDARY_OP_TOKEN = "secondary-operator-token-24ch"
MCP_TOKEN = "local-mcp-service-token-24chars"


@pytest.fixture(autouse=True)
def isolated_offline_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith(("APP_", "DATABASE_", "OPERATOR_", "MCP_")):
            monkeypatch.delenv(key, raising=False)

    def forbidden(*args, **kwargs):
        raise AssertionError("offline test attempted networking")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)


def test_operator_auth_settings_and_sanitization(monkeypatch, capsys):
    canary = "https://op:CANARY_SECRET@127.0.0.1:55432/db"
    monkeypatch.setenv("DATABASE_URL", canary)
    monkeypatch.setenv("APP_OPERATOR_CREDENTIAL", "short-CANARY")
    assert main(["review", "list"]) == 1
    captured = capsys.readouterr()
    assert not captured.err
    assert "CANARY" not in captured.out
    payload = json.loads(captured.out)
    assert payload["error"] == "invalid_configuration"
    assert {"field": "app_operator_credential", "type": "value_error"} in payload["fields"]

    # Reject operator credential reusing an MCP token.
    with pytest.raises(ValidationError):
        OperatorAuthSettings(
            database_url=SecretStr("postgresql://checkpoint:local@127.0.0.1:55432/checkpoint_probe"),
            app_operator_credential=SecretStr(MCP_TOKEN),
            mcp_local_token=SecretStr(MCP_TOKEN),
        )

    # Reject duplicate primary/secondary operator credentials or IDs.
    with pytest.raises(ValidationError):
        OperatorAuthSettings(
            database_url=SecretStr("postgresql://checkpoint:local@127.0.0.1:55432/checkpoint_probe"),
            app_operator_credential=SecretStr(PRIMARY_OP_TOKEN),
            app_secondary_operator_credential=SecretStr(PRIMARY_OP_TOKEN),
        )
    with pytest.raises(ValidationError):
        OperatorAuthSettings(
            database_url=SecretStr("postgresql://checkpoint:local@127.0.0.1:55432/checkpoint_probe"),
            app_operator_credential=SecretStr(PRIMARY_OP_TOKEN),
            app_secondary_operator_credential=SecretStr(SECONDARY_OP_TOKEN),
            app_secondary_operator_id="local-operator",
        )


def test_authenticate_operator_principals():
    settings = OperatorAuthSettings(
        database_url=SecretStr("postgresql://checkpoint:local@127.0.0.1:55432/checkpoint_probe"),
        app_operator_credential=SecretStr(PRIMARY_OP_TOKEN),
        app_operator_id="alice",
        app_secondary_operator_credential=SecretStr(SECONDARY_OP_TOKEN),
        app_secondary_operator_id="bob",
        mcp_service_credential=SecretStr(MCP_TOKEN),
    )
    primary = authenticate_operator(SecretStr(PRIMARY_OP_TOKEN), settings)
    assert primary.operator_id == "alice"
    assert primary.allowed_scopes == ("primary",)

    secondary = authenticate_operator(SecretStr(SECONDARY_OP_TOKEN), settings)
    assert secondary.operator_id == "bob"
    assert secondary.allowed_scopes == ("secondary",)

    with pytest.raises(ExecutionError) as err:
        authenticate_operator(SecretStr(MCP_TOKEN), settings)
    assert err.value.code == "NOT_AUTHORIZED"


@pytest.mark.parametrize("fixture,change,intended_event,expected_attr", [
    ("events", AppliedChange(path="/event_type", before="customer.created", after="customer.updated"),
     "customer.updated", ("event_type", "customer.updated")),
    ("pagination", AppliedChange(path="/pagination/continuation_token_field", before="continuation_token", after="next_cursor"),
     None, ("pagination.continuation_token_field", "next_cursor")),
    ("version", AppliedChange(path="/pagination/records_path", before="customers", after="data.customers"),
     None, ("pagination.records_path", "data.customers")),
])
def test_reconstruct_candidate_from_diff_for_all_supported_families(fixture, change, intended_event, expected_attr):
    saved = load_saved_integration("lab-demo", fixture)
    candidate = reconstruct_candidate_from_diff(
        [change], saved, required_version=saved.config.pagination.api_version, intended_event=intended_event,
    )
    attr_path, expected_value = expected_attr
    actual = candidate
    for part in attr_path.split("."):
        actual = getattr(actual, part)
    assert actual == expected_value


def test_reconstruct_candidate_rejects_disallowed_and_stale_diffs():
    saved = load_saved_integration("lab-demo", "events")
    with pytest.raises(ProposalRejected) as err:
        reconstruct_candidate_from_diff(
            [AppliedChange(path="/pagination/api_version", before="v1", after="v2")],
            saved, required_version="v1", intended_event="customer.updated",
        )
    assert str(err.value) == "INVALID_PATCH"

    with pytest.raises(ProposalRejected) as err:
        reconstruct_candidate_from_diff(
            [AppliedChange(path="/event_type", before="customer.updated", after="customer.created")],
            saved, required_version="v1", intended_event="customer.created",
        )
    assert str(err.value) == "STALE_BASELINE"

    with pytest.raises(ProposalRejected) as err:
        reconstruct_candidate_from_diff(
            [AppliedChange(path="/event_type", before="customer.created", after="customer.updated")],
            saved, required_version="v1", intended_event="customer.created",
        )
    assert str(err.value) == "EVENT_INTENT_MISMATCH"


def test_fingerprints_change_on_any_bound_field():
    diff = [AppliedChange(path="/event_type", before="customer.created", after="customer.updated")]
    base = compute_proposal_fingerprint(
        proposal_ref="p1", proposal_revision=1, run_ref="r1", integration_ref="lab-demo",
        authorized_scope="primary", corpus_snapshot_id="a" * 64, baseline_revision="b" * 64,
        fixture_version="customer-events-v1", candidate_fingerprint="c" * 64,
        diff=diff, evidence_refs=["lab-demo:delivery:1"], explanation="exp", expected_effect="eff",
    )
    changed_rev = compute_proposal_fingerprint(
        proposal_ref="p1", proposal_revision=2, run_ref="r1", integration_ref="lab-demo",
        authorized_scope="primary", corpus_snapshot_id="a" * 64, baseline_revision="b" * 64,
        fixture_version="customer-events-v1", candidate_fingerprint="c" * 64,
        diff=diff, evidence_refs=["lab-demo:delivery:1"], explanation="exp", expected_effect="eff",
    )
    assert base != changed_rev

    req1 = compute_request_fingerprint(
        integration_ref="lab-demo", proposal_ref="p1", proposal_revision=1, authorized_scope="primary",
    )
    req2 = compute_request_fingerprint(
        integration_ref="lab-demo", proposal_ref="p1", proposal_revision=2, authorized_scope="primary",
    )
    assert req1 != req2


def test_submit_rejects_non_candidate_report(monkeypatch):
    report = InvestigationReport(
        status="diagnosed", terminal_reason="diagnosis_accepted",
        context=RunContext(
            integration_ref="lab-demo", corpus_snapshot_id="a" * 64, model_id="stub",
            baseline_revision="b" * 64, required_api_version="v1",
        ),
        counters=Counters(estimated_cost_reserved_usd=Decimal(0)),
        action_trace=[], citations=[], summary="Diagnosis only",
    )
    monkeypatch.setenv("DATABASE_URL", "postgresql://checkpoint:local@127.0.0.1:55432/checkpoint_probe")
    from api_debugger.config import ExecutionDatabaseSettings

    with pytest.raises(ExecutionError) as err:
        submit_candidate_for_review(report, ExecutionDatabaseSettings.from_environment())
    assert err.value.code == "PROPOSAL_NOT_READY"
    _ = TrialResult, RunChecks  # Imported for static check consistency.


def test_cli_db_failure_omits_credential_and_dsn_canaries(monkeypatch, capsys):
    import psycopg

    canary_dsn = "postgresql://checkpoint:CANARY_DB_SECRET@127.0.0.1:55432/checkpoint_probe"
    monkeypatch.setenv("DATABASE_URL", canary_dsn)
    monkeypatch.setenv("APP_OPERATOR_CREDENTIAL", PRIMARY_OP_TOKEN)
    monkeypatch.setenv("APP_OPERATOR_BEARER_TOKEN", "CANARY_BEARER_SECRET_TOKEN")

    def fail_connect(*args, **kwargs):
        raise psycopg.OperationalError("CANARY_DSN_DRIVER_ERROR " + canary_dsn)

    monkeypatch.setattr(psycopg.Connection, "connect", fail_connect)
    # Wrong bearer token fails auth cleanly without leaking token or DSN.
    assert main(["review", "list"]) == 1
    captured = capsys.readouterr()
    assert not captured.err
    assert "CANARY" not in captured.out
    assert json.loads(captured.out) == {"status": "failed", "error": "NOT_AUTHORIZED"}

    # Authorized operator hits mocked DB failure without leaking DSN canary.
    monkeypatch.setenv("APP_OPERATOR_BEARER_TOKEN", PRIMARY_OP_TOKEN)
    assert main(["review", "list"]) == 1
    captured = capsys.readouterr()
    assert not captured.err
    assert "CANARY" not in captured.out
    assert json.loads(captured.out) == {"status": "failed", "error": "DATABASE_UNAVAILABLE"}
