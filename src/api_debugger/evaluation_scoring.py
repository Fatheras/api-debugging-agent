"""Score saved evaluation attempts and reviewer annotations without contacting services."""

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from api_debugger.durable_execution import ApplyOutcome, ReviewProposalView
from api_debugger.evaluation_suite import Category, EvaluationCase, EvaluationSuite, Split
from api_debugger.investigation import (
    NON_MODEL_MODEL_IDS, STUB_MODEL_ID, InvestigationReport,
)
from api_debugger.investigation_trial import RunChecks, TrialResult
from api_debugger.lab.cases import FixtureName, config_fingerprint

Workflow = Literal["adaptive", "fixed", "deterministic", "blind"]
WORKFLOWS: tuple[Workflow, ...] = ("adaptive", "fixed", "deterministic", "blind")
MODEL_WORKFLOWS: frozenset[str] = frozenset({"adaptive", "fixed"})
BASELINE_WORKFLOWS: frozenset[str] = frozenset({"deterministic", "blind"})
FAULT_FAMILIES: tuple[FixtureName, ...] = ("pagination", "version", "events")
OBSERVATION_TOOLS: frozenset[str] = frozenset({
    "get_request_details", "inspect_event_delivery", "probe_api",
    "query_requests", "read_evidence", "search_docs",
})
ARGUMENT_ERROR_CODES: frozenset[str] = frozenset({
    "INVALID_ARGUMENT", "INVALID_PATCH", "INVALID_ACTION",
})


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


def validate_attempts_and_reviews(
    suite: EvaluationSuite,
    attempts: Sequence[Attempt],
    annotations: Sequence[ReviewAnnotation] = (),
) -> tuple[dict[str, EvaluationCase], dict[str, ReviewAnnotation]]:
    """Validate attempt uniqueness, suite membership/versioning, and review references."""
    ids = {attempt.attempt_id for attempt in attempts}
    reviews = {review.attempt_id: review for review in annotations}
    if len(ids) != len(attempts) or len(reviews) != len(annotations) or reviews.keys() - ids:
        raise ValueError("duplicate attempt or invalid review reference")
    cases = {case.id: case for case in suite.cases}
    for attempt in attempts:
        case = cases.get(attempt.case_id)
        if (
            case is None
            or case_version(suite, case) != attempt.case_version
            or attempt.category != case.category
            or attempt.split != case.split
        ):
            raise ValueError("case version mismatch")
    return cases, reviews


def score_attempts(
    suite: EvaluationSuite, attempts: list[Attempt], annotations: list[ReviewAnnotation],
) -> dict:
    cases, reviews = validate_attempts_and_reviews(suite, attempts, annotations)
    scores = {
        attempt.attempt_id: score_attempt(attempt, cases[attempt.case_id], reviews.get(attempt.attempt_id))
        for attempt in attempts
    }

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


def _availability_metric(
    value: int | None,
    *,
    available_runs: int,
    total_runs: int,
    not_applicable: bool = False,
    reason: str | None = None,
) -> dict[str, Any]:
    missing_runs = total_runs - available_runs
    if not_applicable and available_runs == 0:
        status = "not_applicable"
        final_value: int | None = None
    elif available_runs == 0 and total_runs > 0:
        status = "unavailable"
        final_value = None
    elif total_runs == 0:
        status = "not_applicable"
        final_value = None
    elif missing_runs > 0:
        status = "partial"
        final_value = value
    else:
        status = "measured"
        final_value = value
    payload: dict[str, Any] = {
        "value": final_value,
        "status": status,
        "available_runs": available_runs,
        "missing_runs": missing_runs,
    }
    if reason is not None:
        payload["reason"] = reason
    return payload


