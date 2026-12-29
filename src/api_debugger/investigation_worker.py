"""PostgreSQL-backed execution of the seeded, nonbillable investigation."""

import asyncio
from collections.abc import Callable, Iterator
from contextlib import AsyncExitStack, contextmanager, nullcontext
import math
import os
import signal
import threading
import time
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import UUID, uuid4

from google.oauth2.credentials import Credentials
import httpx
from langchain_core.runnables import RunnableConfig
from langgraph.types import Command, StateSnapshot
import psycopg
from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from api_debugger.artifact_storage import TERMINAL_RUN_STATUSES, ArtifactObjectStore
from api_debugger.config import (
    InvestigationConnectionSettings, LiveProbeSettings, OperatorAuthSettings, WorkerRuntimeSettings,
)
from api_debugger.console_views import authorized_run_row
from api_debugger.durable_execution import (
    ApplyOutcome, OperatorPrincipal, apply_approved_proposal, authenticate_operator, submit_candidate_for_review,
)
from api_debugger.execution_database import (
    ExecutionError, execution_connection, load_db_integration_readonly, local_execution_conninfo,
)
from api_debugger.investigation import (
    INVESTIGATION_TOOLS, MAX_SYMPTOM_CHARS, AskUser, Counters, Evidence, EvidenceReceipt,
    FinishInvestigation, InvestigationReport, InvestigationState, PendingTrial, RunContext, TraceEntry,
    build_report, initial_investigation_state, investigation_binding, investigation_graph,
)
from api_debugger.investigation_cli import DemoTransport, demo_settings
from api_debugger.investigation_trial import BaselineEvidence, Proposal, TrialResult
from api_debugger.job_queue import claim_job, complete_job, local_worker_slot, recovery_record, requeue_confirmed_claim
from api_debugger.lab.cases import EventType
from api_debugger.live_probe import LocalAttemptLimits, model_client
from api_debugger.observation_payload import scrub_text
from api_debugger.run_exports import publish_run_export, retry_failed_exports
from api_debugger.schema_bridge import discover_tools, open_mcp_session

if TYPE_CHECKING:
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

CHECKPOINT_TYPES = (
    AskUser, BaselineEvidence, Counters, Evidence, EvidenceReceipt, FinishInvestigation,
    PendingTrial, Proposal, RunContext, TraceEntry, TrialResult,
)


def _build_strict_serializer() -> "JsonPlusSerializer":
    if os.environ.get("LANGGRAPH_STRICT_MSGPACK") != "true":
        raise ExecutionError("STRICT_SERIALIZATION_REQUIRED")
    from langgraph.checkpoint.serde import _msgpack
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    from api_debugger.checkpoint_probe import verify_unregistered_type_blocked

    if not _msgpack.STRICT_MSGPACK_ENABLED:
        raise ExecutionError("STRICT_SERIALIZATION_REQUIRED")
    serializer = JsonPlusSerializer(
        allowed_msgpack_modules=[(cls.__module__, cls.__name__) for cls in CHECKPOINT_TYPES],
    )
    try:
        verify_unregistered_type_blocked(serializer)
    except Exception:
        raise ExecutionError("STRICT_SERIALIZATION_REQUIRED") from None
    return serializer


