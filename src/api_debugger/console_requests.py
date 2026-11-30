"""Record successful console submissions in the same transaction as their effects."""

from collections.abc import Callable
from typing import Any

from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from api_debugger.config import OperatorAuthSettings
from api_debugger.durable_execution import OperatorPrincipal
from api_debugger.execution_database import ExecutionError, execution_connection
from api_debugger.investigation_worker import authorized_run_row
from api_debugger.schema_bridge import fingerprint


def submit_once(
    settings: OperatorAuthSettings,
    principal: OperatorPrincipal,
    key: str,
    action: str,
    payload: dict[str, Any],
    submit: Callable[[Connection[DictRow]], dict[str, Any]],
    *,
    run_ref: str | None = None,
) -> dict[str, Any]:
    identity = (principal.operator_id, fingerprint(key))
    request_fingerprint = fingerprint([action, run_ref, payload])
    failure: ExecutionError | None = None
    with execution_connection(settings.database_url, trusted_hosts=settings.postgres_trusted_hosts) as conn, conn.transaction():
        conn.execute("SET LOCAL statement_timeout = '3000ms'")
        if run_ref is not None:
            authorized_run_row(conn, run_ref, principal)
        inserted = conn.execute(
            """
            INSERT INTO app.console_requests (operator_id, request_key_hash, request_fingerprint)
            VALUES (%s, %s, %s) ON CONFLICT (operator_id, request_key_hash) DO NOTHING
            """,
            (*identity, request_fingerprint),
        ).rowcount
        if not inserted:
            prior = conn.execute(
                """
                SELECT request_fingerprint, response FROM app.console_requests
                WHERE operator_id = %s AND request_key_hash = %s
                """,
                identity,
            ).fetchone()
            assert prior is not None and prior["response"] is not None
            authorized_run_row(conn, prior["response"]["run_ref"], principal)
            if prior["request_fingerprint"] != request_fingerprint:
                raise ExecutionError("REQUEST_KEY_CONFLICT")
            return prior["response"] | {"reused": True}

        try:
            result = submit(conn)
        except ExecutionError as error:
            # The service rolls back its failed savepoint or records a stale proposal.
            # Release the key so only a committed submission can be replayed.
            conn.execute(
                "DELETE FROM app.console_requests WHERE operator_id = %s AND request_key_hash = %s",
                identity,
            )
            failure = error
        else:
            conn.execute(
                """
                UPDATE app.console_requests SET response = %s
                WHERE operator_id = %s AND request_key_hash = %s
                """,
                (Jsonb(result), *identity),
            )
            return result
    assert failure is not None
    raise failure
