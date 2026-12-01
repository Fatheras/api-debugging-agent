"""Operator and migration CLI commands for durable proposal review and execution."""

from argparse import Namespace
from collections.abc import Callable
import json
from pathlib import Path
import sys
from typing import Literal

from pydantic import SecretStr, ValidationError
from pydantic_settings import SettingsError

from api_debugger.config import (
    ExecutionDatabaseSettings, OperatorAuthSettings, OperatorDatabaseSettings,
    WorkerRuntimeSettings, safe_validation_errors,
)
from api_debugger.durable_execution import (
    Decision, apply_approved_proposal, get_proposal_for_review, list_review_proposals,
    record_proposal_decision, submit_candidate_for_review,
)
from api_debugger.execution_database import (
    ExecutionError, apply_durable_execution_migrations, seed_integration,
)
from api_debugger.investigation import InvestigationReport
from api_debugger.lab.cases import EventType, FixtureName


def _run_json_cli(fn: Callable[[], tuple[str, int]]) -> int:
    try:
        output, code = fn()
    except ValidationError as error:
        print(json.dumps({"status": "failed", "error": "invalid_configuration", "fields": safe_validation_errors(error)}))
        return 1
    except SettingsError:
        print(json.dumps({
            "status": "failed",
            "error": "invalid_configuration",
            "fields": [{"field": "$", "type": "settings_error"}],
        }))
        return 1
    except ExecutionError as error:
        print(json.dumps({"status": "failed", "error": error.code}))
        return 1
    print(output)
    return code


def _operator_context() -> tuple[OperatorAuthSettings, SecretStr]:
    settings = OperatorAuthSettings.from_environment()
    return settings, (settings.app_operator_bearer_token or settings.app_operator_credential)


def _worker_context() -> tuple[WorkerRuntimeSettings, SecretStr]:
    settings = WorkerRuntimeSettings.from_environment()
    return settings, (settings.app_operator_bearer_token or settings.app_operator_credential)


def run_db_migrate_cli(*, include_corpus: bool = False) -> int:
    def action() -> tuple[str, int]:
        settings = OperatorDatabaseSettings.from_environment()
        result = apply_durable_execution_migrations(
            settings.operator_database_url, include_corpus=include_corpus,
            trusted_hosts=settings.postgres_trusted_hosts,
            migrations_dir=settings.postgres_migrations_dir,
        )
        return json.dumps(result, sort_keys=True), 0

    return _run_json_cli(action)


def run_seed_integration_cli(
    integration_ref: str,
    fixture: FixtureName,
    *,
    scope: str = "primary",
    expected_event: EventType | None = None,
    required_version: Literal["v1", "v2"] | None = None,
    reset: bool = False,
) -> int:
    def action() -> tuple[str, int]:
        settings = OperatorDatabaseSettings.from_environment()
        result = seed_integration(
            settings.operator_database_url, integration_ref, fixture,
            authorized_scope=scope, expected_event=expected_event,
            required_api_version=required_version, reset=reset,
            trusted_hosts=settings.postgres_trusted_hosts,
        )
        return json.dumps(result, sort_keys=True), 0

    return _run_json_cli(action)


def run_review_submit_cli(report_path: str) -> int:
    def action() -> tuple[str, int]:
        settings = ExecutionDatabaseSettings.from_environment()
        try:
            raw = sys.stdin.read() if report_path == "-" else Path(report_path).read_text(encoding="utf-8")
            report = InvestigationReport.model_validate_json(raw)
        except (OSError, UnicodeDecodeError, ValueError):
            raise ExecutionError("INVALID_INVESTIGATION_REPORT") from None
        result = submit_candidate_for_review(report, settings)
        return result.model_dump_json(exclude_none=True), 0

    return _run_json_cli(action)


def run_review_list_cli(*, status: str | None = None, limit: int = 20) -> int:
    def action() -> tuple[str, int]:
        settings, credential = _operator_context()
        rows = list_review_proposals(credential=credential, settings=settings, status=status, limit=limit)
        return json.dumps({"status": "ok", "proposals": rows}, sort_keys=True), 0

    return _run_json_cli(action)


