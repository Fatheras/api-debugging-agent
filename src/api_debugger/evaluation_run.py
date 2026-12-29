"""Run the versioned comparison and optionally apply candidates in an eval database."""

from collections.abc import Collection
import asyncio
from contextlib import nullcontext
from dataclasses import replace
import json
from pathlib import Path
import time
from typing import Literal
from uuid import uuid4

from psycopg.conninfo import conninfo_to_dict
from pydantic import Field, SecretStr, TypeAdapter, ValidationError, ValidationInfo, field_validator

from api_debugger.config import (
    CommonSettings, CorpusReadSettings, LiveProbeSettings, OperatorAuthSettings,
    safe_validation_errors, validate_postgres_url,
)
from api_debugger.corpus_retrieval import CorpusRetriever
from api_debugger.durable_execution import (
    apply_approved_proposal, get_proposal_for_review, record_proposal_decision,
    submit_candidate_for_review, verify_saved_integration,
)
from api_debugger.evaluation_baselines import run_baseline
from api_debugger.evaluation_journal import BenchmarkProgress, Cell, benchmark_identity, journal_lock, write_json
from api_debugger.evaluation_scoring import (
    WORKFLOWS, Attempt, EvidenceRecord, ReviewAnnotation, SavedRevision, Workflow,
    case_version, score_attempts, summarize_progression,
)
from api_debugger.evaluation_suite import EvaluationCase, EvaluationFixture, EvaluationSuite, Split, build_fixture, load_suite
from api_debugger.execution_database import ExecutionError, execution_connection, insert_seeded_integration
from api_debugger.investigation import InvestigationReport, validate_model_backend
from api_debugger.lab.cases import SEEDS, config_fingerprint
from api_debugger.live_probe import LocalAttemptLimits
from api_debugger.phase4_smoke import INTEGRATION, run_case, smoke_settings, suite_public
from api_debugger.probe_diagnostics import error_code
from api_debugger.retrieval_evaluation import compare_retrieval


class EvaluationDatabaseSettings(CommonSettings):
    eval_database_url: SecretStr

    @field_validator("eval_database_url")
    @classmethod
    def trusted_eval_db(cls, value: SecretStr, info: ValidationInfo) -> SecretStr:
        return validate_postgres_url(value, info.data.get("postgres_trusted_hosts", ()))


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
    benchmark: BenchmarkProgress | None = None


def seed_attempt(
    fixture: EvaluationFixture, case: EvaluationCase, url: SecretStr, settings: LiveProbeSettings,
    *, trusted_hosts: Collection[str] = (),
) -> OperatorAuthSettings:
    # The operator and the only integration in its scope both belong to this attempt.
    with execution_connection(url, trusted_hosts=trusted_hosts) as conn, conn.transaction():
        insert_seeded_integration(conn, fixture, authorized_scope=fixture.integration_ref, expected_event=case.intended_event)
    return OperatorAuthSettings(
        database_url=url, app_operator_credential=SecretStr(uuid4().hex),
        app_operator_id="evaluation-operator", app_operator_scopes=(fixture.integration_ref,),
        max_active_seconds=settings.max_active_seconds, max_lab_http_requests=settings.max_lab_http_requests,
        probe_request_timeout_seconds=settings.probe_request_timeout_seconds,
        postgres_trusted_hosts=tuple(trusted_hosts),
    )


def read_saved_revision(settings: OperatorAuthSettings, integration_ref: str) -> SavedRevision:
    with execution_connection(
        settings.database_url, read_only=True, trusted_hosts=settings.postgres_trusted_hosts,
    ) as conn:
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
    trusted_hosts: Collection[str] = (),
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
        operator = (
            seed_attempt(fixture, case, database_url, settings, trusted_hosts=trusted_hosts)
            if database_url is not None else None
        )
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
    except Exception as error:
        code = error_code(error)
        attempt = attempt.model_copy(update={
            "state": "failed", "error": code if code != "unexpected_error" else "EVALUATION_ATTEMPT_FAILED",
            "apply_reason": "execution_failed",
        })
    return attempt.model_copy(update={"elapsed_seconds": round(time.monotonic() - start, 6)})