def validate_checkpoint_schema(conn: Connection[DictRow]) -> None:
    from langgraph.checkpoint.postgres import PostgresSaver

    expected_version = len(PostgresSaver.MIGRATIONS) - 1
    try:
        conn.execute("""
            SELECT r.agent_backend, r.report_version, e.report_object_key, t.reservations, j.recovery_error,
                   o.verification_requests, m.v, c.thread_id, b.channel, w.task_path
            FROM app.integrations, app.integration_revisions, app.runs r,
                 app.run_exports e, app.investigation_threads t, app.jobs j, app.proposals,
                 app.approvals, app.operations o, app.verification_results,
                 app.job_recoveries,
                 app.checkpoint_migrations m, app.checkpoints c,
                 app.checkpoint_blobs b, app.checkpoint_writes w
            LIMIT 0
        """)
        status = conn.execute("""
            SELECT
                (SELECT max(v) FROM app.checkpoint_migrations) AS version,
                has_table_privilege(current_user, 'app.checkpoint_migrations', 'SELECT') AS migrations_select,
                (
                    has_table_privilege(current_user, 'app.checkpoints', 'SELECT')
                    AND has_table_privilege(current_user, 'app.checkpoints', 'INSERT')
                    AND has_table_privilege(current_user, 'app.checkpoints', 'UPDATE')
                    AND has_table_privilege(current_user, 'app.checkpoints', 'DELETE')
                ) AS checkpoints_dml,
                (
                    has_table_privilege(current_user, 'app.checkpoint_blobs', 'SELECT')
                    AND has_table_privilege(current_user, 'app.checkpoint_blobs', 'INSERT')
                    AND has_table_privilege(current_user, 'app.checkpoint_blobs', 'UPDATE')
                    AND has_table_privilege(current_user, 'app.checkpoint_blobs', 'DELETE')
                ) AS blobs_dml,
                (
                    has_table_privilege(current_user, 'app.checkpoint_writes', 'SELECT')
                    AND has_table_privilege(current_user, 'app.checkpoint_writes', 'INSERT')
                    AND has_table_privilege(current_user, 'app.checkpoint_writes', 'UPDATE')
                    AND has_table_privilege(current_user, 'app.checkpoint_writes', 'DELETE')
                ) AS writes_dml
        """).fetchone()
    except psycopg.errors.InsufficientPrivilege:
        raise ExecutionError("DATABASE_PRIVILEGE_REQUIRED") from None
    if status is None or status["version"] is None or int(status["version"]) < expected_version:
        raise ExecutionError("MIGRATION_REQUIRED")
    if not (
        status["migrations_select"]
        and status["checkpoints_dml"]
        and status["blobs_dml"]
        and status["writes_dml"]
    ):
        raise ExecutionError("DATABASE_PRIVILEGE_REQUIRED")


def validate_worker_runtime(
    settings: OperatorAuthSettings,
    credential: SecretStr,
    *,
    connection: Connection[DictRow] | None = None,
) -> tuple[OperatorPrincipal, WorkerRuntimeSettings]:
    principal = authenticate_operator(credential, settings)
    runtime_settings = (
        settings
        if isinstance(settings, WorkerRuntimeSettings)
        else WorkerRuntimeSettings.from_operator_settings(settings)
    )
    _build_strict_serializer()
    if connection is not None:
        validate_checkpoint_schema(connection)
    else:
        with execution_connection(
            settings.database_url, read_only=True, trusted_hosts=settings.postgres_trusted_hosts,
        ) as conn:
            validate_checkpoint_schema(conn)
    return principal, runtime_settings


def enqueue_investigation(
    symptom: str, connection: InvestigationConnectionSettings, settings: OperatorAuthSettings,
    principal: OperatorPrincipal, *, request_connection: Connection[DictRow] | None = None,
    agent_backend: Literal["stub", "live"] | None = None,
) -> str:
    symptom = symptom.strip()
    if not 0 < len(symptom) <= MAX_SYMPTOM_CHARS:
        raise ExecutionError("INVALID_SYMPTOM")
    goal = scrub_text(symptom, tuple(value.get_secret_value() for value in (
        connection.mcp_service_credential, settings.app_operator_credential,
        settings.app_secondary_operator_credential, settings.app_operator_bearer_token,
    ) if value is not None and value.get_secret_value()))
    budget = demo_settings(max_model_turns=4)
    run_ref = f"run-{uuid4().hex}"
    database = (
        execution_connection(settings.database_url, trusted_hosts=settings.postgres_trusted_hosts)
        if request_connection is None else nullcontext(request_connection)
    )
    with database as conn, conn.transaction():
        integration = conn.execute(
            "SELECT * FROM app.integrations WHERE integration_ref = %s FOR SHARE",
            (connection.investigation_integration_ref,),
        ).fetchone()
        if integration is None:
            raise ExecutionError("NOT_FOUND")
        if integration["authorized_scope"] not in principal.allowed_scopes:
            raise ExecutionError("NOT_AUTHORIZED")
        if integration["integration_ref"] != "lab-demo" or integration["fixture"] != "events":
            raise ExecutionError("UNSUPPORTED_DEMO_INTEGRATION")
        if connection.investigation_required_api_version not in (None, integration["required_api_version"]):
            raise ExecutionError("REQUIRED_VERSION_MISMATCH")
        conn.execute(
            """
            INSERT INTO app.runs (
                run_ref, integration_ref, authorized_scope, corpus_snapshot_id, model_id, agent_backend, fixture,
                baseline_revision, required_api_version, expected_event,
                status, terminal_reason, summary, diagnosis_explanation, report
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'queued', '', '', '', '{}')
            """,
            (run_ref, integration["integration_ref"], integration["authorized_scope"], connection.corpus_snapshot_id,
             budget.agent_model_id, agent_backend, integration["fixture"], integration["config_revision"],
             integration["required_api_version"],
             connection.investigation_expected_event),
        )
        conn.execute(
            "INSERT INTO app.investigation_threads (run_ref, goal, budget, remaining_active_seconds) "
            "VALUES (%s, %s, %s, %s)",
            (run_ref, goal, Jsonb(budget.model_dump(mode="json")), budget.max_active_seconds),
        )
        conn.execute("INSERT INTO app.jobs (job_id, run_ref, kind) VALUES (%s, %s, 'start')", (uuid4(), run_ref))
    return run_ref