def run_review_show_cli(proposal_ref: str, *, proposal_revision: int = 1) -> int:
    def action() -> tuple[str, int]:
        settings, credential = _operator_context()
        view = get_proposal_for_review(
            proposal_ref, proposal_revision=proposal_revision, credential=credential, settings=settings,
        )
        return view.model_dump_json(exclude_none=True), 0

    return _run_json_cli(action)


def run_review_decision_cli(
    proposal_ref: str,
    decision: Decision,
    *,
    proposal_revision: int = 1,
    reason: str | None = None,
) -> int:
    def action() -> tuple[str, int]:
        settings, credential = _operator_context()
        record = record_proposal_decision(
            proposal_ref, decision, proposal_revision=proposal_revision,
            credential=credential, settings=settings, reason=reason,
        )
        return record.model_dump_json(exclude_none=True), 0

    return _run_json_cli(action)


def run_review_apply_cli(
    proposal_ref: str,
    *,
    proposal_revision: int = 1,
    operation_id: str | None = None,
    integration_ref: str | None = None,
    expected_baseline_revision: str | None = None,
    expected_candidate_fingerprint: str | None = None,
) -> int:
    def action() -> tuple[str, int]:
        settings, credential = _operator_context()
        outcome = apply_approved_proposal(
            proposal_ref, proposal_revision=proposal_revision, operation_id=operation_id,
            integration_ref=integration_ref, expected_baseline_revision=expected_baseline_revision,
            expected_candidate_fingerprint=expected_candidate_fingerprint,
            credential=credential, settings=settings,
        )
        return outcome.model_dump_json(exclude_none=True), int(outcome.status != "resolved_verified")

    return _run_json_cli(action)


def run_queue_cli(args: Namespace) -> int:
    from api_debugger.config import InvestigationConnectionSettings
    from api_debugger.durable_execution import authenticate_operator
    from api_debugger.investigation_worker import (
        enqueue_investigation, investigation_status, recover_investigation, run_one_job, submit_clarification,
    )

    def action() -> tuple[str, int]:
        if args.run_command == "work-once":
            worker_settings, worker_credential = _worker_context()
            result = run_one_job(worker_settings, worker_credential)
            return json.dumps(result, default=str, sort_keys=True), 0
        settings, credential = _operator_context()
        principal = authenticate_operator(credential, settings)
        if args.run_command == "export":
            from api_debugger.run_exports import publish_run_export, retry_failed_exports

            if args.pending:
                results = retry_failed_exports(settings, principal)
                ok = all(item.get("status") == "completed" for item in results)
                return json.dumps({"exports": results}, default=str, sort_keys=True), int(not ok)
            result = publish_run_export(args.run_ref, settings, principal)
            return json.dumps(result, default=str, sort_keys=True), int(result.get("status") != "completed")
        if args.run_command == "enqueue":
            connection = InvestigationConnectionSettings.from_environment()
            run_ref = enqueue_investigation(args.symptom, connection, settings, principal, agent_backend="stub")
            result = {"status": "queued", "run_ref": run_ref, "thread_id": run_ref}
        elif args.run_command == "status":
            result = investigation_status(args.run_ref, settings, principal)
        elif args.run_command == "reply":
            result = submit_clarification(args.run_ref, args.question_id, args.event, settings, principal)
        else:
            result = recover_investigation(
                args.run_ref, args.claim_id, settings, principal, confirmed_stopped=args.confirm_stopped,
            )
        return json.dumps(result, default=str, sort_keys=True), 0

    return _run_json_cli(action)


def run_worker_cli(*, poll_interval: float = 0.5) -> int:
    from api_debugger.investigation_worker import run_worker_loop

    def emit_ready() -> None:
        print(json.dumps({"status": "ready", "poll_interval": poll_interval}, sort_keys=True), flush=True)

    def emit_result(result: dict[str, object]) -> None:
        print(json.dumps({
            "event": "job_completed",
            "run_ref": result.get("run_ref"),
            "status": result.get("status"),
        }, sort_keys=True), flush=True)

    def action() -> tuple[str, int]:
        settings, credential = _worker_context()
        completed = run_worker_loop(
            settings, credential, poll_interval=poll_interval,
            on_ready=emit_ready, on_result=emit_result,
        )
        return json.dumps({"status": "stopped", "jobs_completed": completed}, sort_keys=True), 0

    return _run_json_cli(action)
