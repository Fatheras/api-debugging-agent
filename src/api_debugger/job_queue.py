"""Short PostgreSQL claim and completion transactions for investigation jobs."""

from collections.abc import Iterator
from contextlib import contextmanager
import os
from typing import Literal
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from api_debugger.config import LiveProbeSettings
from api_debugger.execution_database import ExecutionError

# A session lock serializes local workers across processes. It never requeues
# claims, including when PostgreSQL releases the lock on process exit.
WORKER_LOCK_ID = 794592512837


@contextmanager
def local_worker_slot(conn: Connection[DictRow]) -> Iterator[bool]:
    row = conn.execute("SELECT pg_try_advisory_lock(%s) AS acquired", (WORKER_LOCK_ID,)).fetchone()
    assert row is not None
    acquired = row["acquired"]
    try:
        yield acquired
    finally:
        if acquired:
            conn.execute("SELECT pg_advisory_unlock(%s)", (WORKER_LOCK_ID,))


def claim_job(
    conn: Connection[DictRow],
    worker_id: UUID,
    scopes: tuple[str, ...],
    *,
    agent_backend: Literal["stub", "live"] = "stub",
    live_settings: LiveProbeSettings | None = None,
) -> DictRow | None:
    if agent_backend == "live" and live_settings is None:
        raise ExecutionError("INVALID_LIVE_CONFIGURATION")
    target_model_id = live_settings.agent_model_id if live_settings is not None else "scripted-gemini"
    target_api_version = live_settings.agent_model_api_version if live_settings is not None else ""
    target_project = live_settings.google_cloud_project if live_settings is not None else ""
    target_location = live_settings.google_cloud_location if live_settings is not None else ""
    with conn.transaction():
        job = conn.execute(
            """
            SELECT j.job_id, j.kind, j.run_ref, r.agent_backend
            FROM app.jobs j
            JOIN app.runs r USING (run_ref)
            JOIN app.investigation_threads t USING (run_ref)
            WHERE j.status = 'queued'
              AND r.authorized_scope = ANY(%s)
              AND (
                  (r.agent_backend IS NULL AND j.kind = 'start')
                  OR (
                      r.agent_backend = %s
                      AND (
                          (%s = 'stub' AND r.model_id = 'scripted-gemini')
                          OR (
                              %s = 'live'
                              AND r.model_id = %s
                              AND t.budget->>'agent_model_api_version' = %s
                              AND t.budget->>'google_cloud_project' = %s
                              AND t.budget->>'google_cloud_location' = %s
                          )
                      )
                  )
              )
            ORDER BY j.queued_at, j.job_id
            LIMIT 1 FOR UPDATE OF j SKIP LOCKED
            """,
            (
                list(scopes),
                agent_backend,
                agent_backend,
                agent_backend,
                target_model_id,
                target_api_version,
                target_project,
                target_location,
            ),
        ).fetchone()
        if job is None:
            return None
        claimed = conn.execute(
            """
            UPDATE app.jobs
            SET status = 'claimed', worker_id = %s, claim_id = %s, worker_pid = %s, claimed_at = clock_timestamp()
            WHERE job_id = %s RETURNING *
            """,
            (worker_id, uuid4(), os.getpid(), job["job_id"]),
        ).fetchone()
        assert claimed is not None
        if job["agent_backend"] is None:
            if agent_backend == "live":
                assert live_settings is not None
                updated = conn.execute(
                    "UPDATE app.runs SET status = 'running', agent_backend = 'live', model_id = %s, "
                    "updated_at = clock_timestamp() WHERE run_ref = %s AND status = 'queued'",
                    (live_settings.agent_model_id, claimed["run_ref"]),
                ).rowcount
                conn.execute(
                    "UPDATE app.investigation_threads SET budget = %s, remaining_active_seconds = %s "
                    "WHERE run_ref = %s",
                    (
                        Jsonb(live_settings.model_dump(mode="json")),
                        live_settings.max_active_seconds,
                        claimed["run_ref"],
                    ),
                )
            else:
                updated = conn.execute(
                    "UPDATE app.runs SET status = 'running', agent_backend = 'stub', "
                    "updated_at = clock_timestamp() WHERE run_ref = %s AND status = 'queued'",
                    (claimed["run_ref"],),
                ).rowcount
        else:
            updated = conn.execute(
                "UPDATE app.runs SET status = 'running', updated_at = clock_timestamp() "
                "WHERE run_ref = %s AND status = 'queued'",
                (claimed["run_ref"],),
            ).rowcount
        if updated != 1:
            raise ExecutionError("INVALID_RUN_STATE")
        return claimed