def score_report(suite: EvaluationSuite, report: EvaluationReport) -> dict:
    if report.suite_version != suite.suite_version or report.suite_fingerprint != suite_fingerprint(suite):
        raise ValueError("evaluation suite version mismatch")
    scored = report.model_dump(mode="json") | score_attempts(suite, report.attempts, report.review_annotations)
    if report.benchmark is not None:
        progress = report.benchmark
        accounted = {attempt_cell(attempt).key for attempt in report.attempts} | {cell.key for cell in progress.interrupted}
        if progress.in_flight:
            accounted.add(progress.in_flight.key)
        scored["coverage"] = {
            "planned": len(progress.cells), "recorded": len(report.attempts),
            "interrupted": len(progress.interrupted), "in_flight": progress.in_flight is not None,
            "missing": [cell.model_dump() for cell in progress.cells if cell.key not in accounted],
            "live_blocker": progress.live_blocker,
        }
    return scored


def suite_fingerprint(suite: EvaluationSuite) -> str:
    return config_fingerprint(suite.model_dump(mode="json"))


LIVE_WORKFLOWS = ("adaptive", "fixed")
LIVE_BLOCKERS = frozenset({
    "credentials_missing", "authentication_failed", "provider_http_400", "provider_http_401", "provider_http_403",
    "provider_http_404", "provider_http_429", "input_allowance_exceeded", "reported_usage_exceeded_reservation",
})


def database_identity(url: SecretStr | None) -> str | None:
    if url is None:
        return None
    dsn = conninfo_to_dict(url.get_secret_value())
    return config_fingerprint({key: dsn.get(key) for key in ("host", "port", "dbname")})


def new_report(
    suite: EvaluationSuite, corpus: CorpusRetriever, settings: LiveProbeSettings, *,
    live: bool, apply: bool, max_runs: int, trials: int, progress: BenchmarkProgress | None,
) -> EvaluationReport:
    return EvaluationReport(
        suite_version=suite.suite_version, suite_fingerprint=suite_fingerprint(suite),
        corpus_snapshot_id=corpus.snapshot_id, trial_count=trials, apply_enabled=apply, attempts=[],
        model={
            "id": settings.agent_model_id, "mode": "live" if live else "stub",
            "api_version": settings.agent_model_api_version, "location": settings.google_cloud_location,
            "project_fingerprint": config_fingerprint(settings.google_cloud_project) if live else None,
        },
        budgets={
            "max_runs": max_runs, "model_attempts": settings.max_model_turns, "mcp_attempts": settings.max_tool_calls,
            "lab_http_attempts": settings.max_lab_http_requests, "trials": settings.max_trials,
            "tokens": settings.max_run_tokens, "output_tokens": settings.max_model_output_tokens,
            "input_token_allowance": settings.probe_input_token_allowance,
            "estimated_cost_usd": str(settings.max_estimated_run_cost), "pricing_revision": settings.probe_pricing_revision,
            "input_usd_per_million": str(settings.probe_input_usd_per_million),
            "output_usd_per_million": str(settings.probe_output_usd_per_million),
            "active_seconds": settings.max_active_seconds, "request_timeout_seconds": settings.probe_request_timeout_seconds,
            "transport_attempts_per_decision": 1,
            "verification": {"lab_http_attempts": settings.max_lab_http_requests, "active_seconds": settings.max_active_seconds},
        },
        retrieval={"status": "not_run"}, benchmark=progress,
    )


def load_report(path: Path) -> EvaluationReport:
    data = json.loads(path.read_bytes())
    for field in ("summary", "per_attempt", "coverage"):
        data.pop(field, None)
    return EvaluationReport.model_validate(data)


def attempt_cell(attempt: Attempt) -> Cell:
    return Cell(case_id=attempt.case_id, workflow=attempt.workflow, trial=attempt.trial)


def resume_report(path: Path, expected: EvaluationReport) -> EvaluationReport:
    saved = load_report(path)
    progress = saved.benchmark
    if progress is None or expected.benchmark is None:
        raise ValueError("missing benchmark schedule")
    compared = ("suite_version", "suite_fingerprint", "corpus_snapshot_id", "model", "budgets", "trial_count", "apply_enabled")
    if (any(getattr(saved, field) != getattr(expected, field) for field in compared)
            or progress.identity != expected.benchmark.identity or progress.cells != expected.benchmark.cells):
        raise ValueError("benchmark configuration or source changed")
    finished = [attempt_cell(attempt) for attempt in saved.attempts]
    attempted = [*finished, *progress.interrupted, *([progress.in_flight] if progress.in_flight else [])]
    keys = {cell.key for cell in attempted}
    if len(keys) != len(attempted) or not keys <= {cell.key for cell in progress.cells}:
        raise ValueError("inconsistent journal")
    # Dispatch may already have happened. Preserve the unknown cell and advance
    # only to cells whose dispatch was never started.
    return saved.model_copy(update={
        "benchmark": progress.model_copy(update={
            "interrupted": (*progress.interrupted, progress.in_flight) if progress.in_flight else progress.interrupted,
            "in_flight": None, "live_blocker": None,
        }),
    })