def resolve_backend_attribution(
    report: InvestigationReport | None,
    *,
    workflow: Workflow | None = None,
    report_model: Mapping[str, Any] | None = None,
    context_backend_explicit: bool | None = None,
) -> dict[str, Any]:
    """Resolve and cross-check backend, model ID, and workflow metadata.

    Distinguishes an explicitly serialized ``context.agent_backend`` field from
    Pydantic's legacy default (``"stub"``) using ``model_fields_set`` (or the
    caller's raw-JSON flag) so historical live and baseline reports are never
    silently misattributed as stub executions.
    """
    workflow_kind = (
        "model_backed" if workflow in MODEL_WORKFLOWS else (
            "deterministic_baseline" if workflow == "deterministic" else (
                "blind_baseline" if workflow == "blind" else "unknown"
            )
        )
    )
    inconsistencies: list[str] = []
    limitations: list[str] = []
    if report is None:
        is_baseline = workflow in BASELINE_WORKFLOWS
        limitations.append("investigation_report_unavailable")
        return {
            "workflow": workflow,
            "workflow_kind": workflow_kind,
            "recorded_backend": None,
            "effective_backend": "deterministic_local" if is_baseline else None,
            "attribution_source": "inferred_workflow_without_report" if is_baseline else "unavailable",
            "model_id": None,
            "legacy_default_risk": False,
            "inconsistencies": inconsistencies,
            "limitations": limitations,
        }

    explicit = (
        context_backend_explicit
        if context_backend_explicit is not None
        else ("agent_backend" in report.context.model_fields_set)
    )
    recorded_backend: str | None = report.context.agent_backend if explicit else None
    model_id = report.context.model_id
    header_mode = report_model.get("mode") if isinstance(report_model, Mapping) else None
    header_model_id = report_model.get("id") if isinstance(report_model, Mapping) else None
    legacy_default_risk = not explicit

    if header_mode is not None and header_mode not in ("stub", "live"):
        inconsistencies.append("invalid_header_model_mode")

    if explicit:
        effective_backend: str | None = recorded_backend
        attribution_source = "explicit_context"
    else:
        limitations.append("missing_context_agent_backend")
        if workflow in BASELINE_WORKFLOWS:
            effective_backend = "deterministic_local"
            attribution_source = "inferred_legacy_non_model_workflow"
        elif header_mode in ("stub", "live"):
            effective_backend = str(header_mode)
            attribution_source = "inferred_legacy_report_model"
        elif model_id == STUB_MODEL_ID:
            effective_backend = "stub"
            attribution_source = "inferred_legacy_model_id"
        elif model_id in NON_MODEL_MODEL_IDS:
            effective_backend = "deterministic_local"
            attribution_source = "inferred_legacy_model_id"
        else:
            effective_backend = None
            attribution_source = "unavailable"
        if effective_backend != "stub":
            limitations.append("legacy_default_would_read_stub")

    counters = report.counters
    has_model_activity = bool(
        counters.model_attempts > 0
        or counters.mcp_attempts > 0
        or counters.logical_model_decisions > 0
        or counters.provider_usage is not None
    )

    if workflow in BASELINE_WORKFLOWS:
        if explicit and recorded_backend != "deterministic_local":
            inconsistencies.append("baseline_labeled_as_model_backend")
            if recorded_backend == "stub":
                limitations.append("legacy_baseline_agent_backend_stub")
        if model_id != workflow:
            inconsistencies.append("model_id_workflow_mismatch")
        if header_mode == "live":
            limitations.append("baseline_report_model_mode_live")
        if has_model_activity:
            inconsistencies.append("unexpected_model_activity_for_baseline")
    elif workflow in MODEL_WORKFLOWS:
        if explicit and recorded_backend == "deterministic_local":
            inconsistencies.append("model_workflow_labeled_as_baseline")
        if (
            effective_backend in ("stub", "live")
            and header_mode in ("stub", "live")
            and effective_backend != header_mode
        ):
            inconsistencies.append("backend_mode_mismatch")
        if isinstance(header_model_id, str) and model_id != header_model_id:
            inconsistencies.append("model_id_workflow_mismatch")
        elif effective_backend == "stub" and model_id != STUB_MODEL_ID:
            inconsistencies.append("model_id_workflow_mismatch")
        elif effective_backend == "live" and model_id in (STUB_MODEL_ID, *NON_MODEL_MODEL_IDS):
            inconsistencies.append("model_id_workflow_mismatch")
    else:
        if effective_backend == "stub" and model_id != STUB_MODEL_ID:
            inconsistencies.append("model_id_workflow_mismatch")
        elif effective_backend == "live" and model_id in (STUB_MODEL_ID, *NON_MODEL_MODEL_IDS):
            inconsistencies.append("model_id_workflow_mismatch")
        elif effective_backend == "deterministic_local":
            if model_id not in NON_MODEL_MODEL_IDS:
                inconsistencies.append("model_id_workflow_mismatch")
            if has_model_activity:
                inconsistencies.append("unexpected_model_activity_for_baseline")

    return {
        "workflow": workflow,
        "workflow_kind": workflow_kind,
        "recorded_backend": recorded_backend,
        "effective_backend": effective_backend,
        "attribution_source": attribution_source,
        "model_id": model_id,
        "legacy_default_risk": legacy_default_risk,
        "inconsistencies": sorted(set(inconsistencies)),
        "limitations": sorted(set(limitations)),
    }


