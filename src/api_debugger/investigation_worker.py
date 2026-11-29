"""PostgreSQL-backed execution of the seeded, nonbillable investigation."""

import asyncio
from contextlib import AsyncExitStack
import time
from typing import cast
from uuid import uuid4

from google.oauth2.credentials import Credentials
import httpx
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.types import Command
from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from api_debugger.config import (
    InvestigationConnectionSettings, InvestigationMCPSettings, LiveProbeSettings, OperatorAuthSettings,
)
from api_debugger.durable_execution import (
    OperatorPrincipal, apply_approved_proposal, authenticate_operator, submit_candidate_for_review,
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
from api_debugger.job_queue import claim_job, complete_job, local_worker_slot
from api_debugger.lab.cases import EventType
from api_debugger.live_probe import LocalAttemptLimits, model_client
from api_debugger.observation_payload import scrub_text
from api_debugger.schema_bridge import discover_tools, open_mcp_session

CHECKPOINT_TYPES = (
    AskUser, BaselineEvidence, Counters, Evidence, EvidenceReceipt, FinishInvestigation,
    PendingTrial, Proposal, RunContext, TraceEntry, TrialResult,
)


def enqueue_investigation(
    symptom: str, connection: InvestigationConnectionSettings, settings: OperatorAuthSettings,
    principal: OperatorPrincipal,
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
    with execution_connection(settings.database_url) as conn, conn.transaction():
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
                run_ref, integration_ref, authorized_scope, corpus_snapshot_id, model_id, fixture,
                baseline_revision, required_api_version, expected_event,
                status, terminal_reason, summary, diagnosis_explanation, report
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'queued', '', '', '', '{}')
            """,
            (run_ref, integration["integration_ref"], integration["authorized_scope"], connection.corpus_snapshot_id,
             budget.agent_model_id, integration["fixture"], integration["config_revision"],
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


def _run_row(
    conn: Connection[DictRow], run_ref: str, principal: OperatorPrincipal, *, lock: bool = False,
) -> DictRow:
    query = """
        SELECT r.*, t.goal, t.budget, t.remaining_active_seconds, t.question_id
        FROM app.runs r JOIN app.investigation_threads t USING (run_ref)
        WHERE r.run_ref = %s
    """
    row = conn.execute(query + " FOR UPDATE OF r" if lock else query, (run_ref,)).fetchone()
    if row is None:
        raise ExecutionError("NOT_FOUND")
    if row["authorized_scope"] not in principal.allowed_scopes:
        raise ExecutionError("NOT_AUTHORIZED")
    return row


def investigation_status(
    run_ref: str, settings: OperatorAuthSettings, principal: OperatorPrincipal,
) -> dict:
    with execution_connection(settings.database_url, read_only=True) as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        run = _run_row(conn, run_ref, principal)
        jobs = conn.execute(
            "SELECT job_id, kind, status, worker_id, claim_id, operation_id FROM app.jobs "
            "WHERE run_ref = %s ORDER BY queued_at, job_id",
            (run_ref,),
        ).fetchall()
        operation = conn.execute(
            "SELECT o.final_result FROM app.operations o JOIN app.jobs j USING (operation_id) "
            "WHERE j.run_ref = %s AND o.final_result IS NOT NULL",
            (run_ref,),
        ).fetchone()
    return {
        "run_ref": run_ref, "thread_id": run_ref, "status": run["status"], "question_id": run["question_id"],
        "terminal_reason": run["terminal_reason"], "summary": run["summary"], "report": run["report"],
        "remaining_active_seconds": run["remaining_active_seconds"], "jobs": jobs,
        "apply_outcome": operation["final_result"] if operation else None,
    }


def submit_clarification(
    run_ref: str, question_id: str, event: EventType, settings: OperatorAuthSettings,
    principal: OperatorPrincipal,
) -> dict:
    with execution_connection(settings.database_url) as conn, conn.transaction():
        run = _run_row(conn, run_ref, principal, lock=True)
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


def _remaining_limits(run: DictRow, budget: LiveProbeSettings) -> LocalAttemptLimits:
    limits = LocalAttemptLimits(budget)
    limits.deadline = time.monotonic() + run["remaining_active_seconds"]
    if run["report"]:
        counters = InvestigationReport.model_validate(run["report"]).counters
        limits.model_requests = counters.model_attempts
        limits.tool_calls = counters.mcp_attempts
        limits.lab_requests = counters.lab_http_attempts_reserved
        limits.trials = counters.trial_attempts
        limits.trial_http_attempts = counters.trial_http_attempts
        limits.tokens = counters.tokens_reserved
        limits.cost = counters.estimated_cost_reserved_usd
    return limits


async def _invoke_investigation(
    run: DictRow, job: DictRow, settings: OperatorAuthSettings, budget: LiveProbeSettings,
    limits: LocalAttemptLimits, approval: DictRow | None,
) -> tuple[InvestigationReport, str | None]:
    context = RunContext.model_validate(run)
    serializer = JsonPlusSerializer(
        allowed_msgpack_modules=[(cls.__module__, cls.__name__) for cls in CHECKPOINT_TYPES],
    )
    config: RunnableConfig = {
        "configurable": {"thread_id": run["run_ref"]},
        "recursion_limit": 3 * budget.max_model_turns + 3,
    }
    async with AsyncExitStack() as stack:
        saver = await stack.enter_async_context(AsyncPostgresSaver.from_conn_string(
            local_execution_conninfo(settings.database_url, search_path="app"), serde=serializer,
        ))
        await saver.setup()
        session = catalog = client = saved = None
        credential = ""

        def load_pinned_integration(ref, fixture):
            loaded = load_db_integration_readonly(settings.database_url, ref)
            if (loaded is None or loaded[0].fixture != fixture
                    or loaded[1]["authorized_scope"] != run["authorized_scope"]):
                raise ExecutionError("INTEGRATION_SCOPE_CHANGED")
            return loaded[0]

        if job["kind"] != "review":
            connection = InvestigationMCPSettings.from_environment()
            credential = connection.mcp_service_credential.get_secret_value()
            saved = load_pinned_integration(context.integration_ref, context.fixture)
            async with asyncio.timeout(limits.remaining_timeout()):
                session = await stack.enter_async_context(open_mcp_session(
                    connection.mcp_server_url, budget.probe_request_timeout_seconds,
                    connection.mcp_service_credential,
                ))
                catalog = await discover_tools(session, INVESTIGATION_TOOLS)
            binding = investigation_binding(catalog)
            if (
                binding.integration_ref != context.integration_ref or binding.fixture != context.fixture
                or binding.corpus_snapshot_id != context.corpus_snapshot_id
                or binding.baseline_revision != context.baseline_revision or saved.revision != context.baseline_revision
            ):
                raise ExecutionError("SCOPE_MISMATCH")
            client = model_client(
                budget, credentials=Credentials(token="nonbillable-local-demo"),
                transport=httpx.MockTransport(DemoTransport()),
            )
            stack.callback(client.close)
            stack.push_async_callback(client.aio.aclose)

        graph = investigation_graph(
            session, catalog, client, budget, limits, context, credential, saved,
            load_integration=load_pinned_integration, checkpointer=saver,
        )
        before = await graph.aget_state(config)
        graph_input: InvestigationState | Command
        if job["kind"] == "start":
            if before.values:
                raise ExecutionError("CHECKPOINT_ALREADY_EXISTS")
            graph_input = initial_investigation_state(run["goal"], context)
        else:
            expected_node = "review" if approval is not None else "clarify"
            if before.next != (expected_node,) or len(before.interrupts) != 1 or before.values["context"].run_ref != run["run_ref"]:
                raise ExecutionError("CHECKPOINT_MISMATCH")
            paused = before.interrupts[0]
            if approval is not None:
                if paused.value != {key: approval[key] for key in ("proposal_ref", "proposal_revision")}:
                    raise ExecutionError("CHECKPOINT_MISMATCH")
                graph_input = Command(resume=approval["decision"])
            else:
                if paused.id != job["question_id"]:
                    raise ExecutionError("CHECKPOINT_MISMATCH")
                graph_input = Command(resume=job["reply"])
        result = await graph.ainvoke(graph_input, config, durability="sync")
        after = await graph.aget_state(config)
        report = build_report(cast(InvestigationState, result))
        pause_node = {
            "clarification_required": ("clarify",), "candidate_ready_for_review": ("review",),
        }.get(report.status, ())
        expected_next = pause_node if approval is None else ()
        if after.next != expected_next or len(after.interrupts) != len(expected_next):
            raise ExecutionError("CHECKPOINT_MISMATCH")
        question_id = after.interrupts[0].id if after.next == ("clarify",) else None
        return report, question_id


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
                    report = %s, expected_event = %s, updated_at = clock_timestamp()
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


def run_one_job(settings: OperatorAuthSettings, credential: SecretStr) -> dict:
    principal = authenticate_operator(credential, settings)
    with execution_connection(settings.database_url) as conn, local_worker_slot(conn) as acquired:
        if not acquired:
            raise ExecutionError("WORKER_BUSY")
        job = claim_job(conn, uuid4(), principal.allowed_scopes)
        if job is None:
            return {"status": "idle"}
        run = _run_row(conn, job["run_ref"], principal)
        budget = LiveProbeSettings.model_validate(run["budget"])
        limits = _remaining_limits(run, budget)
        approval = None
        if job["kind"] == "review":
            approval = conn.execute(
                "SELECT a.* FROM app.approvals a JOIN app.proposals p USING (proposal_ref, proposal_revision) "
                "WHERE a.approval_ref = %s AND p.run_ref = %s",
                (job["approval_ref"], job["run_ref"]),
            ).fetchone()
            if approval is None:
                raise ExecutionError("APPROVAL_REQUIRED")
        try:
            report, question_id = asyncio.run(_invoke_investigation(run, job, settings, budget, limits, approval))
        except ExecutionError:
            raise
        except Exception:
            raise ExecutionError("WORKER_INVOCATION_FAILED") from None
        if approval is None:
            _publish_report(conn, job, report, question_id, max(0, limits.deadline - time.monotonic()), settings)
        else:
            outcome = None
            if approval["decision"] == "approved":
                outcome = apply_approved_proposal(
                    approval["proposal_ref"], proposal_revision=approval["proposal_revision"],
                    operation_id=job["operation_id"], integration_ref=run["integration_ref"],
                    expected_baseline_revision=approval["baseline_revision"],
                    expected_candidate_fingerprint=approval["candidate_fingerprint"],
                    credential=credential, settings=settings, worker_claim_id=job["claim_id"],
                )
            with conn.transaction():
                if outcome is None:
                    conn.execute(
                        "UPDATE app.runs SET status = 'diagnosed', updated_at = clock_timestamp() WHERE run_ref = %s",
                        (job["run_ref"],),
                    )
                elif outcome.status == "apply_rejected":
                    conn.execute(
                        "UPDATE app.runs SET status = 'unresolved', terminal_reason = %s, updated_at = clock_timestamp() "
                        "WHERE run_ref = %s",
                        (outcome.error_code, job["run_ref"]),
                    )
                complete_job(conn, job)
    return investigation_status(job["run_ref"], settings, principal)
