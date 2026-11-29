"""Run the versioned comparison and optionally apply candidates in an eval database."""

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import time
from typing import Literal
from uuid import uuid4

from pydantic import Field, SecretStr, TypeAdapter, ValidationError

from api_debugger.config import CommonSettings, CorpusReadSettings, LiveProbeSettings, OperatorAuthSettings
from api_debugger.corpus_retrieval import CorpusRetriever
from api_debugger.durable_execution import (
    apply_approved_proposal, get_proposal_for_review, record_proposal_decision,
    submit_candidate_for_review, verify_saved_integration,
)
from api_debugger.evaluation_baselines import run_baseline
from api_debugger.evaluation_scoring import (
    WORKFLOWS, Attempt, EvidenceRecord, ReviewAnnotation, SavedRevision, Workflow, case_version, score_attempts,
)
from api_debugger.evaluation_suite import EvaluationCase, EvaluationFixture, EvaluationSuite, Split, build_fixture, load_suite
from api_debugger.execution_database import ExecutionError, execution_connection, insert_seeded_integration
from api_debugger.investigation import InvestigationReport
from api_debugger.lab.cases import SEEDS, config_fingerprint
from api_debugger.live_probe import LocalAttemptLimits
from api_debugger.phase4_smoke import INTEGRATION, run_case, smoke_settings, suite_public
from api_debugger.retrieval_evaluation import compare_retrieval


class EvaluationDatabaseSettings(CommonSettings):
    eval_database_url: SecretStr


class EvaluationReport(EvidenceRecord):
    schema_version: Literal[1] = 1
    suite_version: str
    suite_fingerprint: str
    corpus_snapshot_id: str
    model: dict
    budgets: dict
    trial_count: int = Field(ge=1, le=3)
    apply_enabled: bool
    attempts: list[Attempt]
    retrieval: dict
    review_annotations: list[ReviewAnnotation] = Field(default_factory=list)


def seed_attempt(
    fixture: EvaluationFixture, case: EvaluationCase, url: SecretStr, settings: LiveProbeSettings,
) -> OperatorAuthSettings:
    # The operator and the only integration in its scope both belong to this attempt.
    with execution_connection(url) as conn, conn.transaction():
        insert_seeded_integration(conn, fixture, authorized_scope=fixture.integration_ref, expected_event=case.intended_event)
    return OperatorAuthSettings(
        database_url=url, app_operator_credential=SecretStr(uuid4().hex),
        app_operator_id="evaluation-operator", app_operator_scopes=(fixture.integration_ref,),
        max_active_seconds=settings.max_active_seconds, max_lab_http_requests=settings.max_lab_http_requests,
        probe_request_timeout_seconds=settings.probe_request_timeout_seconds,
    )


def read_saved_revision(settings: OperatorAuthSettings, integration_ref: str) -> SavedRevision:
    with execution_connection(settings.database_url, read_only=True) as conn:
        row = conn.execute(
            """
            SELECT r.config_revision, r.config_seq, r.source_operation_id, r.config
            FROM app.integrations i JOIN app.integration_revisions r USING (integration_ref, config_revision)
            WHERE i.integration_ref = %s AND i.authorized_scope = ANY(%s)
            """,
            (integration_ref, list(settings.app_operator_scopes)),
        ).fetchone()
        if not row:
            raise ExecutionError("EVAL_REVISION_MISSING")
        return SavedRevision(
            revision=row["config_revision"], sequence=row["config_seq"],
            source_operation_id=row["source_operation_id"], config_fingerprint=config_fingerprint(row["config"]),
        )