@contextmanager
def read_queued_run(
    run_ref: str, settings: OperatorAuthSettings, principal: OperatorPrincipal,
) -> Iterator[tuple[Connection[DictRow], DictRow]]:
    with (
        execution_connection(
            settings.database_url, read_only=True, trusted_hosts=settings.postgres_trusted_hosts,
        ) as conn,
        conn.transaction(),
    ):
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        yield conn, authorized_run_row(conn, run_ref, principal)


def investigation_status(
    run_ref: str, settings: OperatorAuthSettings, principal: OperatorPrincipal,
) -> dict:
    with read_queued_run(run_ref, settings, principal) as (conn, run):
        jobs = conn.execute(
            "SELECT job_id, kind, status, worker_id, worker_pid, claim_id, claimed_at, operation_id, recovery_error FROM app.jobs "
            "WHERE run_ref = %s ORDER BY queued_at, job_id",
            (run_ref,),
        ).fetchall()
        operation = conn.execute(
            "SELECT o.final_result FROM app.operations o JOIN app.jobs j USING (operation_id) "
            "WHERE j.run_ref = %s AND o.final_result IS NOT NULL",
            (run_ref,),
        ).fetchone()
    recovery_error = next((job["recovery_error"] for job in jobs if job["recovery_error"]), None)
    return {
        "run_ref": run_ref, "thread_id": run_ref,
        "status": "recovery_required" if recovery_error else run["status"], "question_id": run["question_id"],
        "terminal_reason": run["terminal_reason"], "summary": run["summary"], "report": run["report"],
        "remaining_active_seconds": run["remaining_active_seconds"], "jobs": jobs,
        "apply_outcome": operation["final_result"] if operation else None,
    }


def submit_clarification(
    run_ref: str, question_id: str, event: EventType, settings: OperatorAuthSettings,
    principal: OperatorPrincipal, *, request_connection: Connection[DictRow] | None = None,
) -> dict:
    database = (
        execution_connection(settings.database_url, trusted_hosts=settings.postgres_trusted_hosts)
        if request_connection is None else nullcontext(request_connection)
    )
    with database as conn, conn.transaction():
        run = authorized_run_row(conn, run_ref, principal, lock=True)
        existing = conn.execute(
            "SELECT job_id, reply, operator_id FROM app.jobs WHERE run_ref = %s AND question_id = %s",
            (run_ref, question_id),
        ).fetchone()
        if existing is not None:
            if existing["reply"] != event or existing["operator_id"] != principal.operator_id:
                raise ExecutionError("CLARIFICATION_CONFLICT")
            return {"run_ref": run_ref, "job_id": existing["job_id"], "reused": True}
        if run["status"] != "clarification_required" or run["question_id"] != question_id:
            raise ExecutionError("STALE_QUESTION")
        question = InvestigationReport.model_validate(run["report"]).clarification
        if (question is None or (question.allowed_choices and event not in question.allowed_choices)
                or run["expected_event"] not in (None, event)):
            raise ExecutionError("INVALID_CLARIFICATION")
        job_id = uuid4()
        conn.execute(
            "INSERT INTO app.jobs (job_id, run_ref, kind, question_id, reply, operator_id) "
            "VALUES (%s, %s, 'clarification', %s, %s, %s)",
            (job_id, run_ref, question_id, event, principal.operator_id),
        )
        conn.execute(
            "UPDATE app.runs SET status = 'queued', updated_at = clock_timestamp() WHERE run_ref = %s", (run_ref,),
        )
    return {"run_ref": run_ref, "job_id": job_id, "reused": False}