def complete_job(conn: Connection[DictRow], job: DictRow) -> None:
    if conn.execute(
        "UPDATE app.jobs SET status = 'completed', completed_at = clock_timestamp() "
        "WHERE job_id = %s AND claim_id = %s AND status = 'claimed'",
        (job["job_id"], job["claim_id"]),
    ).rowcount != 1:
        raise ExecutionError("INVALID_JOB_CLAIM")


def queue_review_resume(
    conn: Connection[DictRow], run_ref: str, approval_ref: str, *, approved: bool,
) -> None:
    conn.execute(
        "INSERT INTO app.jobs (job_id, run_ref, kind, approval_ref, operation_id) "
        "VALUES (%s, %s, 'review', %s, %s)",
        (uuid4(), run_ref, approval_ref, f"op-{uuid4().hex}" if approved else None),
    )
    conn.execute(
        "UPDATE app.runs SET status = 'queued', updated_at = clock_timestamp() WHERE run_ref = %s",
        (run_ref,),
    )


def recovery_record(conn: Connection[DictRow], run_ref: str, claim_id: UUID) -> DictRow | None:
    return conn.execute(
        """
        SELECT r.claim_id, r.job_id, r.worker_id, r.worker_pid, r.operator_id, r.confirmed_at
        FROM app.job_recoveries r JOIN app.jobs j USING (job_id)
        WHERE j.run_ref = %s AND r.claim_id = %s
        """,
        (run_ref, claim_id),
    ).fetchone()


def requeue_confirmed_claim(
    conn: Connection[DictRow], run_ref: str, claim_id: UUID, operator_id: str,
) -> DictRow:
    job = conn.execute(
        "SELECT * FROM app.jobs WHERE run_ref = %s AND claim_id = %s AND status = 'claimed' FOR UPDATE",
        (run_ref, claim_id),
    ).fetchone()
    if job is None:
        raise ExecutionError("STALE_CLAIM")
    if job["recovery_error"] is not None:
        raise ExecutionError(job["recovery_error"])
    conn.execute(
        """
        INSERT INTO app.job_recoveries (claim_id, job_id, worker_id, worker_pid, claimed_at, operator_id)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (claim_id, job["job_id"], job["worker_id"], job["worker_pid"], job["claimed_at"], operator_id),
    )
    if job["kind"] != "review":
        # Actual stop time may be unknown. Charge through confirmation and
        # freeze the remaining allowance while the recovered job is queued.
        conn.execute(
            """
            UPDATE app.investigation_threads SET remaining_active_seconds = greatest(
                0, remaining_active_seconds - greatest(0, extract(epoch FROM (r.confirmed_at - r.claimed_at)))
            )
            FROM app.job_recoveries r WHERE investigation_threads.run_ref = %s AND r.claim_id = %s
            """,
            (run_ref, claim_id),
        )
    conn.execute(
        """
        UPDATE app.jobs SET status = 'queued', worker_id = NULL, claim_id = NULL,
            worker_pid = NULL, claimed_at = NULL, queued_at = clock_timestamp()
        WHERE job_id = %s
        """,
        (job["job_id"],),
    )
    conn.execute(
        "UPDATE app.runs SET status = 'queued', updated_at = clock_timestamp() WHERE run_ref = %s",
        (run_ref,),
    )
    record = recovery_record(conn, run_ref, claim_id)
    assert record is not None
    return record