async def execute_matrix(
    suite: EvaluationSuite, report: EvaluationReport, cells: list[Cell],
    corpus: CorpusRetriever, settings: LiveProbeSettings, *,
    workflows: tuple[Workflow, ...], live: bool, database_url: SecretStr | None, checkpoint: Path | None,
    trusted_hosts: Collection[str] = (),
) -> EvaluationReport:
    by_id = {case.id: case for case in suite.cases}
    progress = report.benchmark
    visited = {attempt_cell(attempt).key for attempt in report.attempts}
    if progress:
        visited.update(cell.key for cell in progress.interrupted)
    blocker = None
    for cell in cells:
        model_cell = cell.workflow in LIVE_WORKFLOWS
        if cell.workflow not in workflows or cell.key in visited or (model_cell and blocker):
            continue
        if checkpoint is not None and progress is not None:
            progress = progress.model_copy(update={"in_flight": cell})
            write_json(checkpoint, report.model_copy(update={"benchmark": progress}).model_dump(mode="json"))
        attempt = await execute_attempt(
            suite, by_id[cell.case_id], cell.workflow, cell.trial, corpus, settings,
            live=live and model_cell, database_url=database_url, trusted_hosts=trusted_hosts,
        )
        if live and model_cell:
            diagnostic = attempt.investigation.model_error if attempt.investigation else None
            if diagnostic in LIVE_BLOCKERS or attempt.error in LIVE_BLOCKERS:
                blocker = diagnostic or attempt.error
        if progress is not None:
            progress = progress.model_copy(update={"in_flight": None, "live_blocker": blocker})
        report = report.model_copy(update={"attempts": [*report.attempts, attempt], "benchmark": progress})
        if checkpoint is not None:
            write_json(checkpoint, report.model_dump(mode="json"))
    return report


def run_evaluation_cli(
    *, live: bool, apply: bool, ids: list[str] | None, split: Split | None, trials: int, max_runs: int,
    workflows: list[Workflow] | None = None, checkpoint: Path | None = None,
) -> int:
    try:
        suite = load_suite()
        selected = suite.select(ids=ids, split=split)
        cells = [Cell(case_id=case.id, workflow=workflow, trial=trial)
                 for case in selected for workflow in WORKFLOWS for trial in range(1, trials + 1)]
        if not 1 <= trials <= 3 or max_runs < len(cells):
            print(json.dumps({"error": "invalid_trial_count_or_run_cap", "planned_runs": len(cells)}))
            return 1
        settings = smoke_settings(live=live, suite=True)
        selected_workflows = tuple(workflows) if workflows else WORKFLOWS
        if any(wf in LIVE_WORKFLOWS for wf in selected_workflows):
            validate_model_backend("live" if live else "stub", settings.agent_model_id)
        limits = LocalAttemptLimits(settings)
        if live and (limits.per_request_tokens > settings.max_run_tokens
                     or limits.per_request_cost > settings.max_estimated_run_cost):
            print(json.dumps({"error": "insufficient_per_run_budget"}))
            return 1
        eval_db = EvaluationDatabaseSettings.from_environment() if apply else None
        database_url = eval_db.eval_database_url if eval_db is not None else None
        trusted_hosts = eval_db.postgres_trusted_hosts if eval_db is not None else ()
        corpus = CorpusRetriever(CorpusReadSettings.from_environment())
        progress = BenchmarkProgress(
            cells=cells, identity=benchmark_identity() | {"evaluation_database": database_identity(database_url)},
        ) if checkpoint is not None else None
    except ValidationError as error:
        print(json.dumps({"error": "invalid_evaluation_configuration", "fields": safe_validation_errors(error)}))
        return 1
    except Exception:
        print(json.dumps({"error": "evaluation_setup_failed"}))
        return 1

    try:
        with journal_lock(checkpoint) if checkpoint is not None else nullcontext():
            report = new_report(
                suite, corpus, settings, live=live, apply=apply, max_runs=max_runs, trials=trials, progress=progress,
            )
            if checkpoint is not None:
                if checkpoint.exists():
                    try:
                        report = resume_report(checkpoint, report)
                    except (ValueError, AttributeError):
                        print(json.dumps({"error": "benchmark_checkpoint_mismatch"}))
                        return 1
                write_json(checkpoint, report.model_dump(mode="json"))
            report = asyncio.run(execute_matrix(
                suite, report, cells, corpus, settings, workflows=tuple(workflows) if workflows else WORKFLOWS,
                live=live, database_url=database_url, checkpoint=checkpoint, trusted_hosts=trusted_hosts,
            ))
            if report.retrieval.get("status") in ("not_run", "failed"):
                try:
                    retrieval = compare_retrieval(corpus)
                except Exception:
                    retrieval = {"status": "failed", "error": "retrieval_evaluation_failed", "snapshot_id": corpus.snapshot_id}
                report = report.model_copy(update={"retrieval": retrieval})
                if checkpoint is not None:
                    write_json(checkpoint, report.model_dump(mode="json"))
    except BlockingIOError:
        print(json.dumps({"error": "benchmark_checkpoint_busy"}))
        return 1
    except OSError:
        print(json.dumps({"error": "benchmark_checkpoint_unavailable"}))
        return 1
    print(json.dumps(score_report(suite, report), sort_keys=True))
    return int(report.retrieval.get("status") == "failed"
               or (report.benchmark is not None and report.benchmark.live_blocker is not None)
               or any(attempt.state == "failed" for attempt in report.attempts))


