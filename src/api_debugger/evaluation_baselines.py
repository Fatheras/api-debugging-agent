"""Host-side baselines driven by the public contract and bounded lab checks."""

from typing import Literal

from pydantic import TypeAdapter

from api_debugger.corpus_retrieval import CorpusRetriever
from api_debugger.evaluation_suite import EvaluationFixture
from api_debugger.investigation import (
    AskUser, Counters, DocumentCitation, Evidence, InvestigationReport, RunContext, TraceEntry,
)
from api_debugger.investigation_trial import (
    BaselineEvidence, Change, ProposeConfigPatch, ProposalRejected, RunChecks, prepare_proposal, run_trial, verify_run,
)
from api_debugger.live_probe import LocalAttemptLimits, ProbeFailure
from api_debugger.phase4_smoke import PublicCase

Baseline = Literal["deterministic", "blind"]
CANDIDATES: tuple[tuple[str, tuple[str | int, ...]], ...] = (
    ("/pagination/records_path", ("customers", "data.customers")),
    ("/pagination/continuation_token_field", ("next_cursor", "continuation_token")),
    ("/pagination/cursor_parameter", ("cursor", "page_token")),
    ("/pagination/max_requests", (1, 2, 3)),
    ("/event_type", ("customer.created", "customer.updated")),
)
CHANGE = TypeAdapter(Change)


def candidate_changes(fixture: EvaluationFixture, public: PublicCase, baseline: Baseline):
    config = fixture.config
    saved = {
        "/event_type": config.event_type,
        **{f"/pagination/{field}": value for field, value in config.pagination.model_dump().items()},
    }
    if baseline == "blind":
        for path, values in CANDIDATES:
            for value in values:
                if value != saved[path]:
                    yield CHANGE.validate_python({"path": path, "value": value})
        return
    # Published contract defaults and the supplied event intent. Try only mismatches.
    contract = {
        "/pagination/records_path": "customers" if public.api_version == "v1" else "data.customers",
        "/pagination/continuation_token_field": "next_cursor", "/pagination/cursor_parameter": "cursor",
        "/pagination/max_requests": 3,
    }
    if public.intended_event is not None:
        contract["/event_type"] = public.intended_event
    for path, value in contract.items():
        if value != saved[path]:
            yield CHANGE.validate_python({"path": path, "value": value})


def _deterministic_explanation(change: Change) -> str:
    if change.path == "/pagination/max_requests":
        return (
            "The API documentation defines cursor continuation; test raising "
            f"{change.path} to {change.value} against the seeded fixture to determine "
            "whether the saved request ceiling cuts off later pages."
        )
    return f"The saved setting {change.path} differs from the contract value {change.value}."