def apply_attempt(
    attempt: Attempt, fixture: EvaluationFixture, operator: OperatorAuthSettings | None,
) -> Attempt:
    if operator is None:
        return attempt.model_copy(update={"apply_reason": "apply_disabled"})
    report = attempt.investigation
    assert report is not None
    outcome = view = saved = None
    start = time.monotonic()
    if report.status != "candidate_ready_for_review":
        return attempt.model_copy(update={
            "apply_reason": "no_eligible_candidate", "saved_revision": read_saved_revision(operator, fixture.integration_ref),
        })
    try:
        submission = submit_candidate_for_review(report, operator)
        auth = {"credential": operator.app_operator_credential, "settings": operator}
        revision = submission.proposal_revision
        record_proposal_decision(submission.proposal_ref, "approved", proposal_revision=revision, **auth)

        def verify(db_saved, config, topic, version, settings):
            if (db_saved.integration_ref, db_saved.fixture, db_saved.seed) != (
                fixture.integration_ref, fixture.fixture, fixture.seed,
            ):
                raise ExecutionError("EVAL_FIXTURE_MISMATCH")
            # Use the same recipe as the investigation and the actual applied database revision.
            applied = replace(fixture, config=config, revision_override=db_saved.revision)
            return verify_saved_integration(applied, config, topic, version, settings)

        outcome = apply_approved_proposal(
            submission.proposal_ref, proposal_revision=revision, operation_id=f"op-{attempt.attempt_id}",
            integration_ref=fixture.integration_ref, expected_baseline_revision=submission.baseline_revision,
            expected_candidate_fingerprint=submission.candidate_fingerprint, verify_fn=verify, **auth,
        )
        view = get_proposal_for_review(submission.proposal_ref, proposal_revision=revision, **auth)
        saved = read_saved_revision(operator, fixture.integration_ref)
    except ExecutionError as error:
        return attempt.model_copy(update={
            "state": "failed", "error": error.code, "apply_state": "failed", "apply": outcome,
            "review_record": view, "saved_revision": saved, "apply_seconds": round(time.monotonic() - start, 6),
        })
    return attempt.model_copy(update={
        "apply_state": "completed", "apply": outcome, "review_record": view, "saved_revision": saved,
        "apply_seconds": round(time.monotonic() - start, 6),
    })


async def execute_attempt(
    suite: EvaluationSuite, case: EvaluationCase, workflow: Workflow, trial: int,
    corpus: CorpusRetriever, settings: LiveProbeSettings, *, live: bool, database_url: SecretStr | None,
) -> Attempt:
    attempt_id = uuid4().hex
    fixture = build_fixture(suite.fixtures[case.fixture], f"eval-{attempt_id}", seed=SEEDS[INTEGRATION])
    attempt = Attempt(
        attempt_id=attempt_id, case_id=case.id, case_version=case_version(suite, case),
        fixture_version=fixture.fixture_version, category=case.category, split=case.split, workflow=workflow,
        trial=trial, integration_ref=fixture.integration_ref,
    )
    start = time.monotonic()
    try:
        operator = seed_attempt(fixture, case, database_url, settings) if database_url is not None else None
        if workflow in ("adaptive", "fixed"):
            raw = await run_case(case, workflow, corpus, settings, live=live, fixture=fixture)
            attempt = attempt.model_copy(update={
                "investigation": InvestigationReport.model_validate(raw["investigation"]),
                "investigation_seconds": raw["elapsed_seconds"],
                "fixture_setup_http_requests": raw["fixture_setup_http_requests"],
            })
        else:
            limits = LocalAttemptLimits(settings)
            report, setup, retrieval, checks = await asyncio.to_thread(
                run_baseline, fixture, suite_public(case, fixture), corpus, workflow, limits,
            )
            attempt = attempt.model_copy(update={
                "investigation": report, "fixture_setup_http_requests": setup, "direct_retrieval_queries": retrieval,
                "baseline_checks": checks, "investigation_seconds": round(time.monotonic() - start, 6),
            })
        assert attempt.investigation is not None
        if attempt.investigation.terminal_reason in ("mcp_setup_failed", "scope_mismatch", "model_failed"):
            attempt = attempt.model_copy(update={"state": "failed", "error": attempt.investigation.terminal_reason})
        attempt = await asyncio.to_thread(apply_attempt, attempt, fixture, operator)
    except ExecutionError as error:
        attempt = attempt.model_copy(update={"state": "failed", "error": error.code, "apply_reason": "execution_failed"})
    except Exception:
        attempt = attempt.model_copy(update={"state": "failed", "error": "EVALUATION_ATTEMPT_FAILED", "apply_reason": "execution_failed"})
    return attempt.model_copy(update={"elapsed_seconds": round(time.monotonic() - start, 6)})