def recover_investigation(
    run_ref: str, claim: str, settings: OperatorAuthSettings, principal: OperatorPrincipal,
    *, confirmed_stopped: bool,
) -> dict:
    if not confirmed_stopped:
        raise ExecutionError("STOP_CONFIRMATION_REQUIRED")
    try:
        claim_id = UUID(claim)
    except ValueError:
        raise ExecutionError("INVALID_CLAIM_ID") from None
    with execution_connection(settings.database_url, trusted_hosts=settings.postgres_trusted_hosts) as conn:
        authorized_run_row(conn, run_ref, principal)
        recorded = recovery_record(conn, run_ref, claim_id)
        if recorded is not None:
            return {"status": "queued", "run_ref": run_ref, **recorded, "reused": True}
        with local_worker_slot(conn) as acquired:
            if not acquired:
                raise ExecutionError("WORKER_BUSY")
            with conn.transaction():
                authorized_run_row(conn, run_ref, principal, lock=True)
                recorded = recovery_record(conn, run_ref, claim_id)
                result = recorded if recorded is not None else requeue_confirmed_claim(
                    conn, run_ref, claim_id, principal.operator_id,
                )
    return {"status": "queued", "run_ref": run_ref, **result, "reused": recorded is not None}


RESERVATION_FIELDS = {
    "model_attempts": "model_requests", "mcp_attempts": "tool_calls",
    "lab_http_attempts_reserved": "lab_requests", "trial_attempts": "trials",
    "trial_http_attempts": "trial_http_attempts", "tokens_reserved": "tokens",
    "estimated_cost_reserved_usd": "cost",
    "tokens_charged": "tokens_charged", "estimated_cost_charged_usd": "cost_charged",
}


def _physical_counters(limits: LocalAttemptLimits) -> dict:
    return {field: getattr(limits, attr) for field, attr in RESERVATION_FIELDS.items()}


def _remaining_limits(
    conn: Connection[DictRow], job: DictRow, run: DictRow, budget: LiveProbeSettings,
) -> LocalAttemptLimits:
    def persist(current: LocalAttemptLimits) -> None:
        payload = Counters(**_physical_counters(current)).model_dump(mode="json", include=set(RESERVATION_FIELDS))
        if conn.execute(
            """
            UPDATE app.investigation_threads t SET reservations = %s FROM app.jobs j
            WHERE t.run_ref = j.run_ref AND j.job_id = %s AND j.claim_id = %s AND j.status = 'claimed'
            """,
            (Jsonb(payload), job["job_id"], job["claim_id"]),
        ).rowcount != 1:
            raise ExecutionError("INVALID_JOB_CLAIM")

    limits = LocalAttemptLimits(budget, persist=persist)
    limits.deadline = time.monotonic() + run["remaining_active_seconds"]
    counters = Counters.model_validate(run["reservations"] or run["report"].get("counters", {}))
    counters.tokens_charged = counters.tokens_reserved if counters.tokens_charged is None else counters.tokens_charged
    if counters.estimated_cost_charged_usd is None:
        counters.estimated_cost_charged_usd = counters.estimated_cost_reserved_usd
    for field, attr in RESERVATION_FIELDS.items():
        setattr(limits, attr, getattr(counters, field))
    return limits


def _checkpoint_input(
    before: StateSnapshot, run: DictRow, job: DictRow, approval: DictRow | None, *, recovered: bool,
) -> tuple[bool, InvestigationState | Command | None]:
    """Decide whether to invoke or publish what is already checkpointed."""
    context = RunContext.model_validate(run)
    if not before.values:
        if job["kind"] != "start":
            raise ExecutionError("CHECKPOINT_MISMATCH")
        state = initial_investigation_state(run["goal"], context)
        state["evidence_received"] = []
        return True, state
    saved_context: RunContext = before.values["context"]
    for pin in ("run_ref", "integration_ref", "corpus_snapshot_id", "fixture", "baseline_revision", "model_id", "agent_backend"):
        if getattr(saved_context, pin) != getattr(context, pin):
            raise ExecutionError("CHECKPOINT_MISMATCH")
    if approval is not None and before.next == ("review",) and len(before.interrupts) == 1:
        if before.interrupts[0].value != {key: approval[key] for key in ("proposal_ref", "proposal_revision")}:
            raise ExecutionError("CHECKPOINT_MISMATCH")
        return True, Command(resume=approval["decision"])
    if job["kind"] == "clarification" and before.next == ("clarify",) and len(before.interrupts) == 1:
        if before.interrupts[0].id == job["question_id"]:
            return True, Command(resume=job["reply"])
    if not recovered:
        raise ExecutionError("CHECKPOINT_MISMATCH")
    if approval is not None:
        # The approval was already consumed, or its resume write is pending.
        if before.interrupts or before.next not in ((), ("review",)):
            raise ExecutionError("CHECKPOINT_MISMATCH")
    elif job["kind"] == "clarification" and saved_context.expected_event != job["reply"]:
        if before.interrupts or before.next != ("clarify",):
            raise ExecutionError("CHECKPOINT_MISMATCH")
    if before.interrupts or not before.next:
        return False, None
    return True, None


