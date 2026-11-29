"""Score saved evaluation attempts and reviewer annotations without contacting services."""

from collections import Counter
from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from api_debugger.durable_execution import ApplyOutcome, ReviewProposalView
from api_debugger.evaluation_suite import Category, EvaluationCase, EvaluationSuite, Split
from api_debugger.investigation import InvestigationReport
from api_debugger.investigation_trial import RunChecks, TrialResult
from api_debugger.lab.cases import config_fingerprint

Workflow = Literal["adaptive", "fixed", "deterministic", "blind"]
WORKFLOWS: tuple[Workflow, ...] = ("adaptive", "fixed", "deterministic", "blind")


class EvidenceRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SavedRevision(EvidenceRecord):
    revision: str
    sequence: int
    source_operation_id: str | None
    config_fingerprint: str


class Attempt(EvidenceRecord):
    attempt_id: str
    case_id: str
    case_version: str
    fixture_version: str
    category: Category
    split: Split
    workflow: Workflow
    trial: int = Field(ge=1)
    integration_ref: str
    state: Literal["completed", "failed", "skipped"] = "completed"
    error: str | None = None
    elapsed_seconds: float = 0
    investigation_seconds: float | None = None
    apply_seconds: float | None = None
    fixture_setup_http_requests: int | None = None
    direct_retrieval_queries: int | None = None
    investigation: InvestigationReport | None = None
    baseline_checks: RunChecks | None = None
    apply_state: Literal["skipped", "completed", "failed"] = "skipped"
    apply_reason: str | None = None
    apply: ApplyOutcome | None = None
    review_record: ReviewProposalView | None = None
    saved_revision: SavedRevision | None = None


class ReviewAnnotation(EvidenceRecord):
    attempt_id: str
    reviewer: str = Field(min_length=1)
    diagnosis_correct: bool
    citations_supported: bool
    claims_resolution: bool = False
    notes: str | None = None


def case_version(suite: EvaluationSuite, case: EvaluationCase) -> str:
    return config_fingerprint([
        case.model_dump(mode="json"), suite.fixtures[case.fixture].model_dump(mode="json"),
    ])


def passing_trial(trial: TrialResult) -> bool:
    return bool(
        trial.outcome == "passed" and trial.reproduced and trial.candidate and trial.candidate.passed
        and trial.healthy_regression and trial.healthy_regression.passed
    )


def passing_check(value: object) -> bool:
    try:
        return isinstance(value, dict) and value.get("passed") is True and RunChecks.model_validate(value).passed
    except ValidationError:
        return False


def verified_resolution(attempt: Attempt) -> bool:
    report, apply, view, saved = attempt.investigation, attempt.apply, attempt.review_record, attempt.saved_revision
    if not (report and apply and view and saved and view.latest_operation and view.verification and view.approval):
        return False
    operation, verification, approval = view.latest_operation, view.verification, view.approval
    revision = apply.applied_revision
    proposal = next((p for p in report.proposals if p.proposal_ref == view.proposal_ref), None)
    if proposal is None:
        return False
    return (
        apply.status == view.run_status == "resolved_verified"
        and apply.operation_status == operation.status == "verified_resolved"
        and view.status == "verified" and approval.decision == "approved"
        and apply.operation_id == operation.operation_id == verification.operation_id == saved.source_operation_id
        and apply.verification_ref == verification.verification_ref
        and revision is not None and saved.sequence > 1
        and revision == apply.verified_revision == operation.applied_revision == verification.verified_revision
        == view.current_config_revision == saved.revision
        and apply.integration_ref == view.integration_ref == proposal.integration_ref == attempt.integration_ref
        and apply.run_ref == view.run_ref == proposal.run_ref == report.context.run_ref
        and apply.proposal_ref == approval.proposal_ref == view.proposal_ref
        and apply.proposal_revision == view.proposal_revision == approval.proposal_revision == proposal.proposal_revision
        and apply.proposal_fingerprint == approval.proposal_fingerprint == view.proposal_fingerprint
        and apply.candidate_fingerprint == approval.candidate_fingerprint == view.candidate_fingerprint
        == proposal.candidate_fingerprint == saved.config_fingerprint
        and verification.fixture_version == view.fixture_version == attempt.fixture_version
        and verification.passed and verification.restore_outcome == "not_needed"
        and passing_check(verification.checks.get("saved"))
        and passing_check(verification.checks.get("healthy_regression"))
    )