def run_baseline(
    fixture: EvaluationFixture, public: PublicCase, corpus: CorpusRetriever, baseline: Baseline,
    limits: LocalAttemptLimits,
) -> tuple[InvestigationReport, int, int, RunChecks | None]:
    context = RunContext(
        integration_ref=fixture.integration_ref, fixture=fixture.fixture, baseline_revision=fixture.revision,
        required_api_version=public.api_version, expected_event=public.intended_event,
        corpus_snapshot_id=corpus.snapshot_id, model_id=baseline,
        agent_backend="deterministic_local",
    )
    report = InvestigationReport(
        context=context, status="partial", terminal_reason="insufficient_evidence",
        summary="The baseline did not establish a repair.", counters=Counters(), action_trace=[], citations=[],
    )
    if fixture.fixture == "events" and public.intended_event is None:
        report.status = "clarification_required"
        report.terminal_reason = "clarification_requested"
        report.clarification = AskUser(
            question="Which event topic should the integration consume?", missing_fact="Intended customer event topic",
            allowed_choices=["customer.created", "customer.updated"],
        )
        report.summary = report.clarification.question
        return report, 0, 0, None

    snapshot, setup_requests = fixture.capture()
    if snapshot.requests:
        report.citations.append(Evidence(evidence_ref=snapshot.request_ref(0), observed_via="get_request_details"))
    if snapshot.deliveries:
        report.citations.append(Evidence(evidence_ref=snapshot.delivery_ref(0), observed_via="inspect_event_delivery"))

    cached = None
    checks = None
    retrieval_queries = 0
    try:
        if baseline == "deterministic":
            # Check the saved client with the same independent outcome checks used by trials.
            checks = verify_run(fixture, fixture.config, public.intended_event, public.api_version, limits)
            cached = BaselineEvidence(baseline_revision=fixture.revision, fixture_version=fixture.fixture_version, checks=checks)
            report.action_trace.append(TraceEntry(action="check_saved_configuration", outcome="passed" if checks.passed else "failed"))
            if checks.passed and report.citations:
                report.status, report.terminal_reason = "diagnosed", "diagnosis_accepted"
                report.summary = "The saved configuration passed the contract, request sequence, and output checks."
                return report, setup_requests, retrieval_queries, checks
            upstream = next((row for row in snapshot.requests if row.status in (403, 429, 503)), None)
            if upstream is not None:
                report.citations.append(Evidence(
                    evidence_ref=snapshot.request_ref(snapshot.requests.index(upstream)), observed_via="get_request_details",
                ))
                report.status, report.terminal_reason = "diagnosed", "diagnosis_accepted"
                report.summary = f"The observed endpoint {upstream.route} returned HTTP {upstream.status}. Escalate the service failure."
                return report, setup_requests, retrieval_queries, checks

        if not report.citations or (fixture.fixture == "events" and not snapshot.deliveries):
            return report, setup_requests, retrieval_queries, checks
        for change in candidate_changes(fixture, public, baseline):
            if limits.trials >= limits.settings.max_trials:
                break
            action = ProposeConfigPatch(
                base_config_revision=fixture.revision, changes=[change],
                evidence_refs=list(dict.fromkeys(item.evidence_ref for item in report.citations)),
                explanation=(
                    _deterministic_explanation(change)
                    if baseline == "deterministic" else "Test the next value in the fixed candidate enumeration."
                ),
                expected_effect="The exact candidate passes the shared lab outcome and regression checks.",
            )
            try:
                proposal, config = prepare_proposal(
                    action, fixture, run_ref=context.run_ref, snapshot_id=corpus.snapshot_id,
                    required_version=public.api_version, intended_event=public.intended_event,
                )
            except ProposalRejected:
                continue
            if retrieval_queries == 0:
                docs = corpus.search(public.evidence_plan.documentation_query, ("public",), public.api_version)
                retrieval_queries += 1
                for hit in [chunk for chunk in docs if chunk.api_version == public.api_version][:1]:
                    report.citations.append(Evidence(
                        evidence_ref=hit.chunk_id, observed_via="search_docs",
                        document=DocumentCitation(
                            chunk_id=hit.chunk_id, snapshot_id=hit.snapshot_id, api_version=public.api_version,
                            source_path=hit.source_path, source_revision=hit.source_revision,
                            section_anchor=hit.section_anchor,
                        ),
                    ))
            proposal = proposal.model_copy(update={
                "evidence_refs": tuple(dict.fromkeys(item.evidence_ref for item in report.citations)),
            })
            limits.reserve_trial()
            trial = run_trial(proposal, config, fixture, public.intended_event, public.api_version, limits, cached)
            report.proposals.append(proposal)
            report.trials.append(trial)
            report.action_trace.append(TraceEntry(action="propose_config_patch", outcome="accepted"))
            report.action_trace.append(TraceEntry(action="verify_candidate", outcome=trial.outcome))
            if trial.outcome == "passed":
                report.status, report.terminal_reason = "candidate_ready_for_review", "candidate_ready"
                report.summary = "The isolated candidate passed the shared trial checks."
                break
            if trial.outcome in ("budget_exhausted", "deadline_exhausted"):
                report.terminal_reason = trial.outcome
                break
            if trial.baseline is not None:
                cached = BaselineEvidence(
                    baseline_revision=fixture.revision, fixture_version=fixture.fixture_version, checks=trial.baseline,
                )
    except ProbeFailure as error:
        report.terminal_reason = "deadline_exhausted" if error.args == ("deadline_exhausted",) else "budget_exhausted"
    finally:
        report.counters = Counters(
            lab_http_attempts_reserved=limits.lab_requests, trial_attempts=limits.trials,
            trial_http_attempts=sum(trial.http_attempts for trial in report.trials),
        )
    return report, setup_requests, retrieval_queries, checks