def _assert_known_operation(
    conn: Connection[DictRow], job: DictRow, run: DictRow, approval: DictRow, *, legacy: bool,
) -> DictRow | None:
    operation_id = job["operation_id"]
    op = conn.execute("SELECT * FROM app.operations WHERE operation_id = %s", (operation_id,)).fetchone()
    revisions = conn.execute(
        "SELECT integration_ref, config_seq, config_revision, config FROM app.integration_revisions "
        "WHERE source_operation_id = %s", (operation_id,),
    ).fetchall()
    verified = conn.execute(
        "SELECT * FROM app.verification_results WHERE operation_id = %s", (operation_id,),
    ).fetchone()
    proposal = conn.execute(
        "SELECT status FROM app.proposals WHERE proposal_ref = %s AND proposal_revision = %s",
        (approval["proposal_ref"], approval["proposal_revision"]),
    ).fetchone()
    if proposal is None:
        raise ExecutionError("MUTATION_OUTCOME_UNKNOWN")
    if op is None or op["status"] in ("pending", "apply_rejected"):
        if revisions or verified is not None or proposal["status"] in ("applied", "verified", "failed_verification"):
            raise ExecutionError("MUTATION_OUTCOME_UNKNOWN")
        if op is not None and (
            op["applied_revision"] is not None
            or (op["status"] == "apply_rejected") != (op["final_result"] is not None)
        ):
            raise ExecutionError("MUTATION_OUTCOME_UNKNOWN")
    else:
        applied = any(
            r["integration_ref"] == run["integration_ref"] and r["config_revision"] == op["applied_revision"]
            and r["config_seq"] == op["applied_seq"] and r["config"] == op["applied_config"]
            for r in revisions
        )
        if not applied or op["apply_result"] is None:
            raise ExecutionError("MUTATION_OUTCOME_UNKNOWN")
        if op["status"] == "applied_pending_verification":
            if legacy:
                raise ExecutionError("RECOVERY_ACCOUNTING_UNKNOWN")
            if verified is not None or op["final_result"] is not None or len(revisions) != 1:
                raise ExecutionError("MUTATION_OUTCOME_UNKNOWN")
        else:
            final = op["final_result"]
            if (verified is None or final is None or verified["verification_ref"] != final.get("verification_ref")
                    or final.get("operation_id") != operation_id or final.get("operation_status") != op["status"]
                    or verified["run_ref"] != run["run_ref"] or verified["integration_ref"] != run["integration_ref"]
                    or verified["verified_revision"] != op["applied_revision"]
                    or verified["passed"] != (op["status"] == "verified_resolved")):
                raise ExecutionError("MUTATION_OUTCOME_UNKNOWN")
    if op is not None and (
        op["run_ref"] != run["run_ref"] or op["integration_ref"] != run["integration_ref"]
        or op["authorized_scope"] != run["authorized_scope"]
        or op["proposal_ref"] != approval["proposal_ref"] or op["proposal_revision"] != approval["proposal_revision"]
    ):
        raise ExecutionError("MUTATION_OUTCOME_UNKNOWN")
    return op


