"""Short PostgreSQL claim and completion transactions for investigation jobs."""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.rows import DictRow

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


def claim_job(conn: Connection[DictRow], worker_id: UUID, scopes: tuple[str, ...]) -> DictRow | None:
    with conn.transaction():
        job = conn.execute(
            """
            SELECT j.job_id FROM app.jobs j JOIN app.runs r USING (run_ref)
            WHERE j.status = 'queued' AND r.authorized_scope = ANY(%s)
            ORDER BY j.queued_at, j.job_id
            LIMIT 1 FOR UPDATE OF j SKIP LOCKED
            """,
            (list(scopes),),
        ).fetchone()
        if job is None:
            return None
        claimed = conn.execute(
            """
            UPDATE app.jobs
            SET status = 'claimed', worker_id = %s, claim_id = %s, claimed_at = clock_timestamp()
            WHERE job_id = %s RETURNING *
            """,
            (worker_id, uuid4(), job["job_id"]),
        ).fetchone()
        assert claimed is not None
        if conn.execute(
            "UPDATE app.runs SET status = 'running', updated_at = clock_timestamp() "
            "WHERE run_ref = %s AND status = 'queued'",
            (claimed["run_ref"],),
        ).rowcount != 1:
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
