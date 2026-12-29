"""Read console status and evidence from committed worker records."""

from typing import Any, Literal

from psycopg import Connection
from psycopg.rows import DictRow
from pydantic import BaseModel
from pydantic_core import to_jsonable_python

from api_debugger.durable_execution import (
    OperatorPrincipal, ReviewProposalView, read_proposal_for_review, read_proposal_with_operation, review_candidate,
)
from api_debugger.execution_database import ExecutionError
from api_debugger.investigation import Counters, InvestigationReport


class Artifact(BaseModel):
    id: str
    kind: Literal["citation", "observation", "trial", "verification"]
    reference: str


def authorized_run_row(
    conn: Connection[DictRow],
    run_ref: str,
    principal: OperatorPrincipal,
    *,
    lock: bool = False,
) -> DictRow:
    query = """
        SELECT r.*, t.goal, t.budget, t.remaining_active_seconds, t.question_id, t.reservations
        FROM app.runs r JOIN app.investigation_threads t USING (run_ref)
        WHERE r.run_ref = %s
    """
    row = conn.execute(query + " FOR UPDATE OF r" if lock else query, (run_ref,)).fetchone()
    if row is None:
        raise ExecutionError("NOT_FOUND")
    if row["authorized_scope"] not in principal.allowed_scopes:
        raise ExecutionError("NOT_AUTHORIZED")
    return row


def published_report(run: DictRow) -> InvestigationReport | None:
    return InvestigationReport.model_validate(run["report"]) if run["report"] else None


def recorded_usage(run: DictRow, report: InvestigationReport | None) -> Counters:
    last_usage = report.counters.model_dump() if report is not None else {}
    return Counters.model_validate(last_usage | (run["reservations"] or {}))


def run_status(conn: Connection[DictRow], run: DictRow) -> str:
    recovery = conn.execute(
        "SELECT 1 FROM app.jobs WHERE run_ref = %s AND recovery_error IS NOT NULL LIMIT 1",
        (run["run_ref"],),
    ).fetchone()
    return "recovery_required" if recovery else run["status"]


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def decision_model_id(run: DictRow) -> str | None:
    """Expose persisted model_id only after a worker has pinned agent_backend."""
    if run.get("agent_backend") is None:
        return None
    model_id = run.get("model_id")
    if not isinstance(model_id, str):
        return None
    cleaned = model_id.strip()
    return cleaned or None


def operation_sequences(
    op_row: dict[str, Any] | None, run: DictRow, review: ReviewProposalView | None,
) -> dict[str, Any] | None:
    if op_row is None or review is None or review.latest_operation is None:
        return None
    if op_row.get("operation_id") != review.latest_operation.operation_id:
        return None
    if op_row.get("run_ref", run["run_ref"]) != run["run_ref"]:
        return None
    previous_seq = _positive_int(op_row.get("previous_seq"))
    applied_seq = _positive_int(op_row.get("applied_seq"))
    restored_seq = _positive_int(op_row.get("restored_seq"))
    if previous_seq is None and applied_seq is None and restored_seq is None:
        return None
    return {
        "operation_id": op_row["operation_id"],
        "previous_seq": previous_seq,
        "applied_seq": applied_seq,
        "restored_seq": restored_seq,
    }


def proposal_view(
    conn: Connection[DictRow], run: DictRow, report: InvestigationReport | None, principal: OperatorPrincipal,
) -> ReviewProposalView | None:
    proposal = review_candidate(report) if report is not None else None
    if proposal is None:
        return None
    return read_proposal_for_review(conn, proposal.proposal_ref, proposal.proposal_revision, principal, run_row=run)


def proposal_view_with_sequences(
    conn: Connection[DictRow], run: DictRow, report: InvestigationReport | None, principal: OperatorPrincipal,
) -> tuple[ReviewProposalView | None, dict[str, Any] | None]:
    proposal = review_candidate(report) if report is not None else None
    if proposal is None:
        return None, None
    review, op_row = read_proposal_with_operation(
        conn, proposal.proposal_ref, proposal.proposal_revision, principal, run_row=run,
    )
    return review, operation_sequences(op_row, run, review)


def saved_artifacts(
    report: InvestigationReport | None, review: ReviewProposalView | None,
) -> dict[str, tuple[Artifact, Any]]:
    if report is None:
        return {}
    items: dict[str, tuple[Artifact, Any]] = {}

    def add(reference: str, kind: Literal["citation", "observation", "trial", "verification"], data: Any) -> None:
        items[reference] = (Artifact(id=f"{report.context.run_ref}:{reference}", kind=kind, reference=reference), data)

    for receipt in report.evidence_received or []:
        if receipt.tool == "search_docs":
            for hit in receipt.observation["data"]["results"]:
                add(hit["chunk_id"], "citation", hit)
        elif receipt.tool != "get_integration_context":
            for reference in receipt.observation["evidence_refs"]:
                if reference not in items or items[reference][0].kind != "citation":
                    add(reference, "observation", receipt)
    for citation in report.citations:
        if citation.evidence_ref not in items:
            add(citation.evidence_ref, "citation", citation)
    for trial in report.trials:
        add(trial.trial_ref, "trial", trial)
    if review is not None and review.verification is not None:
        add(review.verification.verification_ref, "verification", review.verification)
    return items


def find_artifact(
    report: InvestigationReport | None, review: ReviewProposalView | None, reference: str,
) -> tuple[Artifact, Any]:
    item = saved_artifacts(report, review).get(reference)
    if item is None:
        raise ExecutionError("NOT_FOUND")
    return item


def build_run_report_view(
    conn: Connection[DictRow],
    run: DictRow,
    principal: OperatorPrincipal,
) -> tuple[dict[str, Any], dict[str, tuple[Artifact, Any]]]:
    """Build the canonical JSON report and referenced artifact map for a run."""
    stored = published_report(run)
    if stored is None:
        raise ExecutionError("REPORT_NOT_AVAILABLE")
    review = proposal_view(conn, run, stored, principal)
    artifacts = saved_artifacts(stored, review)
    report_payload: dict[str, Any] = {
        "run_ref": run["run_ref"],
        "status": run_status(conn, run),
        "terminal_reason": run["terminal_reason"],
        "summary": run["summary"],
        "resolved_revision": run["resolved_revision"],
        "investigation": stored.model_dump(mode="json", exclude={"evidence_received"}),
        "proposal": review.model_dump(mode="json") if review is not None else None,
        "artifacts": [artifact.model_dump(mode="json") for artifact, _ in artifacts.values()],
    }
    return report_payload, artifacts


def serialize_artifact_payload(artifact: Artifact, data: Any) -> dict[str, Any]:
    return {
        "artifact": artifact.model_dump(mode="json"),
        "data": to_jsonable_python(data),
    }


def export_summary(conn: Connection[DictRow], run: DictRow) -> dict[str, Any] | None:
    report_version = int(run.get("report_version") or 1)
    row = conn.execute(
        """
        SELECT run_ref, report_version, backend, bucket, report_object_key, report_sha256,
               evidence_objects, status, last_error, attempts, completed_at
        FROM app.run_exports
        WHERE run_ref = %s AND report_version = %s
        """,
        (run["run_ref"], report_version),
    ).fetchone()
    if row is None:
        return None
    return {
        "backend": row["backend"],
        "bucket": row["bucket"],
        "report_version": int(row["report_version"]),
        "report_object_key": row["report_object_key"],
        "report_sha256": row["report_sha256"],
        "status": row["status"],
        "last_error": row["last_error"],
        "attempts": int(row["attempts"]),
        "completed_at": row["completed_at"].isoformat() if row["completed_at"] is not None else None,
    }