async def _invoke_investigation(
    run: DictRow, job: DictRow, settings: WorkerRuntimeSettings, budget: LiveProbeSettings,
    limits: LocalAttemptLimits, approval: DictRow | None,
    *, recovered: bool, legacy: bool, operation: DictRow | None,
    execute: Callable[[], ApplyOutcome] | None,
) -> tuple[InvestigationReport, str | None, ApplyOutcome | None]:
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    context = RunContext.model_validate(run)
    serializer = _build_strict_serializer()
    config: RunnableConfig = {
        "configurable": {"thread_id": run["run_ref"]},
        "recursion_limit": 3 * budget.max_model_turns + 3,
    }
    async with AsyncExitStack() as stack:
        saver = await stack.enter_async_context(AsyncPostgresSaver.from_conn_string(
            local_execution_conninfo(
                settings.database_url, search_path="app", trusted_hosts=settings.postgres_trusted_hosts,
            ),
            serde=serializer,
        ))
        graph = investigation_graph(None, None, None, budget, limits, context, "", checkpointer=saver)
        before = await graph.aget_state(config)
        invoke, graph_input = _checkpoint_input(before, run, job, approval, recovered=recovered)

        def load_pinned_integration(ref, fixture):
            loaded = load_db_integration_readonly(
                settings.database_url, ref, trusted_hosts=settings.postgres_trusted_hosts,
            )
            if (loaded is None or loaded[0].fixture != fixture
                    or loaded[1]["authorized_scope"] != run["authorized_scope"]):
                raise ExecutionError("INTEGRATION_SCOPE_CHANGED")
            return loaded[0]

        if invoke and approval is None:
            if legacy and before.values:
                raise ExecutionError("RECOVERY_ACCOUNTING_UNKNOWN")
            if time.monotonic() >= limits.deadline:
                state = cast(InvestigationState, before.values or graph_input)
                update = {"terminal_reason": "deadline_exhausted", "accepted_action": None}
                await graph.aupdate_state(config, dict(state) | update, as_node="model")
                return build_report(cast(InvestigationState, dict(state) | update)), None, None
            credential = settings.mcp_service_credential.get_secret_value()
            saved = load_pinned_integration(context.integration_ref, context.fixture)
            async with asyncio.timeout(limits.remaining_timeout()):
                session = await stack.enter_async_context(open_mcp_session(
                    settings.mcp_server_url, budget.probe_request_timeout_seconds,
                    settings.mcp_service_credential,
                ))
                catalog = await discover_tools(session, INVESTIGATION_TOOLS)
            binding = investigation_binding(catalog)
            if (
                binding.integration_ref != context.integration_ref or binding.fixture != context.fixture
                or binding.corpus_snapshot_id != context.corpus_snapshot_id
                or binding.baseline_revision != context.baseline_revision or saved.revision != context.baseline_revision
            ):
                raise ExecutionError("SCOPE_MISMATCH")
            if context.agent_backend not in ("stub", "live"):
                raise ExecutionError("CHECKPOINT_MISMATCH")
            client = (
                model_client(budget)
                if context.agent_backend == "live"
                else model_client(
                    budget, credentials=Credentials(token="nonbillable-local-demo"),
                    transport=httpx.MockTransport(DemoTransport()),
                )
            )
            stack.callback(client.close)
            stack.push_async_callback(client.aio.aclose)

            graph = investigation_graph(
                session, catalog, client, budget, limits, context, credential, saved,
                load_integration=load_pinned_integration, checkpointer=saver,
            )
        if invoke:
            await graph.ainvoke(graph_input, config, durability="sync")
        after = await graph.aget_state(config) if invoke else before
        report = build_report(cast(InvestigationState, after.values))
        pause_node = {
            "clarification_required": ("clarify",), "candidate_ready_for_review": ("review",),
        }.get(report.status, ())
        expected_next = pause_node if approval is None else ()
        if after.next != expected_next or len(after.interrupts) != len(expected_next):
            raise ExecutionError("CHECKPOINT_MISMATCH")
        question_id = after.interrupts[0].id if after.next == ("clarify",) else None
        if question_id is not None and question_id == job["question_id"]:
            raise ExecutionError("CHECKPOINT_MISMATCH")
        if approval is None:
            return report, question_id, None

        tested = report.trials[-1] if report.status == "candidate_ready_for_review" else None
        proposal = next((p for p in report.proposals if tested and p.proposal_ref == tested.proposal_ref), None)
        if (proposal is None or proposal.proposal_ref != approval["proposal_ref"]
                or proposal.proposal_revision != approval["proposal_revision"]
                or after.values.get("review_decision", approval["decision"]) != approval["decision"]):
            raise ExecutionError("CHECKPOINT_MISMATCH")
        stored_marker = after.values.get("execution_outcome")
        if stored_marker is not None and execute is not None:
            final = operation["final_result"] if operation else None
            if final is None or stored_marker != _execution_marker(ApplyOutcome.model_validate(final)):
                raise ExecutionError("MUTATION_OUTCOME_UNKNOWN")
        outcome = await asyncio.to_thread(execute) if execute is not None else None
        if stored_marker is None:
            await graph.aupdate_state(config, {"execution_outcome": _execution_marker(outcome)}, as_node="review")
        return report, None, outcome