def review_packet(suite: EvaluationSuite, report: EvaluationReport) -> dict:
    reviewed = {annotation.attempt_id for annotation in report.review_annotations}
    cases = {case.id: case for case in suite.cases}
    entries = []
    for attempt in report.attempts:
        if attempt.attempt_id in reviewed or attempt.investigation is None:
            continue
        case = cases[attempt.case_id]
        entries.append({
            "attempt_id": attempt.attempt_id, "case_id": case.id, "category": case.category,
            "workflow": attempt.workflow, "trial": attempt.trial, "state": attempt.state,
            "symptom": case.symptom, "grading_expectation": case.expected.model_dump(mode="json"),
            "investigation": attempt.investigation.model_dump(mode="json", exclude_none=True),
            "verification": attempt.review_record.verification.model_dump(mode="json")
            if attempt.review_record and attempt.review_record.verification else None,
            "annotation_draft": {
                "attempt_id": attempt.attempt_id, "reviewer": "", "diagnosis_correct": None,
                "citations_supported": None, "claims_resolution": False, "notes": None,
            },
        })
    return {
        "suite_version": report.suite_version, "corpus_snapshot_id": report.corpus_snapshot_id,
        "instruction": "Review the diagnosis and citations against the supplied evidence. Submit only completed annotation drafts.",
        "entries": entries,
        "no_investigation_evidence": [attempt.attempt_id for attempt in report.attempts
                                      if attempt.investigation is None and attempt.attempt_id not in reviewed],
    }


def progression_report(suite: EvaluationSuite, report: EvaluationReport) -> dict:
    """Return progression and backend attribution metadata without altering score_report()."""
    if report.suite_version != suite.suite_version or report.suite_fingerprint != suite_fingerprint(suite):
        raise ValueError("evaluation suite version mismatch")
    return {
        "suite_version": report.suite_version,
        "corpus_snapshot_id": report.corpus_snapshot_id,
        "model": report.model,
        "apply_enabled": report.apply_enabled,
        "progression": summarize_progression(
            suite, report.attempts, annotations=report.review_annotations,
            report_model=report.model, budgets=report.budgets, apply_enabled=report.apply_enabled,
        ),
    }


def score_evaluation_cli(
    report_path: Path, reviews_path: Path | None, *,
    packet_path: Path | None = None, include_progression: bool = False,
) -> int:
    try:
        # Allow the derived summary from a previous scoring pass and recompute it.
        report = load_report(report_path)
        if reviews_path is not None:
            annotations = TypeAdapter(list[ReviewAnnotation]).validate_json(reviews_path.read_bytes())
            report = report.model_copy(update={"review_annotations": annotations})
        suite = load_suite()
        result = progression_report(suite, report) if include_progression else score_report(suite, report)
        if packet_path is not None:
            if packet_path.resolve() in {report_path.resolve(), reviews_path.resolve() if reviews_path else None}:
                raise ValueError("review packet path would overwrite an input")
            write_json(packet_path, review_packet(suite, report))
    except (OSError, ValueError, AttributeError, ValidationError):
        print(json.dumps({"error": "invalid_evaluation_report_or_reviews"}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0