def _summarize_progression_bucket(
    rows: Sequence[Attempt],
    *,
    report_model: Mapping[str, Any] | None = None,
    budgets: Mapping[str, Any] | None = None,
    apply_enabled: bool | None = None,
    explicit_backend_by_attempt: Mapping[str, bool] | None = None,
) -> dict[str, Any]:
    total_runs = len(rows)
    states = Counter(row.state for row in rows)
    statuses: Counter[str] = Counter()
    terminal_reasons: Counter[str] = Counter()
    model_errors: Counter[str] = Counter()
    apply_states: Counter[str] = Counter()

    with_investigation = 0
    with_evidence_received = 0
    with_provider_usage = 0
    with_tokens_charged = 0
    with_saved_revision = 0
    runs_missing_terminal_reason = 0

    runs_with_receipt_obs = 0
    runs_with_citations = 0
    runs_with_obs_fallback = 0
    obs_basis_available = 0
    obs_basis_sources: set[str] = set()

    runs_with_proposal_call = 0
    runs_with_proposal_object = 0
    supported_runs_with_proposal_call = 0
    no_change_runs_with_proposal_call = 0
    proposal_runs_by_category: Counter[str] = Counter()
    runs_with_accepted_proposal = 0
    runs_with_rejected_proposal = 0
    runs_with_proposal_retry = 0
    runs_with_argument_error = 0
    runs_with_any_trial = 0
    runs_with_passing_trial = 0
    runs_applied = 0
    runs_apply_disabled = 0
    runs_verified_resolution = 0
    supported_verified_resolutions = 0

    observation_actions: Counter[str] = Counter()
    evidence_receipts_total = 0
    proposal_calls = 0
    proposal_calls_by_category: Counter[str] = Counter()
    accepted_proposal_calls = 0
    rejected_proposal_calls = 0
    rejected_actions_by_code: Counter[str] = Counter()
    rejected_actions_by_action_and_code: Counter[str] = Counter()
    non_proposal_tool_errors: Counter[str] = Counter()
    proposal_retries = 0
    arg_error_total = 0
    arg_errors_by_action_and_code: Counter[str] = Counter()
    trial_attempts_total = 0
    passing_trials_total = 0

    model_attempts_total = 0
    logical_model_decisions_total = 0
    provider_usage_responses_total = 0
    provider_usage_totals: Counter[str] = Counter()
    model_backed_runs = 0
    baseline_runs = 0
    missing_provider_usage_model_runs = 0

    recorded_backends: Counter[str] = Counter()
    effective_backends: Counter[str] = Counter()
    attribution_sources: Counter[str] = Counter()
    workflow_kinds: Counter[str] = Counter()
    model_ids: Counter[str] = Counter()
    legacy_default_risk_runs = 0
    inconsistency_counts: Counter[str] = Counter()
    limitation_counts: Counter[str] = Counter()

    for row in rows:
        apply_states[row.apply_state] += 1
        if row.apply_reason == "apply_disabled":
            runs_apply_disabled += 1
        if row.saved_revision is not None:
            with_saved_revision += 1
        is_applied = bool(row.apply and row.apply.applied_revision) or bool(
            row.saved_revision and row.saved_revision.sequence > 1
        )
        if is_applied:
            runs_applied += 1
        if verified_resolution(row):
            runs_verified_resolution += 1
            if row.category == "supported":
                supported_verified_resolutions += 1

        is_baseline = row.workflow in BASELINE_WORKFLOWS
        if is_baseline:
            baseline_runs += 1
        elif row.workflow in MODEL_WORKFLOWS:
            model_backed_runs += 1

        inv = row.investigation
        explicit_flag = (
            explicit_backend_by_attempt.get(row.attempt_id)
            if explicit_backend_by_attempt is not None else None
        )
        attr = resolve_backend_attribution(
            inv, workflow=row.workflow, report_model=report_model,
            context_backend_explicit=explicit_flag,
        )
        recorded_backends[attr["recorded_backend"] or "missing"] += 1
        effective_backends[attr["effective_backend"] or "unavailable"] += 1
        attribution_sources[attr["attribution_source"]] += 1
        workflow_kinds[attr["workflow_kind"]] += 1
        model_ids[attr["model_id"] or "unavailable"] += 1
        if attr["legacy_default_risk"]:
            legacy_default_risk_runs += 1
        for code in attr["inconsistencies"]:
            inconsistency_counts[code] += 1
        for code in attr["limitations"]:
            limitation_counts[code] += 1

        if inv is None:
            runs_missing_terminal_reason += 1
            continue

        with_investigation += 1
        statuses[inv.status] += 1
        terminal_reasons[inv.terminal_reason] += 1
        if inv.model_error:
            model_errors[inv.model_error] += 1

        has_citation = bool(inv.citations)
        if has_citation:
            runs_with_citations += 1

        if inv.evidence_received is not None:
            with_evidence_received += 1
            evidence_receipts_total += len(inv.evidence_received)
            has_obs_receipt = any(receipt.tool in OBSERVATION_TOOLS for receipt in inv.evidence_received)
            if has_obs_receipt:
                runs_with_receipt_obs += 1
                runs_with_obs_fallback += 1
            obs_basis_available += 1
            obs_basis_sources.add("evidence_received")
        elif is_baseline:
            obs_basis_available += 1
            obs_basis_sources.add("citations")
            if has_citation:
                runs_with_obs_fallback += 1

        run_prop_calls = 0
        run_has_accepted = False
        run_has_rejected = False
        run_has_arg_error = False
        for step in inv.action_trace:
            action = step.action
            outcome = step.outcome
            if action == "propose_config_patch":
                run_prop_calls += 1
                proposal_calls += 1
                proposal_calls_by_category[row.category] += 1
                if outcome == "accepted":
                    accepted_proposal_calls += 1
                    run_has_accepted = True
                else:
                    rejected_proposal_calls += 1
                    run_has_rejected = True
                    rejected_actions_by_code[outcome] += 1
                    rejected_actions_by_action_and_code[f"{action}:{outcome}"] += 1
            elif action in OBSERVATION_TOOLS and outcome == "passed":
                observation_actions[action] += 1
            elif outcome not in ("passed", "accepted") and action not in ("verify_candidate", "check_saved_configuration"):
                key = f"{action}:{outcome}"
                non_proposal_tool_errors[key] += 1
                rejected_actions_by_action_and_code[key] += 1
            if outcome in ARGUMENT_ERROR_CODES:
                run_has_arg_error = True
                arg_error_total += 1
                arg_errors_by_action_and_code[f"{action}:{outcome}"] += 1

        if inv.proposals:
            runs_with_proposal_object += 1
            run_has_accepted = True
        if run_prop_calls > 0 or bool(inv.proposals):
            runs_with_proposal_call += 1
            proposal_runs_by_category[row.category] += 1
            if row.category == "supported":
                supported_runs_with_proposal_call += 1
            else:
                no_change_runs_with_proposal_call += 1
        if run_prop_calls >= 2:
            runs_with_proposal_retry += 1
            proposal_retries += run_prop_calls - 1
        if run_has_accepted:
            runs_with_accepted_proposal += 1
        if run_has_rejected:
            runs_with_rejected_proposal += 1
        if run_has_arg_error:
            runs_with_argument_error += 1

        if inv.trials:
            runs_with_any_trial += 1
            trial_attempts_total += len(inv.trials)
            passing_count = sum(1 for trial in inv.trials if passing_trial(trial))
            passing_trials_total += passing_count
            if passing_count > 0:
                runs_with_passing_trial += 1

        counters = inv.counters
        model_attempts_total += counters.model_attempts
        logical_model_decisions_total += counters.logical_model_decisions
        if counters.tokens_charged is not None:
            with_tokens_charged += 1
        if counters.provider_usage is not None:
            with_provider_usage += 1
            provider_usage_responses_total += int(counters.provider_usage.get("responses", 0))
            provider_usage_totals.update(counters.provider_usage)
        elif not is_baseline:
            missing_provider_usage_model_runs += 1

    all_baseline = total_runs > 0 and baseline_runs == total_runs
    if apply_enabled is False or (total_runs > 0 and runs_apply_disabled == total_runs and runs_applied == 0):
        applies_metric = _availability_metric(
            None, available_runs=0, total_runs=total_runs, not_applicable=True, reason="apply_disabled",
        )
        verified_metric = _availability_metric(
            None, available_runs=0, total_runs=total_runs, not_applicable=True, reason="apply_disabled",
        )
    else:
        applies_available = total_runs - runs_apply_disabled
        applies_metric = _availability_metric(
            runs_applied, available_runs=applies_available, total_runs=total_runs,
        )
        verified_metric = _availability_metric(
            supported_verified_resolutions,
            available_runs=sum(1 for r in rows if r.category == "supported" and r.apply_reason != "apply_disabled"),
            total_runs=sum(1 for r in rows if r.category == "supported"),
        )

    transport_ceiling: int | None = None
    if isinstance(budgets, Mapping):
        raw_ceiling = budgets.get("transport_attempts_per_decision")
        if isinstance(raw_ceiling, int) and not isinstance(raw_ceiling, bool) and raw_ceiling >= 1:
            transport_ceiling = raw_ceiling

    obs_basis = (
        sorted(obs_basis_sources)[0]
        if len(obs_basis_sources) == 1
        else ("mixed" if obs_basis_sources else "unavailable")
    )

    return {
        "run_level": {
            "attempted_runs": total_runs,
            "completed_attempts": states["completed"],
            "failed_attempts": states["failed"],
            "skipped_attempts": states["skipped"],
            "runs_with_investigation": with_investigation,
            "runs_missing_investigation": total_runs - with_investigation,
            "supported_runs": sum(1 for r in rows if r.category == "supported"),
            "no_change_runs": sum(1 for r in rows if r.category != "supported"),
            "observations": _availability_metric(
                runs_with_obs_fallback, available_runs=obs_basis_available, total_runs=total_runs,
            ) | {"basis": obs_basis},
            "runs_with_evidence_receipts": _availability_metric(
                runs_with_receipt_obs,
                available_runs=with_evidence_received,
                total_runs=total_runs,
                not_applicable=all_baseline,
            ),
            "runs_with_citations": _availability_metric(
                runs_with_citations, available_runs=with_investigation, total_runs=total_runs,
            ),
            "proposed_changes": {
                "runs_with_proposal_call": runs_with_proposal_call,
                "runs_with_proposal_object": runs_with_proposal_object,
                "supported_runs_with_proposal_call": supported_runs_with_proposal_call,
                "no_change_runs_with_proposal_call": no_change_runs_with_proposal_call,
                "by_category": dict(sorted(proposal_runs_by_category.items())),
            },
            "accepted_proposals": runs_with_accepted_proposal,
            "runs_with_rejected_proposal": runs_with_rejected_proposal,
            "runs_with_proposal_retry": runs_with_proposal_retry,
            "runs_with_argument_error": runs_with_argument_error,
            "runs_with_any_trial": runs_with_any_trial,
            "passing_candidate_trials": runs_with_passing_trial,
            "applies": applies_metric,
            "verified_resolutions": verified_metric,
            "verified_resolutions_all_categories": runs_verified_resolution,
            "apply_states": {state: apply_states[state] for state in ("completed", "failed", "skipped")},
            "statuses": dict(sorted(statuses.items())),
            "terminal_reasons": dict(sorted(terminal_reasons.items())),
            "runs_missing_terminal_reason": runs_missing_terminal_reason,
            "model_errors": dict(sorted(model_errors.items())),
        },
        "action_level": {
            "observation_actions": dict(sorted(observation_actions.items())),
            "observation_actions_total": sum(observation_actions.values()),
            "evidence_receipts": _availability_metric(
                evidence_receipts_total,
                available_runs=with_evidence_received,
                total_runs=total_runs,
                not_applicable=all_baseline,
            ),
            "proposal_calls": proposal_calls,
            "proposal_calls_by_category": dict(sorted(proposal_calls_by_category.items())),
            "accepted_proposal_calls": accepted_proposal_calls,
            "rejected_proposal_calls": rejected_proposal_calls,
            "rejected_actions_by_code": dict(sorted(rejected_actions_by_code.items())),
            "rejected_actions_by_action_and_code": dict(sorted(rejected_actions_by_action_and_code.items())),
            "non_proposal_tool_errors": dict(sorted(non_proposal_tool_errors.items())),
            "proposal_retries": proposal_retries,
            "transport_retries": {
                "value": None,
                "status": "not_applicable" if all_baseline else "unavailable",
                "reason": (
                    "no_model_transport_calls" if all_baseline else "transport_retries_not_recorded_in_counters"
                ),
                "configured_transport_attempts_per_decision": None if all_baseline else transport_ceiling,
            },
            "argument_errors": {
                "total": arg_error_total,
                "by_action_and_code": dict(sorted(arg_errors_by_action_and_code.items())),
            },
            "trial_attempts": trial_attempts_total,
            "passing_trials": passing_trials_total,
            "provider_requests": {
                "model_attempts_reserved": _availability_metric(
                    model_attempts_total, available_runs=with_investigation, total_runs=total_runs,
                ),
                "logical_model_decisions": _availability_metric(
                    logical_model_decisions_total, available_runs=with_investigation, total_runs=total_runs,
                ),
                "unreturned_model_attempts": _availability_metric(
                    model_attempts_total - logical_model_decisions_total,
                    available_runs=with_investigation,
                    total_runs=total_runs,
                ),
                "provider_usage_responses": _availability_metric(
                    provider_usage_responses_total,
                    available_runs=with_provider_usage,
                    total_runs=total_runs,
                    not_applicable=all_baseline,
                    reason=(
                        "no_model_calls" if all_baseline else (
                            "provider_usage_not_recorded" if with_provider_usage == 0 and total_runs > 0 else None
                        )
                    ),
                ),
                "missing_provider_usage_model_runs": missing_provider_usage_model_runs,
                "provider_usage_totals": dict(sorted(provider_usage_totals.items())) if with_provider_usage else None,
            },
        },
        "backend_attribution": {
            "recorded_backends": dict(sorted(recorded_backends.items())),
            "effective_backends": dict(sorted(effective_backends.items())),
            "attribution_sources": dict(sorted(attribution_sources.items())),
            "workflow_kinds": dict(sorted(workflow_kinds.items())),
            "model_ids": dict(sorted(model_ids.items())),
            "legacy_default_risk_runs": legacy_default_risk_runs,
            "inconsistency_counts": dict(sorted(inconsistency_counts.items())),
            "limitation_counts": dict(sorted(limitation_counts.items())),
        },
        "evidence_availability": {
            "total_runs": total_runs,
            "model_backed_runs": model_backed_runs,
            "baseline_runs": baseline_runs,
            "with_investigation": with_investigation,
            "with_evidence_received": with_evidence_received,
            "with_provider_usage": with_provider_usage,
            "with_tokens_charged": with_tokens_charged,
            "with_saved_revision": with_saved_revision,
            "apply_enabled": apply_enabled,
        },
    }


