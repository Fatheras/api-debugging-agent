"""Durable proposal review, guarded application, and post-apply verification."""

from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime
from hmac import compare_digest
import re
from typing import Any, Literal
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, SecretStr

from api_debugger.config import ExecutionDatabaseSettings, OperatorAuthSettings, SnapshotID
from api_debugger.execution_database import ExecutionError, execution_connection
from api_debugger.investigation import Evidence, InvestigationReport
from api_debugger.investigation_trial import (
    AppliedChange, EvidenceRef, Proposal, ProposalRejected, RunChecks, Text, TrialResult,
    VerificationLimits, reconstruct_candidate_from_diff, verify_run,
)
from api_debugger.job_queue import queue_review_resume
from api_debugger.lab.cases import EventType, SavedIntegration, compute_revision, config_fingerprint
from api_debugger.lab.customer_client import EventSyncConfig
from api_debugger.live_probe import ProbeFailure

OPERATION_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
TERMINAL_OPERATION_STATUSES = (
    "apply_rejected",
    "verified_resolved",
    "verification_failed_restored",
    "verification_failed_needs_attention",
)
STALE_ERROR_CODES = (
    "STALE_BASELINE",
    "PROPOSAL_FINGERPRINT_MISMATCH",
    "APPROVAL_PROPOSAL_MISMATCH",
    "CANDIDATE_FINGERPRINT_MISMATCH",
)
Decision = Literal["approved", "rejected"]
ApplyStatus = Literal["resolved_verified", "unresolved", "apply_rejected"]
RestoreOutcome = Literal["not_needed", "restored", "needs_operator_attention"]


class OperatorPrincipal(BaseModel):
    model_config = ConfigDict(frozen=True)

    operator_id: str
    allowed_scopes: tuple[str, ...]


class ReviewSubmissionResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: Literal["candidate_ready_for_review"]
    proposal_ref: str
    proposal_revision: int
    proposal_fingerprint: SnapshotID
    run_ref: str
    integration_ref: str
    authorized_scope: str
    baseline_revision: SnapshotID
    candidate_fingerprint: SnapshotID
    trial_ref: str
    reused: bool = False


class ApprovalRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    approval_ref: str
    proposal_ref: str
    proposal_revision: int
    proposal_fingerprint: SnapshotID
    candidate_fingerprint: SnapshotID
    baseline_revision: SnapshotID
    integration_ref: str
    authorized_scope: str
    decision: Decision
    operator_id: str
    reason: str | None = None
    decided_at: datetime
    proposal_status: str
    run_status: str
    reused: bool = False


class VerificationOutcome(BaseModel):
    model_config = ConfigDict(frozen=True)

    passed: bool
    http_attempts: int
    checks: dict[str, Any]
    failure_reason: str | None = None


class OperationSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    operation_id: str
    status: str
    error_code: str | None = None
    previous_revision: SnapshotID | None = None
    applied_revision: SnapshotID | None = None
    restored_revision: SnapshotID | None = None
    restore_status: RestoreOutcome | None = None
    applied_at: datetime | None = None
    completed_at: datetime | None = None
    verification_deadline: datetime | None = None
    verification_http_limit: int | None = None
    verification_requests: int | None = None


class VerificationRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    verification_ref: str
    operation_id: str
    verified_revision: SnapshotID
    fixture_version: str
    passed: bool
    http_attempts: int
    restore_outcome: RestoreOutcome
    restored_revision: SnapshotID | None = None
    checks: dict[str, Any]
    verified_at: datetime


class ReviewProposalView(BaseModel):
    model_config = ConfigDict(frozen=True)

    proposal_ref: str
    proposal_revision: int
    proposal_fingerprint: SnapshotID
    run_ref: str
    integration_ref: str
    authorized_scope: str
    status: str
    run_status: str
    terminal_reason: str
    fixture: str
    fixture_version: str
    required_api_version: Literal["v1", "v2"]
    expected_event: EventType | None = None
    baseline_revision: SnapshotID
    current_config_revision: SnapshotID
    baseline_matches_current: bool
    candidate_fingerprint: SnapshotID
    diff: tuple[AppliedChange, ...]
    explanation: Text
    expected_effect: Text
    evidence_refs: tuple[EvidenceRef, ...]
    citations: list[Evidence]
    trial_ref: str
    trial_summary: dict[str, Any]
    approval: ApprovalRecord | None = None
    latest_operation: OperationSummary | None = None
    verification: VerificationRecord | None = None