def _execution_marker(outcome: ApplyOutcome | None) -> dict:
    if outcome is None:
        return {"status": "diagnosed"}
    return outcome.model_dump(include={"status", "operation_id", "verification_ref"})


def _publish_report(
    conn: Connection[DictRow], job: DictRow, report: InvestigationReport, question_id: str | None,
    remaining: float, settings: OperatorAuthSettings,
) -> None:
    with conn.transaction():
        if report.status == "candidate_ready_for_review":
            submit_candidate_for_review(report, settings, worker_connection=conn)
        else:
            conn.execute(
                """
                UPDATE app.runs SET status = %s, terminal_reason = %s, summary = %s,
                    report = %s, expected_event = %s, report_version = report_version + 1,
                    updated_at = clock_timestamp()
                WHERE run_ref = %s
                """,
                (report.status, report.terminal_reason, report.summary,
                 Jsonb(report.model_dump(mode="json", exclude_none=True)), report.context.expected_event, job["run_ref"]),
            )
        conn.execute(
            "UPDATE app.investigation_threads SET question_id = %s, remaining_active_seconds = %s WHERE run_ref = %s",
            (question_id, remaining, job["run_ref"]),
        )
        complete_job(conn, job)


def run_one_job(
    settings: OperatorAuthSettings,
    credential: SecretStr,
    *,
    artifact_storage: ArtifactObjectStore | None = None,
) -> dict:
    principal, runtime_settings = validate_worker_runtime(settings, credential)
    with (
        execution_connection(settings.database_url, trusted_hosts=settings.postgres_trusted_hosts) as conn,
        local_worker_slot(conn) as acquired,
    ):
        if not acquired:
            raise ExecutionError("WORKER_BUSY")
        job = claim_job(
            conn, uuid4(), principal.allowed_scopes,
            agent_backend=runtime_settings.agent_mode,
            live_settings=runtime_settings.live_settings,
        )
        if job is None:
            return {"status": "idle"}
        run = authorized_run_row(conn, job["run_ref"], principal)
        budget = LiveProbeSettings.model_validate(run["budget"])
        if run["agent_backend"] != runtime_settings.agent_mode:
            raise ExecutionError("CHECKPOINT_MISMATCH")
        if runtime_settings.agent_mode == "live":
            assert runtime_settings.live_settings is not None
            live = runtime_settings.live_settings
            if (
                run["model_id"] != live.agent_model_id
                or budget.agent_model_id != live.agent_model_id
                or budget.agent_model_api_version != live.agent_model_api_version
                or budget.google_cloud_project != live.google_cloud_project
                or budget.google_cloud_location != live.google_cloud_location
            ):
                raise ExecutionError("CHECKPOINT_MISMATCH")
        elif run["model_id"] != "scripted-gemini":
            raise ExecutionError("CHECKPOINT_MISMATCH")
        limits = _remaining_limits(conn, job, run, budget)
        recovery = conn.execute(
            "SELECT worker_pid FROM app.job_recoveries WHERE job_id = %s ORDER BY confirmed_at DESC LIMIT 1",
            (job["job_id"],),
        ).fetchone()
        legacy = recovery is not None and recovery["worker_pid"] is None
        approval = None
        if job["kind"] == "review":
            approval = conn.execute(
                "SELECT a.* FROM app.approvals a JOIN app.proposals p USING (proposal_ref, proposal_revision) "
                "WHERE a.approval_ref = %s AND p.run_ref = %s",
                (job["approval_ref"], job["run_ref"]),
            ).fetchone()
            if approval is None:
                raise ExecutionError("APPROVAL_REQUIRED")
        operation = None
        execute = None
        if approval is not None and approval["decision"] == "approved":
            decision = approval
            apply_settings = (
                settings.model_copy(update={
                    "max_lab_http_requests": budget.max_lab_http_requests,
                    "max_active_seconds": budget.max_active_seconds,
                    "probe_request_timeout_seconds": budget.probe_request_timeout_seconds,
                })
                if runtime_settings.agent_mode == "live"
                else settings
            )

            def apply_review() -> ApplyOutcome:
                return apply_approved_proposal(
                    decision["proposal_ref"], proposal_revision=decision["proposal_revision"],
                    operation_id=job["operation_id"], integration_ref=run["integration_ref"],
                    expected_baseline_revision=decision["baseline_revision"],
                    expected_candidate_fingerprint=decision["candidate_fingerprint"],
                    credential=credential, settings=apply_settings, worker_claim_id=job["claim_id"],
                )

            execute = apply_review
        try:
            if execute is not None and recovery is not None and approval is not None:
                operation = _assert_known_operation(conn, job, run, approval, legacy=legacy)
            report, question_id, outcome = asyncio.run(_invoke_investigation(
                run, job, runtime_settings, budget, limits, approval, recovered=recovery is not None,
                legacy=legacy, operation=operation, execute=execute,
            ))
        except ExecutionError as error:
            if recovery is not None and error.code in (
                "MUTATION_OUTCOME_UNKNOWN", "RECOVERY_ACCOUNTING_UNKNOWN", "CHECKPOINT_MISMATCH", "OPERATION_CONFLICT",
            ):
                conn.execute(
                    "UPDATE app.jobs SET recovery_error = %s WHERE job_id = %s AND claim_id = %s AND status = 'claimed'",
                    (error.code, job["job_id"], job["claim_id"]),
                )
            raise
        except Exception:
            raise ExecutionError("WORKER_INVOCATION_FAILED") from None
        if approval is None:
            report.counters = report.counters.model_copy(update=_physical_counters(limits))
            _publish_report(conn, job, report, question_id, max(0, limits.deadline - time.monotonic()), settings)
        else:
            with conn.transaction():
                if outcome is None:
                    conn.execute(
                        "UPDATE app.runs SET status = 'diagnosed', report_version = report_version + 1, "
                        "updated_at = clock_timestamp() WHERE run_ref = %s",
                        (job["run_ref"],),
                    )
                elif outcome.status == "apply_rejected":
                    conn.execute(
                        "UPDATE app.runs SET status = 'unresolved', terminal_reason = %s, "
                        "report_version = report_version + 1, updated_at = clock_timestamp() WHERE run_ref = %s",
                        (outcome.error_code, job["run_ref"]),
                    )
                else:
                    # The executor stored the reason and summary with the outcome.
                    # A recovery claim can have moved its public status through running.
                    conn.execute(
                        "UPDATE app.runs SET status = %s, resolved_revision = %s, updated_at = clock_timestamp() "
                        "WHERE run_ref = %s",
                        (outcome.status, outcome.verified_revision, job["run_ref"]),
                    )
                complete_job(conn, job)
    status_view = investigation_status(job["run_ref"], settings, principal)
    if (
        runtime_settings.artifact_backend == "gcs"
        and status_view["status"] in TERMINAL_RUN_STATUSES
    ):
        status_view["export"] = publish_run_export(
            job["run_ref"], runtime_settings, principal, store=artifact_storage,
        )
    return status_view