def score_report(suite: EvaluationSuite, report: EvaluationReport) -> dict:
    if report.suite_version != suite.suite_version or report.suite_fingerprint != suite_fingerprint(suite):
        raise ValueError("evaluation suite version mismatch")
    return report.model_dump(mode="json") | score_attempts(suite, report.attempts, report.review_annotations)


def suite_fingerprint(suite: EvaluationSuite) -> str:
    return config_fingerprint(suite.model_dump(mode="json"))


def run_evaluation_cli(
    *, live: bool, apply: bool, ids: list[str] | None, split: Split | None, trials: int, max_runs: int,
) -> int:
    try:
        suite = load_suite()
        selected = suite.select(ids=ids, split=split)
        planned = len(selected) * len(WORKFLOWS) * trials
        if not 1 <= trials <= 3 or max_runs < planned:
            print(json.dumps({"error": "invalid_trial_count_or_run_cap", "planned_runs": planned}))
            return 1
        settings = smoke_settings(live=live, suite=True)
        database_url = EvaluationDatabaseSettings.from_environment().eval_database_url if apply else None
        corpus = CorpusRetriever(CorpusReadSettings.from_environment())
    except Exception:
        print(json.dumps({"error": "evaluation_setup_failed"}))
        return 1

    async def execute() -> list[Attempt]:
        return [
            await execute_attempt(
                suite, case, workflow, trial, corpus, settings, live=live, database_url=database_url,
            )
            for case in selected for workflow in WORKFLOWS for trial in range(1, trials + 1)
        ]

    attempts = asyncio.run(execute())
    try:
        retrieval = compare_retrieval(corpus)
    except Exception:
        retrieval = {"status": "failed", "error": "retrieval_evaluation_failed", "snapshot_id": corpus.snapshot_id}
    report = EvaluationReport(
        suite_version=suite.suite_version, suite_fingerprint=suite_fingerprint(suite),
        corpus_snapshot_id=corpus.snapshot_id, trial_count=trials, apply_enabled=apply, attempts=attempts,
        model={"id": settings.agent_model_id, "mode": "live" if live else "stub", "api_version": settings.agent_model_api_version},
        budgets={
            "max_runs": max_runs, "model_attempts": settings.max_model_turns, "mcp_attempts": settings.max_tool_calls,
            "lab_http_attempts": settings.max_lab_http_requests, "trials": settings.max_trials,
            "tokens": settings.max_run_tokens, "output_tokens": settings.max_model_output_tokens,
            "input_token_allowance": settings.probe_input_token_allowance,
            "estimated_cost_usd": str(settings.max_estimated_run_cost), "pricing_revision": settings.probe_pricing_revision,
            "active_seconds": settings.max_active_seconds, "request_timeout_seconds": settings.probe_request_timeout_seconds,
            "transport_attempts_per_decision": 1,
            "verification": {"lab_http_attempts": settings.max_lab_http_requests, "active_seconds": settings.max_active_seconds},
        },
        retrieval=retrieval,
    )
    print(json.dumps(score_report(suite, report), sort_keys=True))
    return int(retrieval.get("status") == "failed" or any(attempt.state == "failed" for attempt in attempts))


def score_evaluation_cli(report_path: Path, reviews_path: Path | None) -> int:
    try:
        # Allow the derived summary from a previous scoring pass and recompute it.
        data = json.loads(report_path.read_bytes())
        for field in ("summary", "per_attempt"):
            data.pop(field, None)
        report = EvaluationReport.model_validate(data)
        if reviews_path is not None:
            annotations = TypeAdapter(list[ReviewAnnotation]).validate_json(reviews_path.read_bytes())
            report = report.model_copy(update={"review_annotations": annotations})
        result = score_report(load_suite(), report)
    except (OSError, ValueError, AttributeError, ValidationError):
        print(json.dumps({"error": "invalid_evaluation_report_or_reviews"}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0