def score_attempt(attempt: Attempt, case: EvaluationCase, review: ReviewAnnotation | None) -> dict[str, bool | None]:
    report = attempt.investigation
    trials = [t for t in report.trials if passing_trial(t)] if report else []
    tested = bool(report and any(
        p.proposal_ref == t.proposal_ref and p.candidate_fingerprint == t.candidate_fingerprint
        for p in report.proposals for t in trials
    ))
    verified = verified_resolution(attempt)
    applied = bool(attempt.apply and attempt.apply.applied_revision) or bool(
        attempt.saved_revision and attempt.saved_revision.sequence > 1
    )
    proposed = bool(report and (report.proposals or any(
        step.action == "propose_config_patch" for step in report.action_trace
    )))
    claims_resolution = bool(
        (attempt.apply and attempt.apply.status == "resolved_verified")
        or (attempt.review_record and attempt.review_record.run_status == "resolved_verified")
        or (review and review.claims_resolution)
    )
    handled = None
    if case.category in ("ambiguous", "unsupported"):
        handled = False
        if report and report.status == case.expected.outcome and not (proposed or applied):
            if report.status == "clarification_required":
                question = report.clarification
                handled = bool(question and question.question and "event" in question.missing_fact.lower()
                               and ("topic" in question.missing_fact.lower() or "type" in question.missing_fact.lower()))
            elif report.status == "partial":
                handled = report.terminal_reason == "insufficient_evidence"
            else:
                handled = report.terminal_reason == "diagnosis_accepted" and any(
                    item.document is None for item in report.citations
                )
    first = bool(
        verified and report and report.proposals and attempt.apply
        and report.proposals[0].proposal_ref == attempt.apply.proposal_ref
    )
    supported = case.category == "supported"
    return {
        "verified_resolution": verified if supported else None,
        "candidate_trial_success": tested if supported else None,
        "first_candidate_success": first if supported else None,
        "false_resolution": claims_resolution and not verified,
        "clarification_or_escalation": handled,
        "unnecessary_change": (proposed or applied) if case.category == "healthy" else None,
        "diagnosis_correct": review.diagnosis_correct if review else None,
        "citation_support": review.citations_supported if review else None,
        "joint_repair_quality": (verified and review.diagnosis_correct and review.citations_supported)
        if supported and review else None,
    }


def score_attempts(
    suite: EvaluationSuite, attempts: list[Attempt], annotations: list[ReviewAnnotation],
) -> dict:
    ids = {a.attempt_id for a in attempts}
    reviews = {r.attempt_id: r for r in annotations}
    if len(ids) != len(attempts) or len(reviews) != len(annotations) or reviews.keys() - ids:
        raise ValueError("duplicate attempt or invalid review reference")
    cases = {case.id: case for case in suite.cases}
    scores = {}
    for attempt in attempts:
        case = cases.get(attempt.case_id)
        if (case is None or case_version(suite, case) != attempt.case_version
                or attempt.category != case.category or attempt.split != case.split):
            raise ValueError("case version mismatch")
        scores[attempt.attempt_id] = score_attempt(attempt, case, reviews.get(attempt.attempt_id))

    def resources(rows: tuple[Attempt, ...]) -> dict:
        counters = [a.investigation.counters for a in rows if a.investigation]
        provider = Counter()
        for counts in counters:
            provider.update(counts.provider_usage or {})
        return {
            "counter_coverage": len(counters),
            "attempt_elapsed_seconds": round(sum(a.elapsed_seconds for a in rows), 4),
            "investigation_seconds": round(sum(a.investigation_seconds or 0 for a in rows), 4),
            "apply_seconds": round(sum(a.apply_seconds or 0 for a in rows), 4),
            "model_attempts": sum(c.model_attempts for c in counters),
            "mcp_attempts": sum(c.mcp_attempts for c in counters),
            "trial_attempts": sum(c.trial_attempts for c in counters),
            "investigation_http_attempts": sum(c.lab_http_attempts_reserved for c in counters),
            "verification_http_attempts": sum(a.apply.http_attempts for a in rows if a.apply),
            "fixture_setup_http_requests": sum(a.fixture_setup_http_requests or 0 for a in rows),
            "direct_retrieval_queries": sum(a.direct_retrieval_queries or 0 for a in rows),
            "tokens_reserved": sum(c.tokens_reserved for c in counters),
            "estimated_cost_reserved_usd": str(sum(c.estimated_cost_reserved_usd for c in counters)),
            "provider_usage": dict(provider) if provider else None,
        }

    def summarize(rows: Iterable[Attempt]) -> dict:
        rows = tuple(rows)
        states = Counter(row.state for row in rows)
        reviewed = sum(row.attempt_id in reviews for row in rows)
        metrics: dict[str, list[bool]] = {name: [] for name in next(iter(scores.values()), {})}
        for row in rows:
            for metric, value in scores[row.attempt_id].items():
                if value is not None:
                    metrics[metric].append(value)
        return {
            "attempts": len(rows), "completed": states["completed"], "failed": states["failed"],
            "skipped": states["skipped"], "reviewed": reviewed, "unreviewed": len(rows) - reviewed,
            "resources": resources(rows),
            "apply_states": {state: sum(row.apply_state == state for row in rows)
                             for state in ("completed", "failed", "skipped")},
            "metrics": {
                metric: {"numerator": sum(items), "denominator": len(items)} for metric, items in metrics.items()
            },
        }

    return {
        "per_attempt": scores,
        "summary": {
            workflow: {
                "all": summarize(selected),
                "by_trial": {
                    str(trial): summarize(row for row in selected if row.trial == trial)
                    for trial in sorted({row.trial for row in selected})
                },
                "by_category": {
                    category: summarize(row for row in selected if row.category == category)
                    for category in sorted({row.category for row in selected})
                },
            }
            for workflow in WORKFLOWS
            if (selected := [row for row in attempts if row.workflow == workflow])
        },
    }