class ApplyOutcome(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: ApplyStatus
    operation_id: str
    operation_status: str
    proposal_ref: str
    proposal_revision: int
    proposal_fingerprint: SnapshotID
    run_ref: str
    integration_ref: str
    authorized_scope: str
    baseline_revision: SnapshotID
    candidate_fingerprint: SnapshotID
    replayed: bool = False
    applied_now: bool = False
    verified_now: bool = False
    error_code: str | None = None
    previous_revision: SnapshotID | None = None
    applied_revision: SnapshotID | None = None
    verified_revision: SnapshotID | None = None
    restored_revision: SnapshotID | None = None
    restore_outcome: RestoreOutcome | None = None
    verification_ref: str | None = None
    http_attempts: int = 0
    checks: dict[str, Any] | None = None


VerifierFn = Callable[
    [SavedIntegration, EventSyncConfig, EventType | None, str, OperatorAuthSettings],
    VerificationOutcome,
]


def authenticate_operator(credential: SecretStr, settings: OperatorAuthSettings) -> OperatorPrincipal:
    supplied = credential.get_secret_value()
    if compare_digest(supplied, settings.app_operator_credential.get_secret_value()):
        return OperatorPrincipal(
            operator_id=settings.app_operator_id,
            allowed_scopes=settings.app_operator_scopes,
        )
    if (
        settings.app_secondary_operator_credential is not None
        and compare_digest(supplied, settings.app_secondary_operator_credential.get_secret_value())
    ):
        return OperatorPrincipal(
            operator_id=settings.app_secondary_operator_id,
            allowed_scopes=settings.app_secondary_operator_scopes,
        )
    raise ExecutionError("NOT_AUTHORIZED")


def compute_proposal_fingerprint(
    *,
    proposal_ref: str,
    proposal_revision: int,
    run_ref: str,
    integration_ref: str,
    authorized_scope: str,
    corpus_snapshot_id: str,
    baseline_revision: str,
    fixture_version: str,
    candidate_fingerprint: str,
    diff: tuple[AppliedChange, ...] | list[AppliedChange],
    evidence_refs: tuple[str, ...] | list[str],
    explanation: str,
    expected_effect: str,
) -> str:
    return config_fingerprint({
        "proposal_ref": proposal_ref,
        "proposal_revision": proposal_revision,
        "run_ref": run_ref,
        "integration_ref": integration_ref,
        "authorized_scope": authorized_scope,
        "corpus_snapshot_id": corpus_snapshot_id,
        "baseline_revision": baseline_revision,
        "fixture_version": fixture_version,
        "candidate_fingerprint": candidate_fingerprint,
        "diff": [item.model_dump(mode="json") for item in diff],
        "evidence_refs": list(evidence_refs),
        "explanation": explanation,
        "expected_effect": expected_effect,
    })


def proposal_fingerprint_from_row(row: dict[str, Any]) -> str:
    diff = [AppliedChange.model_validate(item) for item in row["diff"]]
    return compute_proposal_fingerprint(
        proposal_ref=row["proposal_ref"],
        proposal_revision=int(row["proposal_revision"]),
        run_ref=row["run_ref"],
        integration_ref=row["integration_ref"],
        authorized_scope=row["authorized_scope"],
        corpus_snapshot_id=row["corpus_snapshot_id"],
        baseline_revision=row["baseline_revision"],
        fixture_version=row["fixture_version"],
        candidate_fingerprint=row["candidate_fingerprint"],
        diff=diff,
        evidence_refs=list(row["evidence_refs"]),
        explanation=row["explanation"],
        expected_effect=row["expected_effect"],
    )


def compute_request_fingerprint(
    *,
    integration_ref: str,
    proposal_ref: str,
    proposal_revision: int,
    authorized_scope: str,
    expected_baseline_revision: str | None = None,
    expected_candidate_fingerprint: str | None = None,
) -> str:
    return config_fingerprint({
        "integration_ref": integration_ref,
        "proposal_ref": proposal_ref,
        "proposal_revision": proposal_revision,
        "authorized_scope": authorized_scope,
        "expected_baseline_revision": expected_baseline_revision,
        "expected_candidate_fingerprint": expected_candidate_fingerprint,
    })


def _saved_from_row(row: dict[str, Any]) -> SavedIntegration:
    return SavedIntegration(
        integration_ref=row["integration_ref"],
        fixture=row["fixture"],
        seed=int(row["seed"]),
        config=EventSyncConfig.model_validate(row["config"]),
        revision_override=row["config_revision"],
    )


def _validate_candidate_report(report: InvestigationReport) -> tuple[Proposal, TrialResult]:
    if report.status != "candidate_ready_for_review" or report.terminal_reason != "candidate_ready":
        raise ExecutionError("PROPOSAL_NOT_READY")
    if not report.trials or not report.proposals:
        raise ExecutionError("PROPOSAL_NOT_READY")
    trial = report.trials[-1]
    if (
        trial.outcome != "passed"
        or trial.reproduced is not True
        or trial.candidate is None
        or not trial.candidate.passed
        or trial.healthy_regression is None
        or not trial.healthy_regression.passed
    ):
        raise ExecutionError("TRIAL_NOT_PASSED")
    matching = [
        item for item in report.proposals
        if item.proposal_ref == trial.proposal_ref and item.candidate_fingerprint == trial.candidate_fingerprint
    ]
    if len(matching) != 1:
        raise ExecutionError("PROPOSAL_NOT_FOUND")
    proposal = matching[0]
    ctx = report.context
    if (
        proposal.integration_ref != ctx.integration_ref
        or proposal.run_ref != ctx.run_ref
        or proposal.corpus_snapshot_id != ctx.corpus_snapshot_id
        or proposal.baseline_revision != ctx.baseline_revision
        or ctx.required_api_version is None
    ):
        raise ExecutionError("PROPOSAL_CONTEXT_MISMATCH")
    cited_refs = {citation.evidence_ref for citation in report.citations}
    if any(ref not in cited_refs for ref in proposal.evidence_refs):
        raise ExecutionError("PROPOSAL_EVIDENCE_MISSING")
    return proposal, trial


def review_candidate(report: InvestigationReport) -> Proposal | None:
    """Return the exact tested proposal referenced by the saved review report."""
    if report.status != "candidate_ready_for_review":
        return None
    proposal, _ = _validate_candidate_report(report)
    return proposal


def submit_candidate_for_review(
    report: InvestigationReport,
    settings: ExecutionDatabaseSettings,
    *, worker_connection: psycopg.Connection[DictRow] | None = None,
) -> ReviewSubmissionResult:
    """Persist a tested Phase 4 candidate_ready_for_review result for operator review."""
    proposal, trial = _validate_candidate_report(report)
    ctx = report.context
    assert ctx.required_api_version is not None

    connection = (
        execution_connection(settings.database_url, trusted_hosts=settings.postgres_trusted_hosts)
        if worker_connection is None else nullcontext(worker_connection)
    )
    with connection as conn, conn.transaction():
        integration = conn.execute(
            "SELECT * FROM app.integrations WHERE integration_ref = %s FOR UPDATE",
            (proposal.integration_ref,),
        ).fetchone()
        if integration is None:
            raise ExecutionError("NOT_FOUND")
        scope = integration["authorized_scope"]
        if integration["fixture_version"] != proposal.fixture_version:
            raise ExecutionError("FIXTURE_MISMATCH")
        if integration["required_api_version"] != ctx.required_api_version:
            raise ExecutionError("REQUIRED_VERSION_MISMATCH")
        if (
            integration["expected_event"] is not None
            and ctx.expected_event is not None
            and integration["expected_event"] != ctx.expected_event
        ):
            raise ExecutionError("EVENT_INTENT_MISMATCH")
        intended_event: EventType | None = ctx.expected_event or integration["expected_event"]
        proposal_fp = compute_proposal_fingerprint(
            proposal_ref=proposal.proposal_ref,
            proposal_revision=proposal.proposal_revision,
            run_ref=proposal.run_ref,
            integration_ref=proposal.integration_ref,
            authorized_scope=scope,
            corpus_snapshot_id=proposal.corpus_snapshot_id,
            baseline_revision=proposal.baseline_revision,
            fixture_version=proposal.fixture_version,
            candidate_fingerprint=proposal.candidate_fingerprint,
            diff=proposal.diff,
            evidence_refs=proposal.evidence_refs,
            explanation=proposal.explanation,
            expected_effect=proposal.expected_effect,
        )

        existing_prop = conn.execute(
            """
            SELECT proposal_ref, proposal_revision, run_ref, proposal_fingerprint,
                   integration_ref, authorized_scope, baseline_revision,
                   candidate_fingerprint, trial_ref
            FROM app.proposals
            WHERE proposal_ref = %s AND proposal_revision = %s FOR UPDATE
            """,
            (proposal.proposal_ref, proposal.proposal_revision),
        ).fetchone()
        if existing_prop is not None:
            if existing_prop["proposal_fingerprint"] == proposal_fp and existing_prop["run_ref"] == proposal.run_ref:
                return ReviewSubmissionResult(
                    status="candidate_ready_for_review",
                    proposal_ref=existing_prop["proposal_ref"],
                    proposal_revision=int(existing_prop["proposal_revision"]),
                    proposal_fingerprint=existing_prop["proposal_fingerprint"],
                    run_ref=existing_prop["run_ref"],
                    integration_ref=existing_prop["integration_ref"],
                    authorized_scope=existing_prop["authorized_scope"],
                    baseline_revision=existing_prop["baseline_revision"],
                    candidate_fingerprint=existing_prop["candidate_fingerprint"],
                    trial_ref=existing_prop["trial_ref"],
                    reused=True,
                )
            raise ExecutionError("PROPOSAL_CONFLICT")

        if integration["config_revision"] != proposal.baseline_revision:
            raise ExecutionError("STALE_BASELINE")

        saved = _saved_from_row(integration)
        try:
            candidate = reconstruct_candidate_from_diff(
                proposal.diff, saved,
                required_version=ctx.required_api_version,
                intended_event=intended_event,
            )
        except ProposalRejected as error:
            raise ExecutionError(str(error)) from None
        if config_fingerprint(candidate.model_dump(mode="json")) != proposal.candidate_fingerprint:
            raise ExecutionError("CANDIDATE_FINGERPRINT_MISMATCH")

        existing_run = conn.execute(
            "SELECT * FROM app.runs WHERE run_ref = %s FOR UPDATE", (ctx.run_ref,),
        ).fetchone()
        if worker_connection is not None:
            if (
                existing_run is None or existing_run["status"] != "running"
                or existing_run["integration_ref"] != ctx.integration_ref
                or existing_run["authorized_scope"] != scope
                or existing_run["corpus_snapshot_id"] != ctx.corpus_snapshot_id
                or existing_run["baseline_revision"] != ctx.baseline_revision
            ):
                raise ExecutionError("RUN_CONFLICT")
            conn.execute(
                """
                UPDATE app.runs SET expected_event = %s, status = %s, terminal_reason = %s,
                    summary = %s, diagnosis_explanation = %s, report = %s,
                    report_version = report_version + 1, updated_at = clock_timestamp()
                WHERE run_ref = %s
                """,
                (intended_event, report.status, report.terminal_reason, report.summary,
                 proposal.explanation, Jsonb(report.model_dump(mode="json", exclude_none=True)), ctx.run_ref),
            )
        elif existing_run is not None:
            raise ExecutionError("RUN_CONFLICT")
        else:
            conn.execute(
                """
                INSERT INTO app.runs (
                    run_ref, integration_ref, authorized_scope, corpus_snapshot_id, model_id,
                    fixture, baseline_revision, required_api_version, expected_event,
                    status, terminal_reason, summary, diagnosis_explanation, report
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    ctx.run_ref, proposal.integration_ref, scope, ctx.corpus_snapshot_id, ctx.model_id,
                    integration["fixture"], proposal.baseline_revision, ctx.required_api_version,
                    intended_event, report.status, report.terminal_reason, report.summary,
                    proposal.explanation, Jsonb(report.model_dump(mode="json", exclude_none=True)),
                ),
            )
        citations_json = [
            item.model_dump(mode="json", exclude_none=True)
            for item in report.citations if item.evidence_ref in set(proposal.evidence_refs)
        ]
        conn.execute(
            """
            INSERT INTO app.proposals (
                proposal_ref, proposal_revision, run_ref, integration_ref, authorized_scope,
                corpus_snapshot_id, baseline_revision, fixture_version, candidate_fingerprint,
                candidate_config, diff, evidence_refs, citations, trial_ref, trial_result,
                explanation, expected_effect, proposal_fingerprint, status
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending_review')
            """,
            (
                proposal.proposal_ref, proposal.proposal_revision, proposal.run_ref,
                proposal.integration_ref, scope, proposal.corpus_snapshot_id,
                proposal.baseline_revision, proposal.fixture_version, proposal.candidate_fingerprint,
                Jsonb(candidate.model_dump(mode="json")),
                Jsonb([item.model_dump(mode="json") for item in proposal.diff]),
                Jsonb(list(proposal.evidence_refs)),
                Jsonb(citations_json),
                trial.trial_ref,
                Jsonb(trial.model_dump(mode="json", exclude_none=True)),
                proposal.explanation,
                proposal.expected_effect,
                proposal_fp,
            ),
        )
        return ReviewSubmissionResult(
            status="candidate_ready_for_review",
            proposal_ref=proposal.proposal_ref,
            proposal_revision=proposal.proposal_revision,
            proposal_fingerprint=proposal_fp,
            run_ref=proposal.run_ref,
            integration_ref=proposal.integration_ref,
            authorized_scope=scope,
            baseline_revision=proposal.baseline_revision,
            candidate_fingerprint=proposal.candidate_fingerprint,
            trial_ref=trial.trial_ref,
            reused=False,
        )


def _approval_from_row(row: dict[str, Any], *, proposal_status: str, run_status: str, reused: bool) -> ApprovalRecord:
    return ApprovalRecord(
        approval_ref=row["approval_ref"],
        proposal_ref=row["proposal_ref"],
        proposal_revision=int(row["proposal_revision"]),
        proposal_fingerprint=row["proposal_fingerprint"],
        candidate_fingerprint=row["candidate_fingerprint"],
        baseline_revision=row["baseline_revision"],
        integration_ref=row["integration_ref"],
        authorized_scope=row["authorized_scope"],
        decision=row["decision"],
        operator_id=row["operator_id"],
        reason=row["reason"],
        decided_at=row["decided_at"],
        proposal_status=proposal_status,
        run_status=run_status,
        reused=reused,
    )


def _build_review_view(
    prop_row: dict[str, Any],
    run_row: dict[str, Any],
    int_row: dict[str, Any],
    approval_row: dict[str, Any] | None,
    op_row: dict[str, Any] | None,
    verif_row: dict[str, Any] | None,
) -> ReviewProposalView:
    trial = TrialResult.model_validate(prop_row["trial_result"])
    approval = (
        _approval_from_row(approval_row, proposal_status=prop_row["status"], run_status=run_row["status"], reused=False)
        if approval_row is not None else None
    )
    latest_op = (
        OperationSummary(
            operation_id=op_row["operation_id"],
            status=op_row["status"],
            error_code=op_row["error_code"],
            previous_revision=op_row["previous_revision"],
            applied_revision=op_row["applied_revision"],
            restored_revision=op_row["restored_revision"],
            restore_status=op_row["restore_status"],
            applied_at=op_row["applied_at"],
            completed_at=op_row["completed_at"],
            verification_deadline=op_row["verification_deadline"],
            verification_http_limit=op_row["verification_http_limit"],
            verification_requests=op_row["verification_requests"] if op_row["verification_http_limit"] is not None else None,
        )
        if op_row is not None else None
    )
    verification = (
        VerificationRecord(
            verification_ref=verif_row["verification_ref"],
            operation_id=verif_row["operation_id"],
            verified_revision=verif_row["verified_revision"],
            fixture_version=verif_row["fixture_version"],
            passed=bool(verif_row["passed"]),
            http_attempts=int(verif_row["http_attempts"]),
            restore_outcome=verif_row["restore_outcome"],
            restored_revision=verif_row["restored_revision"],
            checks=verif_row["checks"],
            verified_at=verif_row["verified_at"],
        )
        if verif_row is not None else None
    )
    return ReviewProposalView(
        proposal_ref=prop_row["proposal_ref"],
        proposal_revision=int(prop_row["proposal_revision"]),
        proposal_fingerprint=prop_row["proposal_fingerprint"],
        run_ref=prop_row["run_ref"],
        integration_ref=prop_row["integration_ref"],
        authorized_scope=prop_row["authorized_scope"],
        status=prop_row["status"],
        run_status=run_row["status"],
        terminal_reason=run_row["terminal_reason"],
        fixture=int_row["fixture"],
        fixture_version=prop_row["fixture_version"],
        required_api_version=run_row["required_api_version"],
        expected_event=run_row["expected_event"],
        baseline_revision=prop_row["baseline_revision"],
        current_config_revision=int_row["config_revision"],
        baseline_matches_current=(prop_row["baseline_revision"] == int_row["config_revision"]),
        candidate_fingerprint=prop_row["candidate_fingerprint"],
        diff=tuple(AppliedChange.model_validate(item) for item in prop_row["diff"]),
        explanation=prop_row["explanation"],
        expected_effect=prop_row["expected_effect"],
        evidence_refs=tuple(prop_row["evidence_refs"]),
        citations=[Evidence.model_validate(item) for item in prop_row["citations"]],
        trial_ref=prop_row["trial_ref"],
        trial_summary={
            "outcome": trial.outcome,
            "reproduced": trial.reproduced,
            "http_attempts": trial.http_attempts,
            "baseline_passed": trial.baseline.passed if trial.baseline is not None else None,
            "candidate_passed": trial.candidate.passed if trial.candidate is not None else None,
            "healthy_regression_passed": (
                trial.healthy_regression.passed if trial.healthy_regression is not None else None
            ),
        },
        approval=approval,
        latest_operation=latest_op,
        verification=verification,
    )


def get_proposal_for_review(
    proposal_ref: str,
    *,
    proposal_revision: int = 1,
    credential: SecretStr,
    settings: OperatorAuthSettings,
) -> ReviewProposalView:
    principal = authenticate_operator(credential, settings)
    with (
        execution_connection(
            settings.database_url, read_only=True, trusted_hosts=settings.postgres_trusted_hosts,
        ) as conn,
        conn.transaction(),
    ):
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        return read_proposal_for_review(conn, proposal_ref, proposal_revision, principal)


def _read_proposal_bundle(
    conn: psycopg.Connection[DictRow], proposal_ref: str, proposal_revision: int, principal: OperatorPrincipal,
    *, run_row: DictRow | None = None,
) -> tuple[ReviewProposalView, dict[str, Any] | None]:
    prop_row = conn.execute(
        "SELECT * FROM app.proposals WHERE proposal_ref = %s AND proposal_revision = %s",
        (proposal_ref, proposal_revision),
    ).fetchone()
    if prop_row is None or (run_row is not None and run_row["run_ref"] != prop_row["run_ref"]):
        raise ExecutionError("NOT_FOUND")
    if prop_row["authorized_scope"] not in principal.allowed_scopes:
        raise ExecutionError("NOT_AUTHORIZED")
    if run_row is None:
        run_row = conn.execute("SELECT * FROM app.runs WHERE run_ref = %s", (prop_row["run_ref"],)).fetchone()
    int_row = conn.execute(
        "SELECT * FROM app.integrations WHERE integration_ref = %s", (prop_row["integration_ref"],),
    ).fetchone()
    assert run_row is not None and int_row is not None
    approval_row = conn.execute(
        "SELECT * FROM app.approvals WHERE proposal_ref = %s AND proposal_revision = %s",
        (proposal_ref, proposal_revision),
    ).fetchone()
    op_row = conn.execute(
        """
        SELECT * FROM app.operations
        WHERE proposal_ref = %s AND proposal_revision = %s
        ORDER BY created_at DESC LIMIT 1
        """,
        (proposal_ref, proposal_revision),
    ).fetchone()
    verif_row = (
        conn.execute(
            "SELECT * FROM app.verification_results WHERE operation_id = %s",
            (op_row["operation_id"],),
        ).fetchone()
        if op_row is not None else None
    )
    return _build_review_view(prop_row, run_row, int_row, approval_row, op_row, verif_row), op_row


def read_proposal_for_review(
    conn: psycopg.Connection[DictRow], proposal_ref: str, proposal_revision: int, principal: OperatorPrincipal,
    *, run_row: DictRow | None = None,
) -> ReviewProposalView:
    view, _ = _read_proposal_bundle(conn, proposal_ref, proposal_revision, principal, run_row=run_row)
    return view


def read_proposal_with_operation(
    conn: psycopg.Connection[DictRow], proposal_ref: str, proposal_revision: int, principal: OperatorPrincipal,
    *, run_row: DictRow | None = None,
) -> tuple[ReviewProposalView, dict[str, Any] | None]:
    return _read_proposal_bundle(conn, proposal_ref, proposal_revision, principal, run_row=run_row)


def list_review_proposals(
    *,
    credential: SecretStr,
    settings: OperatorAuthSettings,
    status: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    principal = authenticate_operator(credential, settings)
    bounded_limit = max(1, min(limit, 50))
    query = """
        SELECT p.proposal_ref, p.proposal_revision, p.integration_ref, p.authorized_scope,
               p.status, p.baseline_revision, p.candidate_fingerprint, p.diff, p.created_at,
               i.config_revision AS current_config_revision
        FROM app.proposals AS p
        JOIN app.integrations AS i USING (integration_ref)
        WHERE p.authorized_scope = ANY(%(scopes)s)
    """
    if status is not None:
        query += " AND p.status = %(status)s"
    query += " ORDER BY p.created_at DESC LIMIT %(limit)s"
    with execution_connection(
        settings.database_url, read_only=True, trusted_hosts=settings.postgres_trusted_hosts,
    ) as conn:
        rows = conn.execute(
            query,  # type: ignore[arg-type]
            {"scopes": list(principal.allowed_scopes), "status": status, "limit": bounded_limit},
        ).fetchall()
    return [
        {
            "proposal_ref": row["proposal_ref"],
            "proposal_revision": int(row["proposal_revision"]),
            "integration_ref": row["integration_ref"],
            "authorized_scope": row["authorized_scope"],
            "status": row["status"],
            "baseline_revision": row["baseline_revision"],
            "current_config_revision": row["current_config_revision"],
            "baseline_matches_current": row["baseline_revision"] == row["current_config_revision"],
            "candidate_fingerprint": row["candidate_fingerprint"],
            "diff": row["diff"],
            "created_at": row["created_at"].isoformat(),
        }
        for row in rows
    ]


def _insert_approval_row(
    conn: psycopg.Connection[DictRow],
    prop_row: dict[str, Any],
    *,
    decision: Decision,
    operator_id: str,
    reason: str | None,
) -> tuple[str, datetime]:
    approval_ref = f"approval-{uuid4().hex}"
    inserted = conn.execute(
        """
        INSERT INTO app.approvals (
            approval_ref, proposal_ref, proposal_revision, proposal_fingerprint,
            candidate_fingerprint, baseline_revision, integration_ref, authorized_scope,
            decision, operator_id, reason
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING decided_at
        """,
        (
            approval_ref, prop_row["proposal_ref"], int(prop_row["proposal_revision"]),
            prop_row["proposal_fingerprint"], prop_row["candidate_fingerprint"],
            prop_row["baseline_revision"], prop_row["integration_ref"],
            prop_row["authorized_scope"], decision, operator_id, reason,
        ),
    ).fetchone()
    assert inserted is not None
    return approval_ref, inserted["decided_at"]


def record_proposal_decision(
    proposal_ref: str,
    decision: Decision,
    *,
    proposal_revision: int = 1,
    credential: SecretStr,
    settings: OperatorAuthSettings,
    reason: str | None = None,
    expected_run_ref: str | None = None,
    request_connection: psycopg.Connection[DictRow] | None = None,
) -> ApprovalRecord:
    """Record authenticated operator approval or rejection for an exact proposal revision."""
    principal = authenticate_operator(credential, settings)
    cleaned_reason = reason.strip() if reason is not None and reason.strip() else None

    error_to_raise: str | None = None
    database = (
        execution_connection(settings.database_url, trusted_hosts=settings.postgres_trusted_hosts)
        if request_connection is None else nullcontext(request_connection)
    )
    with database as conn, conn.transaction():
        prop_row = conn.execute(
            "SELECT * FROM app.proposals WHERE proposal_ref = %s AND proposal_revision = %s FOR UPDATE",
            (proposal_ref, proposal_revision),
        ).fetchone()
        if expected_run_ref is not None and (prop_row is None or prop_row["run_ref"] != expected_run_ref):
            raise ExecutionError("STALE_REVIEW")
        if prop_row is None:
            raise ExecutionError("NOT_FOUND")
        if prop_row["authorized_scope"] not in principal.allowed_scopes:
            raise ExecutionError("NOT_AUTHORIZED")
        run_row = conn.execute("SELECT * FROM app.runs WHERE run_ref = %s FOR UPDATE", (prop_row["run_ref"],)).fetchone()
        int_row = conn.execute(
            "SELECT * FROM app.integrations WHERE integration_ref = %s FOR UPDATE", (prop_row["integration_ref"],),
        ).fetchone()
        assert run_row is not None and int_row is not None
        if expected_run_ref is not None:
            if run_row["authorized_scope"] not in principal.allowed_scopes:
                raise ExecutionError("NOT_AUTHORIZED")
            if int_row["authorized_scope"] != run_row["authorized_scope"]:
                raise ExecutionError("STALE_REVIEW")
            current = review_candidate(InvestigationReport.model_validate(run_row["report"]))
            if current is None or (current.proposal_ref, current.proposal_revision) != (proposal_ref, proposal_revision):
                raise ExecutionError("STALE_REVIEW")

        durable = conn.execute(
            "SELECT 1 FROM app.investigation_threads WHERE run_ref = %s", (prop_row["run_ref"],),
        ).fetchone() is not None

        existing = conn.execute(
            "SELECT * FROM app.approvals WHERE proposal_ref = %s AND proposal_revision = %s FOR UPDATE",
            (proposal_ref, proposal_revision),
        ).fetchone()
        if existing is not None:
            if existing["decision"] == decision and (
                not durable or (existing["operator_id"] == principal.operator_id and existing["reason"] == cleaned_reason)
            ):
                return _approval_from_row(
                    existing, proposal_status=prop_row["status"], run_status=run_row["status"], reused=True,
                )
            raise ExecutionError("PROPOSAL_ALREADY_DECIDED")

        if durable and run_row["status"] != "candidate_ready_for_review":
            raise ExecutionError("STALE_REVIEW")

        if proposal_fingerprint_from_row(prop_row) != prop_row["proposal_fingerprint"]:
            raise ExecutionError("PROPOSAL_FINGERPRINT_MISMATCH")

        if decision == "rejected":
            if prop_row["status"] not in ("pending_review", "stale"):
                raise ExecutionError("PROPOSAL_ALREADY_DECIDED")
            approval_ref, decided_at = _insert_approval_row(
                conn, prop_row, decision="rejected", operator_id=principal.operator_id, reason=cleaned_reason,
            )
            conn.execute(
                "UPDATE app.proposals SET status = 'rejected', updated_at = clock_timestamp() "
                "WHERE proposal_ref = %s AND proposal_revision = %s",
                (proposal_ref, proposal_revision),
            )
            conn.execute(
                "UPDATE app.runs SET status = 'diagnosed', terminal_reason = 'proposal_rejected', "
                "summary = %s, report_version = report_version + CASE WHEN %s THEN 0 ELSE 1 END, "
                "updated_at = clock_timestamp() WHERE run_ref = %s",
                (prop_row["explanation"], durable, prop_row["run_ref"]),
            )
            if durable:
                queue_review_resume(conn, prop_row["run_ref"], approval_ref, approved=False)
            return ApprovalRecord(
                approval_ref=approval_ref, proposal_ref=proposal_ref, proposal_revision=proposal_revision,
                proposal_fingerprint=prop_row["proposal_fingerprint"],
                candidate_fingerprint=prop_row["candidate_fingerprint"],
                baseline_revision=prop_row["baseline_revision"], integration_ref=prop_row["integration_ref"],
                authorized_scope=prop_row["authorized_scope"], decision="rejected",
                operator_id=principal.operator_id, reason=cleaned_reason, decided_at=decided_at,
                proposal_status="rejected", run_status="queued" if durable else "diagnosed", reused=False,
            )

        if prop_row["status"] == "rejected":
            raise ExecutionError("PROPOSAL_REJECTED")
        if prop_row["status"] == "stale" or int_row["config_revision"] != prop_row["baseline_revision"]:
            if prop_row["status"] == "pending_review":
                conn.execute(
                    "UPDATE app.proposals SET status = 'stale', updated_at = clock_timestamp() "
                    "WHERE proposal_ref = %s AND proposal_revision = %s",
                    (proposal_ref, proposal_revision),
                )
            error_to_raise = "STALE_BASELINE"
        elif prop_row["status"] != "pending_review":
            raise ExecutionError("INVALID_PROPOSAL_STATE")
        else:
            saved = _saved_from_row(int_row)
            diff = [AppliedChange.model_validate(item) for item in prop_row["diff"]]
            try:
                candidate = reconstruct_candidate_from_diff(
                    diff, saved, required_version=int_row["required_api_version"],
                    intended_event=run_row["expected_event"],
                )
            except ProposalRejected as err:
                error_to_raise = str(err)
            else:
                if config_fingerprint(candidate.model_dump(mode="json")) != prop_row["candidate_fingerprint"]:
                    error_to_raise = "CANDIDATE_FINGERPRINT_MISMATCH"
                else:
                    approval_ref, decided_at = _insert_approval_row(
                        conn, prop_row, decision="approved",
                        operator_id=principal.operator_id, reason=cleaned_reason,
                    )
                    conn.execute(
                        "UPDATE app.proposals SET status = 'approved', updated_at = clock_timestamp() "
                        "WHERE proposal_ref = %s AND proposal_revision = %s",
                        (proposal_ref, proposal_revision),
                    )
                    if durable:
                        queue_review_resume(conn, prop_row["run_ref"], approval_ref, approved=True)
                    return ApprovalRecord(
                        approval_ref=approval_ref, proposal_ref=proposal_ref, proposal_revision=proposal_revision,
                        proposal_fingerprint=prop_row["proposal_fingerprint"],
                        candidate_fingerprint=prop_row["candidate_fingerprint"],
                        baseline_revision=prop_row["baseline_revision"],
                        integration_ref=prop_row["integration_ref"],
                        authorized_scope=prop_row["authorized_scope"], decision="approved",
                        operator_id=principal.operator_id, reason=cleaned_reason, decided_at=decided_at,
                        proposal_status="approved", run_status="queued" if durable else run_row["status"], reused=False,
                    )
    assert error_to_raise is not None
    raise ExecutionError(error_to_raise)


def verify_saved_integration(
    saved: SavedIntegration,
    applied_config: EventSyncConfig,
    expected_event: EventType | None,
    required_version: str,
    settings: OperatorAuthSettings,
    *, limits: VerificationLimits | None = None,
) -> VerificationOutcome:
    """Verify the saved integration configuration over loopback HTTP without touching the DB."""
    limits = limits or VerificationLimits(
        max_lab_http_requests=settings.max_lab_http_requests,
        max_active_seconds=settings.max_active_seconds,
        request_timeout_seconds=settings.probe_request_timeout_seconds,
    )
    primary_checks: RunChecks | None = None
    regression_checks: RunChecks | None = None
    failure_reason: str | None = None
    try:
        if applied_config.pagination.api_version != required_version:
            failure_reason = "REQUIRED_VERSION_MISMATCH"
        elif saved.fixture == "events" and expected_event is not None and applied_config.event_type != expected_event:
            failure_reason = "EVENT_INTENT_MISMATCH"
        else:
            primary_checks = verify_run(saved, applied_config, expected_event, required_version, limits)
            if not primary_checks.passed:
                failure_reason = "SAVED_CHECKS_FAILED"
            else:
                regression_checks = verify_run(
                    saved, applied_config, expected_event, required_version, limits, healthy_regression=True,
                )
                if not regression_checks.passed:
                    failure_reason = "REGRESSION_CHECKS_FAILED"
    except ProbeFailure as error:
        failure_reason = "DEADLINE_EXHAUSTED" if error.args == ("deadline_exhausted",) else "BUDGET_EXHAUSTED"
    except OSError:
        failure_reason = "LAB_UNAVAILABLE"

    passed = (
        failure_reason is None
        and primary_checks is not None
        and primary_checks.passed
        and regression_checks is not None
        and regression_checks.passed
    )
    checks_payload = {
        "saved": (primary_checks.model_dump(mode="json") | {"passed": primary_checks.passed})
        if primary_checks is not None else None,
        "healthy_regression": (
            regression_checks.model_dump(mode="json") | {"passed": regression_checks.passed}
        ) if regression_checks is not None else None,
        "failure_reason": failure_reason,
    }
    return VerificationOutcome(
        passed=passed, http_attempts=limits.trial_http_attempts,
        checks=checks_payload, failure_reason=failure_reason,
    )


def _validate_apply_preconditions(
    prop_row: dict[str, Any],
    run_row: dict[str, Any],
    int_row: dict[str, Any],
    approval_row: dict[str, Any] | None,
    principal: OperatorPrincipal,
    *,
    expected_baseline_revision: str | None,
    expected_candidate_fingerprint: str | None,
) -> tuple[EventSyncConfig | None, str | None]:
    if (
        int_row["authorized_scope"] not in principal.allowed_scopes
        or prop_row["authorized_scope"] != int_row["authorized_scope"]
        or run_row["authorized_scope"] != int_row["authorized_scope"]
    ):
        return None, "NOT_AUTHORIZED"
    if proposal_fingerprint_from_row(prop_row) != prop_row["proposal_fingerprint"]:
        return None, "PROPOSAL_FINGERPRINT_MISMATCH"
    if prop_row["fixture_version"] != int_row["fixture_version"]:
        return None, "FIXTURE_MISMATCH"
    if prop_row["status"] == "rejected" or (approval_row is not None and approval_row["decision"] == "rejected"):
        return None, "PROPOSAL_REJECTED"
    if approval_row is None or approval_row["decision"] != "approved":
        return None, "APPROVAL_REQUIRED"
    if approval_row["authorized_scope"] != int_row["authorized_scope"]:
        return None, "NOT_AUTHORIZED"
    if (
        approval_row["proposal_fingerprint"] != prop_row["proposal_fingerprint"]
        or approval_row["candidate_fingerprint"] != prop_row["candidate_fingerprint"]
        or approval_row["baseline_revision"] != prop_row["baseline_revision"]
        or approval_row["integration_ref"] != int_row["integration_ref"]
    ):
        return None, "APPROVAL_PROPOSAL_MISMATCH"
    if expected_baseline_revision is not None and expected_baseline_revision != prop_row["baseline_revision"]:
        return None, "STALE_BASELINE"
    if (
        expected_candidate_fingerprint is not None
        and expected_candidate_fingerprint != prop_row["candidate_fingerprint"]
    ):
        return None, "CANDIDATE_FINGERPRINT_MISMATCH"
    if prop_row["status"] == "stale" or int_row["config_revision"] != prop_row["baseline_revision"]:
        return None, "STALE_BASELINE"
    if prop_row["status"] != "approved":
        return None, "INVALID_PROPOSAL_STATE"
    trial_data = prop_row["trial_result"]
    if trial_data.get("outcome") != "passed" or trial_data.get("candidate_fingerprint") != prop_row["candidate_fingerprint"]:
        return None, "TRIAL_NOT_PASSED"
    if int_row["expected_event"] is not None and run_row["expected_event"] != int_row["expected_event"]:
        return None, "EVENT_INTENT_MISMATCH"

    saved = _saved_from_row(int_row)
    diff = [AppliedChange.model_validate(item) for item in prop_row["diff"]]
    try:
        candidate = reconstruct_candidate_from_diff(
            diff, saved, required_version=int_row["required_api_version"], intended_event=run_row["expected_event"],
        )
    except ProposalRejected as err:
        return None, str(err)
    if (
        config_fingerprint(candidate.model_dump(mode="json")) != prop_row["candidate_fingerprint"]
        or candidate.model_dump(mode="json") != prop_row["candidate_config"]
    ):
        return None, "CANDIDATE_FINGERPRINT_MISMATCH"
    return candidate, None


def _replayed_outcome(op_row: dict[str, Any], *, applied_now: bool = False) -> ApplyOutcome | None:
    if op_row["final_result"] is not None and op_row["status"] in TERMINAL_OPERATION_STATUSES:
        stored = ApplyOutcome.model_validate(op_row["final_result"])
        return stored.model_copy(update={"replayed": True, "applied_now": applied_now, "verified_now": False})
    return None


def _persist_operation_intent_tx(
    settings: OperatorAuthSettings,
    principal: OperatorPrincipal,
    op_id: str,
    proposal_ref: str,
    proposal_revision: int,
    integration_ref: str | None,
    expected_baseline_revision: str | None,
    expected_candidate_fingerprint: str | None,
    worker_claim_id: UUID | None,
) -> tuple[str, str, str, ApplyOutcome | None]:
    with execution_connection(settings.database_url, trusted_hosts=settings.postgres_trusted_hosts) as conn, conn.transaction():
        def require_worker_claim(run_ref: str) -> None:
            if conn.execute(
                "SELECT 1 FROM app.investigation_threads WHERE run_ref = %s", (run_ref,),
            ).fetchone() is not None and conn.execute(
                """
                SELECT 1 FROM app.jobs j JOIN app.approvals a USING (approval_ref)
                WHERE j.run_ref = %s AND j.operation_id = %s AND j.claim_id = %s AND j.status = 'claimed'
                  AND a.proposal_ref = %s AND a.proposal_revision = %s AND a.decision = 'approved'
                """,
                (run_ref, op_id, worker_claim_id, proposal_ref, proposal_revision),
            ).fetchone() is None:
                raise ExecutionError("WORKER_APPLY_REQUIRED")

        existing_op = conn.execute(
            "SELECT * FROM app.operations WHERE operation_id = %s FOR UPDATE", (op_id,),
        ).fetchone()
        if existing_op is not None:
            if existing_op["authorized_scope"] not in principal.allowed_scopes:
                raise ExecutionError("NOT_AUTHORIZED")
            req_fp = compute_request_fingerprint(
                integration_ref=integration_ref or existing_op["integration_ref"],
                proposal_ref=proposal_ref, proposal_revision=proposal_revision,
                authorized_scope=existing_op["authorized_scope"],
                expected_baseline_revision=expected_baseline_revision,
                expected_candidate_fingerprint=expected_candidate_fingerprint,
            )
            if req_fp != existing_op["request_fingerprint"]:
                raise ExecutionError("OPERATION_CONFLICT")
            replayed = _replayed_outcome(existing_op)
            if replayed is not None:
                return existing_op["status"], existing_op["integration_ref"], existing_op["authorized_scope"], replayed
            require_worker_claim(existing_op["run_ref"])
            return existing_op["status"], existing_op["integration_ref"], existing_op["authorized_scope"], None

        prop_row = conn.execute(
            "SELECT * FROM app.proposals WHERE proposal_ref = %s AND proposal_revision = %s",
            (proposal_ref, proposal_revision),
        ).fetchone()
        if prop_row is None:
            raise ExecutionError("NOT_FOUND")
        if prop_row["authorized_scope"] not in principal.allowed_scopes:
            raise ExecutionError("NOT_AUTHORIZED")
        require_worker_claim(prop_row["run_ref"])
        if integration_ref is not None and integration_ref != prop_row["integration_ref"]:
            raise ExecutionError("INTEGRATION_MISMATCH")
        int_row = conn.execute(
            "SELECT integration_ref, authorized_scope FROM app.integrations WHERE integration_ref = %s",
            (prop_row["integration_ref"],),
        ).fetchone()
        if int_row is None:
            raise ExecutionError("NOT_FOUND")
        if int_row["authorized_scope"] not in principal.allowed_scopes:
            raise ExecutionError("NOT_AUTHORIZED")
        req_fp = compute_request_fingerprint(
            integration_ref=int_row["integration_ref"], proposal_ref=proposal_ref,
            proposal_revision=proposal_revision, authorized_scope=int_row["authorized_scope"],
            expected_baseline_revision=expected_baseline_revision,
            expected_candidate_fingerprint=expected_candidate_fingerprint,
        )
        conn.execute(
            """
            INSERT INTO app.operations (
                operation_id, integration_ref, run_ref, proposal_ref, proposal_revision,
                authorized_scope, operator_id, request_fingerprint, status
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'pending')
            """,
            (
                op_id, int_row["integration_ref"], prop_row["run_ref"], proposal_ref,
                proposal_revision, int_row["authorized_scope"], principal.operator_id, req_fp,
            ),
        )
        return "pending", int_row["integration_ref"], int_row["authorized_scope"], None


def _apply_approved_config_tx(
    settings: OperatorAuthSettings,
    principal: OperatorPrincipal,
    op_id: str,
    proposal_ref: str,
    proposal_revision: int,
    target_integration_ref: str,
    target_scope: str,
    expected_baseline_revision: str | None,
    expected_candidate_fingerprint: str | None,
) -> tuple[bool, ApplyOutcome | None]:
    with execution_connection(settings.database_url, trusted_hosts=settings.postgres_trusted_hosts) as conn, conn.transaction():
        op_row = conn.execute("SELECT * FROM app.operations WHERE operation_id = %s FOR UPDATE", (op_id,)).fetchone()
        assert op_row is not None
        replayed = _replayed_outcome(op_row)
        if replayed is not None:
            return False, replayed
        if op_row["status"] != "pending":
            return False, None

        prop_row = conn.execute(
            "SELECT * FROM app.proposals WHERE proposal_ref = %s AND proposal_revision = %s FOR UPDATE",
            (proposal_ref, proposal_revision),
        ).fetchone()
        assert prop_row is not None
        run_row = conn.execute("SELECT * FROM app.runs WHERE run_ref = %s FOR UPDATE", (prop_row["run_ref"],)).fetchone()
        int_row = conn.execute(
            "SELECT * FROM app.integrations WHERE integration_ref = %s FOR UPDATE", (target_integration_ref,),
        ).fetchone()
        approval_row = conn.execute(
            "SELECT * FROM app.approvals WHERE proposal_ref = %s AND proposal_revision = %s FOR UPDATE",
            (proposal_ref, proposal_revision),
        ).fetchone()
        assert run_row is not None and int_row is not None

        candidate, error_code = _validate_apply_preconditions(
            prop_row, run_row, int_row, approval_row, principal,
            expected_baseline_revision=expected_baseline_revision,
            expected_candidate_fingerprint=expected_candidate_fingerprint,
        )
        if error_code is not None or candidate is None:
            assert error_code is not None
            if error_code in STALE_ERROR_CODES and prop_row["status"] in ("pending_review", "approved"):
                conn.execute(
                    "UPDATE app.proposals SET status = 'stale', updated_at = clock_timestamp() "
                    "WHERE proposal_ref = %s AND proposal_revision = %s",
                    (proposal_ref, proposal_revision),
                )
            rejected = ApplyOutcome(
                status="apply_rejected", operation_id=op_id, operation_status="apply_rejected",
                proposal_ref=proposal_ref, proposal_revision=proposal_revision,
                proposal_fingerprint=prop_row["proposal_fingerprint"], run_ref=prop_row["run_ref"],
                integration_ref=target_integration_ref, authorized_scope=target_scope,
                baseline_revision=prop_row["baseline_revision"],
                candidate_fingerprint=prop_row["candidate_fingerprint"],
                replayed=False, applied_now=False, verified_now=False, error_code=error_code,
            )
            conn.execute(
                "UPDATE app.operations SET status = 'apply_rejected', error_code = %s, "
                "final_result = %s, completed_at = clock_timestamp() WHERE operation_id = %s",
                (error_code, Jsonb(rejected.model_dump(mode="json")), op_id),
            )
            return False, rejected

        prev_seq = int(int_row["config_seq"])
        prev_rev = int_row["config_revision"]
        prev_cfg = int_row["config"]
        new_seq = prev_seq + 1
        new_rev = compute_revision(
            int_row["integration_ref"], int_row["fixture_version"], int(int_row["seed"]), candidate, seq=new_seq,
        )
        new_cfg = candidate.model_dump(mode="json")
        updated = conn.execute(
            """
            UPDATE app.integrations
            SET config = %s, config_seq = %s, config_revision = %s, updated_at = clock_timestamp()
            WHERE integration_ref = %s AND config_revision = %s
            RETURNING config_seq, config_revision
            """,
            (Jsonb(new_cfg), new_seq, new_rev, int_row["integration_ref"], prev_rev),
        ).fetchone()
        if updated is None:
            raise ExecutionError("STALE_BASELINE")
        conn.execute(
            """
            INSERT INTO app.integration_revisions
            (integration_ref, config_seq, config_revision, fixture_version, config, source_operation_id)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (int_row["integration_ref"], new_seq, new_rev, int_row["fixture_version"], Jsonb(new_cfg), op_id),
        )
        conn.execute(
            "UPDATE app.proposals SET status = 'applied', updated_at = clock_timestamp() "
            "WHERE proposal_ref = %s AND proposal_revision = %s",
            (proposal_ref, proposal_revision),
        )
        conn.execute("UPDATE app.runs SET status = 'applying', updated_at = clock_timestamp() WHERE run_ref = %s", (prop_row["run_ref"],))
        apply_result = {
            "previous_seq": prev_seq, "previous_revision": prev_rev,
            "applied_seq": new_seq, "applied_revision": new_rev,
            "candidate_fingerprint": prop_row["candidate_fingerprint"],
        }
        conn.execute(
            """
            UPDATE app.operations
            SET status = 'applied_pending_verification', previous_seq = %s, previous_revision = %s,
                previous_config = %s, applied_seq = %s, applied_revision = %s, applied_config = %s,
                apply_result = %s, applied_at = clock_timestamp()
            WHERE operation_id = %s
            """,
            (prev_seq, prev_rev, Jsonb(prev_cfg), new_seq, new_rev, Jsonb(new_cfg), Jsonb(apply_result), op_id),
        )
        return True, None


def _record_verification_and_restore_tx(
    settings: OperatorAuthSettings,
    op_id: str,
    verification: VerificationOutcome,
    *,
    applied_now: bool,
) -> ApplyOutcome:
    with execution_connection(settings.database_url, trusted_hosts=settings.postgres_trusted_hosts) as conn, conn.transaction():
        op_row = conn.execute("SELECT * FROM app.operations WHERE operation_id = %s FOR UPDATE", (op_id,)).fetchone()
        assert op_row is not None
        replayed = _replayed_outcome(op_row, applied_now=applied_now)
        if replayed is not None:
            return replayed

        prop_row = conn.execute(
            "SELECT * FROM app.proposals WHERE proposal_ref = %s AND proposal_revision = %s FOR UPDATE",
            (op_row["proposal_ref"], op_row["proposal_revision"]),
        ).fetchone()
        run_row = conn.execute("SELECT * FROM app.runs WHERE run_ref = %s FOR UPDATE", (op_row["run_ref"],)).fetchone()
        int_row = conn.execute(
            "SELECT * FROM app.integrations WHERE integration_ref = %s FOR UPDATE", (op_row["integration_ref"],),
        ).fetchone()
        assert prop_row is not None and run_row is not None and int_row is not None

        applied_revision = op_row["applied_revision"]
        previous_revision = op_row["previous_revision"]
        still_current = (int_row["config_revision"] == applied_revision)

        restored_seq: int | None = None
        restored_revision: str | None = None
        restore_outcome: RestoreOutcome
        effective_passed = verification.passed
        checks_payload = dict(verification.checks)

        if verification.passed and still_current:
            restore_outcome = "not_needed"
            op_final_status = "verified_resolved"
            run_status = "resolved_verified"
            run_terminal_reason = "resolved_verified"
            resolved_revision: str | None = applied_revision
            proposal_status = "verified"
            outcome_status: ApplyStatus = "resolved_verified"
            final_error_code: str | None = None
            run_summary = "The approved configuration change was applied and verified on the saved lab integration."
        elif verification.passed and not still_current:
            effective_passed = False
            final_error_code = "SAVED_REVISION_CHANGED"
            checks_payload["failure_reason"] = final_error_code
            restore_outcome = "needs_operator_attention"
            op_final_status = "verification_failed_needs_attention"
            run_status = "unresolved"
            run_terminal_reason = "saved_revision_changed_during_verification"
            resolved_revision = None
            proposal_status = "failed_verification"
            outcome_status = "unresolved"
            run_summary = (
                "Verification finished after another configuration change landed; "
                "operator attention is required before publishing resolution."
            )
        else:
            final_error_code = verification.failure_reason or "VERIFICATION_FAILED"
            prev_cfg_model = EventSyncConfig.model_validate(op_row["previous_config"])
            candidate_restore_seq = int(int_row["config_seq"]) + 1
            candidate_restore_rev = compute_revision(
                int_row["integration_ref"], int_row["fixture_version"], int(int_row["seed"]),
                prev_cfg_model, seq=candidate_restore_seq,
            )
            cas_row = conn.execute(
                """
                UPDATE app.integrations
                SET config = %s, config_seq = config_seq + 1, config_revision = %s, updated_at = clock_timestamp()
                WHERE integration_ref = %s AND config_revision = %s
                RETURNING config_seq, config_revision
                """,
                (Jsonb(op_row["previous_config"]), candidate_restore_rev, int_row["integration_ref"], applied_revision),
            ).fetchone()
            if cas_row is not None:
                restored_seq = int(cas_row["config_seq"])
                restored_revision = cas_row["config_revision"]
                conn.execute(
                    """
                    INSERT INTO app.integration_revisions
                    (integration_ref, config_seq, config_revision, fixture_version, config, source_operation_id)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (
                        int_row["integration_ref"], restored_seq, restored_revision,
                        int_row["fixture_version"], Jsonb(op_row["previous_config"]), op_id,
                    ),
                )
                restore_outcome = "restored"
                op_final_status = "verification_failed_restored"
                run_terminal_reason = "verification_failed_restored"
                run_summary = (
                    "Post-application verification failed; the previous configuration was restored as a new revision."
                )
            else:
                restore_outcome = "needs_operator_attention"
                op_final_status = "verification_failed_needs_attention"
                run_terminal_reason = "verification_failed_needs_attention"
                run_summary = (
                    "Post-application verification failed and the saved configuration "
                    "changed before restore; operator attention is required."
                )
            run_status = "unresolved"
            resolved_revision = None
            proposal_status = "failed_verification"
            outcome_status = "unresolved"

        verification_ref = f"verify-{uuid4().hex}"
        conn.execute(
            """
            INSERT INTO app.verification_results (
                verification_ref, operation_id, run_ref, proposal_ref, proposal_revision,
                integration_ref, verified_revision, fixture_version, passed, checks,
                http_attempts, restore_outcome, restored_revision
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                verification_ref, op_id, op_row["run_ref"], op_row["proposal_ref"],
                int(op_row["proposal_revision"]), op_row["integration_ref"],
                applied_revision, int_row["fixture_version"], effective_passed,
                Jsonb(checks_payload), verification.http_attempts, restore_outcome, restored_revision,
            ),
        )
        conn.execute(
            "UPDATE app.proposals SET status = %s, updated_at = clock_timestamp() "
            "WHERE proposal_ref = %s AND proposal_revision = %s",
            (proposal_status, op_row["proposal_ref"], op_row["proposal_revision"]),
        )
        conn.execute(
            "UPDATE app.runs SET status = %s, terminal_reason = %s, summary = %s, "
            "resolved_revision = %s, report_version = report_version + 1, updated_at = clock_timestamp() "
            "WHERE run_ref = %s",
            (run_status, run_terminal_reason, run_summary, resolved_revision, op_row["run_ref"]),
        )
        outcome = ApplyOutcome(
            status=outcome_status, operation_id=op_id, operation_status=op_final_status,
            proposal_ref=op_row["proposal_ref"], proposal_revision=int(op_row["proposal_revision"]),
            proposal_fingerprint=prop_row["proposal_fingerprint"], run_ref=op_row["run_ref"],
            integration_ref=op_row["integration_ref"], authorized_scope=op_row["authorized_scope"],
            baseline_revision=prop_row["baseline_revision"], candidate_fingerprint=prop_row["candidate_fingerprint"],
            replayed=not applied_now, applied_now=applied_now, verified_now=True,
            error_code=final_error_code, previous_revision=previous_revision, applied_revision=applied_revision,
            verified_revision=applied_revision if effective_passed else None,
            restored_revision=restored_revision, restore_outcome=restore_outcome,
            verification_ref=verification_ref, http_attempts=verification.http_attempts, checks=checks_payload,
        )
        stored_payload = outcome.model_copy(update={"replayed": False, "applied_now": False, "verified_now": False})
        conn.execute(
            """
            UPDATE app.operations
            SET status = %s, error_code = %s, restored_seq = %s, restored_revision = %s,
                restore_status = %s, final_result = %s, completed_at = clock_timestamp()
            WHERE operation_id = %s
            """,
            (
                op_final_status, final_error_code, restored_seq, restored_revision,
                restore_outcome, Jsonb(stored_payload.model_dump(mode="json")), op_id,
            ),
        )
        return outcome


def _worker_verification_limits(
    settings: OperatorAuthSettings, operation_id: str, claim_id: UUID,
) -> VerificationLimits:
    # Verification has its own allowance, pinned before the first dispatch.
    with execution_connection(settings.database_url, trusted_hosts=settings.postgres_trusted_hosts) as conn:
        budget = conn.execute(
            """
            UPDATE app.operations o SET
                verification_deadline = coalesce(o.verification_deadline, clock_timestamp() + %s * interval '1 second'),
                verification_http_limit = coalesce(o.verification_http_limit, %s),
                verification_timeout = coalesce(o.verification_timeout, %s)
            FROM app.jobs j
            WHERE o.operation_id = %s AND o.status = 'applied_pending_verification'
              AND j.operation_id = o.operation_id AND j.claim_id = %s AND j.status = 'claimed'
            RETURNING o.verification_http_limit, o.verification_timeout, o.verification_requests,
                extract(epoch FROM (o.verification_deadline - clock_timestamp())) AS remaining
            """,
            (settings.max_active_seconds, settings.max_lab_http_requests,
             settings.probe_request_timeout_seconds, operation_id, claim_id),
        ).fetchone()
        if budget is None:
            raise ExecutionError("INVALID_JOB_CLAIM")

    def reserve_request() -> None:
        with execution_connection(settings.database_url, trusted_hosts=settings.postgres_trusted_hosts) as conn:
            if conn.execute(
                """
                UPDATE app.operations o SET verification_requests = verification_requests + 1
                FROM app.jobs j
                WHERE o.operation_id = %s AND o.status = 'applied_pending_verification'
                  AND j.operation_id = o.operation_id AND j.claim_id = %s AND j.status = 'claimed'
                  AND verification_deadline > clock_timestamp() AND verification_requests < verification_http_limit
                """,
                (operation_id, claim_id),
            ).rowcount != 1:
                raise ProbeFailure("verification_allowance_unavailable")

    limits = VerificationLimits(
        max_lab_http_requests=budget["verification_http_limit"],
        max_active_seconds=float(budget["remaining"]),
        request_timeout_seconds=budget["verification_timeout"],
        reserve_request=reserve_request,
    )
    limits.lab_requests = limits.trial_http_attempts = budget["verification_requests"]
    return limits


def apply_approved_proposal(
    proposal_ref: str,
    *,
    proposal_revision: int = 1,
    operation_id: str | None = None,
    integration_ref: str | None = None,
    expected_baseline_revision: str | None = None,
    expected_candidate_fingerprint: str | None = None,
    credential: SecretStr,
    settings: OperatorAuthSettings,
    verify_fn: VerifierFn | None = None,
    worker_claim_id: UUID | None = None,
) -> ApplyOutcome:
    """Persist operation intent, atomically apply approved config, and verify over loopback HTTP."""
    principal = authenticate_operator(credential, settings)
    op_id = operation_id if operation_id is not None else f"op-{uuid4().hex}"
    if not OPERATION_ID_PATTERN.fullmatch(op_id):
        raise ExecutionError("INVALID_OPERATION_ID")

    op_status, target_integration_ref, target_scope, replayed = _persist_operation_intent_tx(
        settings, principal, op_id, proposal_ref, proposal_revision,
        integration_ref, expected_baseline_revision, expected_candidate_fingerprint, worker_claim_id,
    )
    if replayed is not None:
        return replayed

    applied_now = False
    if op_status == "pending":
        applied_now, outcome = _apply_approved_config_tx(
            settings, principal, op_id, proposal_ref, proposal_revision,
            target_integration_ref, target_scope,
            expected_baseline_revision, expected_candidate_fingerprint,
        )
        if outcome is not None:
            return outcome

    # Read operation & integration metadata in a short read-only connection, closed BEFORE HTTP checks.
    with execution_connection(
        settings.database_url, read_only=True, trusted_hosts=settings.postgres_trusted_hosts,
    ) as conn:
        op_row = conn.execute("SELECT * FROM app.operations WHERE operation_id = %s", (op_id,)).fetchone()
        assert op_row is not None
        replayed_after = _replayed_outcome(op_row, applied_now=applied_now)
        if replayed_after is not None:
            return replayed_after
        int_row = conn.execute(
            "SELECT * FROM app.integrations WHERE integration_ref = %s", (op_row["integration_ref"],),
        ).fetchone()
        run_row = conn.execute("SELECT * FROM app.runs WHERE run_ref = %s", (op_row["run_ref"],)).fetchone()
        assert int_row is not None and run_row is not None

    applied_config = EventSyncConfig.model_validate(op_row["applied_config"])
    if int_row["config_revision"] != op_row["applied_revision"]:
        verification = VerificationOutcome(
            passed=False, http_attempts=op_row["verification_requests"],
            checks={"saved": None, "healthy_regression": None, "failure_reason": "SAVED_REVISION_CHANGED"},
            failure_reason="SAVED_REVISION_CHANGED",
        )
    else:
        saved_applied = SavedIntegration(
            integration_ref=int_row["integration_ref"], fixture=int_row["fixture"],
            seed=int(int_row["seed"]), config=applied_config, revision_override=op_row["applied_revision"],
        )
        args = (saved_applied, applied_config, run_row["expected_event"], int_row["required_api_version"], settings)
        if verify_fn is not None:
            verification = verify_fn(*args)
        else:
            limits = _worker_verification_limits(settings, op_id, worker_claim_id) if worker_claim_id is not None else None
            verification = verify_saved_integration(*args, limits=limits)

    return _record_verification_and_restore_tx(settings, op_id, verification, applied_now=applied_now)
