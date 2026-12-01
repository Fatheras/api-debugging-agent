"""PostgreSQL connections, migrations, checkpoint bootstrap, and integration loading."""

from collections.abc import Collection, Iterator
from contextlib import contextmanager
import os
from pathlib import Path
from typing import Any, Literal, LiteralString, cast

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from api_debugger.config import LOOPBACK_HOSTS
from api_debugger.lab.cases import (
    SEEDS, EventType, FixtureName, SavedIntegration, compute_revision, load_saved_integration,
)
from api_debugger.lab.customer_client import EventSyncConfig

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "deploy" / "postgres"


def resolve_migrations_dir(migrations_dir: Path | None = None) -> Path:
    if migrations_dir is not None:
        return migrations_dir
    if env := os.environ.get("POSTGRES_MIGRATIONS_DIR", "").strip():
        return Path(env)
    return MIGRATIONS_DIR


class ExecutionError(RuntimeError):
    """Fixed error classification without DSNs, credentials, or raw SQL errors."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def local_execution_conninfo(
    url: SecretStr, *, search_path: str = "pg_catalog,app,public", trusted_hosts: Collection[str] = (),
) -> str:
    dsn = url.get_secret_value()
    try:
        options = conninfo_to_dict(dsn)
    except psycopg.Error:
        raise ExecutionError("INVALID_DATABASE_URL") from None
    host = options.get("host")
    allowed = set(LOOPBACK_HOSTS) | {item.lower() for item in trusted_hosts}
    if (
        not isinstance(host, str)
        or not host
        or host.lower() not in allowed
        or "hostaddr" in options
        or "service" in options
        or not options.get("user")
        or not options.get("dbname")
    ):
        raise ExecutionError("INVALID_DATABASE_URL")

    conn_kwargs: dict[str, Any] = {
        "connect_timeout": 3,
        "options": f"-c search_path={search_path}",
    }
    if host.lower() in LOOPBACK_HOSTS:
        conn_kwargs["hostaddr"] = "::1" if host == "::1" else "127.0.0.1"
    return make_conninfo(dsn, **conn_kwargs)


@contextmanager
def execution_connection(
    url: SecretStr, *, read_only: bool = False, trusted_hosts: Collection[str] = (),
) -> Iterator[psycopg.Connection[DictRow]]:
    try:
        conn = psycopg.Connection[DictRow].connect(
            local_execution_conninfo(url, trusted_hosts=trusted_hosts), autocommit=True, row_factory=dict_row,
        )
    except psycopg.Error:
        raise ExecutionError("DATABASE_UNAVAILABLE") from None

    with conn:
        try:
            if read_only:
                conn.execute("SET default_transaction_read_only TO on")
                conn.execute("SET statement_timeout TO '3000ms'")
            yield conn
        except ExecutionError:
            raise
        except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
            raise ExecutionError("MIGRATION_REQUIRED") from None
        except psycopg.Error:
            raise ExecutionError("DATABASE_ERROR") from None


def setup_checkpoint_schema(url: SecretStr, *, trusted_hosts: Collection[str] = ()) -> int:
    """Install or upgrade LangGraph PostgreSQL checkpoint tables in the app schema."""
    from langgraph.checkpoint.postgres import PostgresSaver

    conninfo = local_execution_conninfo(url, search_path="app", trusted_hosts=trusted_hosts)
    try:
        with PostgresSaver.from_conn_string(conninfo) as saver:
            saver.setup()
            return len(saver.MIGRATIONS) - 1
    except psycopg.OperationalError:
        raise ExecutionError("DATABASE_UNAVAILABLE") from None
    except psycopg.Error:
        raise ExecutionError("DATABASE_ERROR") from None


def apply_durable_execution_migrations(
    url: SecretStr, *, include_corpus: bool = False, trusted_hosts: Collection[str] = (),
    migrations_dir: Path | None = None,
) -> dict[str, object]:
    sql_dir = resolve_migrations_dir(migrations_dir)
    if not sql_dir.is_dir():
        raise ExecutionError("MIGRATION_FILES_UNAVAILABLE")
    applied: list[str] = []
    with execution_connection(url, trusted_hosts=trusted_hosts) as conn:
        has_vector = conn.execute(
            "SELECT 1 FROM pg_extension WHERE extname = 'vector'",
        ).fetchone() is not None
        if include_corpus or has_vector:
            corpus_sql = sql_dir / "002-corpus.sql"
            try:
                statement = corpus_sql.read_text()
            except OSError:
                raise ExecutionError("MIGRATION_FILES_UNAVAILABLE") from None
            conn.execute(cast(LiteralString, statement))
            applied.append(corpus_sql.name)
        for name in (
            "003-durable-execution.sql", "004-investigation-queue.sql", "005-confirmed-stop.sql",
            "006-console-requests.sql", "007-worker-backend.sql", "008-gcs-exports.sql",
        ):
            try:
                statement = (sql_dir / name).read_text()
            except OSError:
                raise ExecutionError("MIGRATION_FILES_UNAVAILABLE") from None
            conn.execute(cast(LiteralString, statement))
            applied.append(name)
    checkpoint_version = setup_checkpoint_schema(url, trusted_hosts=trusted_hosts)
    applied.append("langgraph-checkpoint-postgres")
    return {
        "status": "passed",
        "migrations_applied": applied,
        "checkpoint_schema_version": checkpoint_version,
    }


def insert_seeded_integration(
    conn: psycopg.Connection[DictRow], saved: SavedIntegration, *,
    authorized_scope: str, expected_event: EventType | None,
) -> None:
    """Insert a new sandbox integration and its first revision in the caller's transaction."""
    config = Jsonb(saved.config.model_dump(mode="json"))
    conn.execute(
        """
        INSERT INTO app.integrations (
            integration_ref, authorized_scope, fixture, fixture_version, seed,
            required_api_version, expected_event, config, config_seq, config_revision
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1, %s)
        """,
        (saved.integration_ref, authorized_scope, saved.fixture, saved.fixture_version, saved.seed,
         saved.config.pagination.api_version, expected_event, config, saved.revision),
    )
    conn.execute(
        """
        INSERT INTO app.integration_revisions
        (integration_ref, config_seq, config_revision, fixture_version, config, source_operation_id)
        VALUES (%s, 1, %s, %s, %s, NULL)
        """,
        (saved.integration_ref, saved.revision, saved.fixture_version, config),
    )