def summarize_progression(
    suite: EvaluationSuite,
    attempts: Sequence[Attempt],
    *,
    annotations: Sequence[ReviewAnnotation] = (),
    report_model: Mapping[str, Any] | None = None,
    budgets: Mapping[str, Any] | None = None,
    apply_enabled: bool | None = None,
    explicit_backend_by_attempt: Mapping[str, bool] | None = None,
) -> dict[str, Any]:
    """Compute reproducible run-level and action-level progression counts.

    Reuses ``validate_attempts_and_reviews()`` and groups results by workflow
    and fault family without modifying existing ``score_attempts()`` output
    schemas or treating unavailable evidence as zero.
    """
    cases_by_id, _ = validate_attempts_and_reviews(suite, attempts, annotations)
    by_wf: dict[str, list[Attempt]] = {}
    by_wf_family: dict[str, dict[str, list[Attempt]]] = {}
    for attempt in attempts:
        case = cases_by_id[attempt.case_id]
        family = suite.fixtures[case.fixture].family
        by_wf.setdefault(attempt.workflow, []).append(attempt)
        by_wf_family.setdefault(attempt.workflow, {}).setdefault(family, []).append(attempt)

    ordered_workflows = [wf for wf in WORKFLOWS if wf in by_wf]
    return {
        "schema_version": 1,
        "definitions": {
            "run_level_vs_action_level": (
                "run_level counts each attempt once; action_level sums individual "
                "trace actions, retries, receipts, trials, and model requests across attempts."
            ),
            "proposal_retries": (
                "Additional propose_config_patch action calls beyond the first call within the same run."
            ),
            "transport_retries": (
                "HTTP-level retries inside a single model dispatch; reported as unavailable "
                "because Counters does not persist transport retry counts."
            ),
            "argument_errors": (
                "Subset of action_trace entries with INVALID_ARGUMENT, INVALID_PATCH, or INVALID_ACTION."
            ),
            "unreturned_model_attempts": (
                "model_attempts minus logical_model_decisions (failed/unreturned dispatches, not retries)."
            ),
        },
        "overall": _summarize_progression_bucket(
            attempts, report_model=report_model, budgets=budgets,
            apply_enabled=apply_enabled, explicit_backend_by_attempt=explicit_backend_by_attempt,
        ),
        "by_workflow": {
            wf: _summarize_progression_bucket(
                by_wf[wf], report_model=report_model, budgets=budgets,
                apply_enabled=apply_enabled, explicit_backend_by_attempt=explicit_backend_by_attempt,
            )
            for wf in ordered_workflows
        },
        "by_workflow_and_family": {
            wf: {
                family: _summarize_progression_bucket(
                    by_wf_family[wf][family], report_model=report_model, budgets=budgets,
                    apply_enabled=apply_enabled, explicit_backend_by_attempt=explicit_backend_by_attempt,
                )
                for family in FAULT_FAMILIES
                if family in by_wf_family[wf]
            }
            for wf in ordered_workflows
        },
    }