def run_worker_loop(
    settings: OperatorAuthSettings,
    credential: SecretStr,
    *,
    poll_interval: float = 0.5,
    stop_event: threading.Event | None = None,
    install_signal_handlers: bool = True,
    on_ready: Callable[[], None] | None = None,
    on_result: Callable[[dict[str, Any]], None] | None = None,
    max_cycles: int | None = None,
    artifact_storage: ArtifactObjectStore | None = None,
) -> int:
    """Poll for queued jobs with the single-worker service and stop cleanly between jobs."""
    if not math.isfinite(poll_interval) or not 0.05 <= poll_interval <= 60.0:
        raise ExecutionError("INVALID_POLL_INTERVAL")
    principal, runtime_settings = validate_worker_runtime(settings, credential)
    stop = stop_event or threading.Event()
    previous_signals: dict[signal.Signals, Any] = {}
    if install_signal_handlers and threading.current_thread() is threading.main_thread():
        def request_stop(_signum: int, _frame: Any) -> None:
            stop.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            previous_signals[sig] = signal.getsignal(sig)
            signal.signal(sig, request_stop)
    completed = 0
    cycles = 0
    try:
        if on_ready is not None:
            on_ready()
        while not stop.is_set():
            result = (
                run_one_job(settings, credential)
                if artifact_storage is None
                else run_one_job(settings, credential, artifact_storage=artifact_storage)
            )
            cycles += 1
            if result.get("status") != "idle":
                completed += 1
                if on_result is not None:
                    on_result(result)
            elif (
                runtime_settings is not None
                and runtime_settings.artifact_backend == "gcs"
            ):
                retry_failed_exports(runtime_settings, principal, limit=5, store=artifact_storage)
            if max_cycles is not None and cycles >= max_cycles:
                break
            if stop.is_set():
                break
            if result.get("status") == "idle":
                stop.wait(poll_interval)
    finally:
        for sig, handler in previous_signals.items():
            signal.signal(sig, handler)
    return completed