def seed_integration(
    url: SecretStr,
    integration_ref: str,
    fixture: FixtureName,
    *,
    authorized_scope: str = "primary",
    expected_event: EventType | None = None,
    required_api_version: Literal["v1", "v2"] | None = None,
    reset: bool = False,
    trusted_hosts: Collection[str] = (),
) -> dict[str, object]:
    if integration_ref not in SEEDS:
        raise ExecutionError("UNKNOWN_INTEGRATION")
    base = load_saved_integration(integration_ref, fixture)
    req_version = required_api_version or base.config.pagination.api_version
    if req_version != base.config.pagination.api_version:
        raise ExecutionError("REQUIRED_VERSION_MISMATCH")
    config_dict = base.config.model_dump(mode="json")

    with execution_connection(url, trusted_hosts=trusted_hosts) as conn:
        try:
            with conn.transaction():
                existing = conn.execute(
                    "SELECT * FROM app.integrations WHERE integration_ref = %s FOR UPDATE",
                    (integration_ref,),
                ).fetchone()
                if existing is not None:
                    rev1 = compute_revision(integration_ref, base.fixture_version, base.seed, base.config, seq=1)
                    if (
                        not reset
                        and existing["fixture"] == fixture
                        and existing["authorized_scope"] == authorized_scope
                        and existing["required_api_version"] == req_version
                        and existing["expected_event"] == expected_event
                        and existing["config_seq"] == 1
                        and existing["config_revision"] == rev1
                    ):
                        return {
                            "status": "passed",
                            "integration_ref": integration_ref,
                            "authorized_scope": authorized_scope,
                            "fixture": fixture,
                            "fixture_version": base.fixture_version,
                            "config_seq": 1,
                            "config_revision": rev1,
                            "reused": True,
                        }
                    if not reset:
                        raise ExecutionError("INTEGRATION_ALREADY_EXISTS")
                    new_seq = int(existing["config_seq"]) + 1
                    new_rev = compute_revision(
                        integration_ref, base.fixture_version, base.seed, base.config, seq=new_seq,
                    )
                    conn.execute(
                        """
                        UPDATE app.integrations
                        SET authorized_scope = %s,
                            fixture = %s,
                            fixture_version = %s,
                            seed = %s,
                            required_api_version = %s,
                            expected_event = %s,
                            config = %s,
                            config_seq = %s,
                            config_revision = %s,
                            updated_at = clock_timestamp()
                        WHERE integration_ref = %s
                        """,
                        (
                            authorized_scope, fixture, base.fixture_version, base.seed,
                            req_version, expected_event, Jsonb(config_dict),
                            new_seq, new_rev, integration_ref,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO app.integration_revisions
                        (integration_ref, config_seq, config_revision, fixture_version, config, source_operation_id)
                        VALUES (%s, %s, %s, %s, %s, NULL)
                        """,
                        (integration_ref, new_seq, new_rev, base.fixture_version, Jsonb(config_dict)),
                    )
                    return {
                        "status": "passed",
                        "integration_ref": integration_ref,
                        "authorized_scope": authorized_scope,
                        "fixture": fixture,
                        "fixture_version": base.fixture_version,
                        "config_seq": new_seq,
                        "config_revision": new_rev,
                        "reused": False,
                        "reset": True,
                    }

                insert_seeded_integration(conn, base, authorized_scope=authorized_scope, expected_event=expected_event)
                return {
                    "status": "passed",
                    "integration_ref": integration_ref,
                    "authorized_scope": authorized_scope,
                    "fixture": fixture,
                    "fixture_version": base.fixture_version,
                    "config_seq": 1,
                    "config_revision": base.revision,
                    "reused": False,
                }
        except psycopg.errors.UndefinedTable:
            raise ExecutionError("MIGRATION_REQUIRED") from None


def load_db_integration_readonly(
    url: SecretStr, integration_ref: str, *, trusted_hosts: Collection[str] = (),
) -> tuple[SavedIntegration, dict[str, Any]] | None:
    try:
        with execution_connection(url, read_only=True, trusted_hosts=trusted_hosts) as conn:
            row = conn.execute(
                "SELECT * FROM app.integrations WHERE integration_ref = %s",
                (integration_ref,),
            ).fetchone()
    except ExecutionError as error:
        if error.code == "MIGRATION_REQUIRED":
            return None
        raise
    if row is None:
        return None
    config = EventSyncConfig.model_validate(row["config"])
    saved = SavedIntegration(
        integration_ref=row["integration_ref"],
        fixture=row["fixture"],
        seed=int(row["seed"]),
        config=config,
        revision_override=row["config_revision"],
    )
    return saved, row


def load_runtime_integration(
    integration_ref: str,
    fixture: FixtureName,
    database_url: SecretStr | None = None,
    *,
    trusted_hosts: Collection[str] = (),
) -> SavedIntegration:
    """Read-only saved integration loader shared by serve-mcp and investigate."""
    if database_url is None:
        return load_saved_integration(integration_ref, fixture)
    loaded = load_db_integration_readonly(database_url, integration_ref, trusted_hosts=trusted_hosts)
    if loaded is None:
        return load_saved_integration(integration_ref, fixture)
    saved, _ = loaded
    if saved.fixture != fixture:
        raise ValueError("integration fixture mismatch")
    return saved
