"""Read console status and evidence from committed worker records."""

from typing import Any, Literal

from psycopg import Connection
from psycopg.rows import DictRow
from pydantic import BaseModel

from api_debugger.durable_execution import (
    OperatorPrincipal, ReviewProposalView, read_proposal_for_review, review_candidate,
)
from api_debugger.execution_database import ExecutionError
from api_debugger.investigation import Counters, InvestigationReport


class Artifact(BaseModel):
    id: str
    kind: Literal["citation", "observation", "trial", "verification"]
    reference: str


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


def proposal_view(
    conn: Connection[DictRow], run: DictRow, report: InvestigationReport | None, principal: OperatorPrincipal,
) -> ReviewProposalView | None:
    proposal = review_candidate(report) if report is not None else None
    if proposal is None:
        return None
    return read_proposal_for_review(conn, proposal.proposal_ref, proposal.proposal_revision, principal, run_row=run)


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
