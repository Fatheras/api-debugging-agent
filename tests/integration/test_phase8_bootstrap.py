"""Integration tests for private service networking, checkpoint bootstrap, and runtime roles."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import selectors
import socket
import subprocess
import sys
import threading
import time
from typing import LiteralString, cast
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr
import pytest

from api_debugger.execution_database import seed_integration
from api_debugger.investigation_cli import DEMO_SYMPTOM
from test_console_api import console_server
from test_durable_execution import PRIMARY_OP_TOKEN, _setup_execution_db
from test_observation_mcp import PRIMARY, observation_server

pytestmark = pytest.mark.integration

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "deploy" / "postgres"


def _free_port(host: str = "127.0.0.1") -> int:
    with socket.socket() as probe:
        probe.bind((host, 0))
        return int(probe.getsockname()[1])


@contextmanager
def tcp_forwarder(listen_host: str, target_host: str, target_port: int):
    """Listen only on listen_host so forced 127.0.0.1 connections fail."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((listen_host, 0))
    server.listen(16)
    port = int(server.getsockname()[1])
    stop = threading.Event()
    sockets_lock = threading.Lock()
    active: set[socket.socket] = set()

    def track(sock: socket.socket) -> None:
        with sockets_lock:
            active.add(sock)

    def untrack(sock: socket.socket) -> None:
        with sockets_lock:
            active.discard(sock)
        try:
            sock.close()
        except OSError:
            pass

    def bridge(client: socket.socket) -> None:
        upstream: socket.socket | None = None
        sel = selectors.DefaultSelector()
        try:
            upstream = socket.create_connection((target_host, target_port), timeout=5)
            track(upstream)
            client.setblocking(False)
            upstream.setblocking(False)
            sel.register(client, selectors.EVENT_READ, upstream)
            sel.register(upstream, selectors.EVENT_READ, client)
            while not stop.is_set():
                for key, _ in sel.select(timeout=0.1):
                    src = cast(socket.socket, key.fileobj)
                    dst = cast(socket.socket, key.data)
                    data = src.recv(65536)
                    if not data:
                        return
                    dst.sendall(data)
        except OSError:
            pass
        finally:
            sel.close()
            untrack(client)
            if upstream is not None:
                untrack(upstream)

    def accept_loop() -> None:
        server.settimeout(0.1)
        while not stop.is_set():
            try:
                client, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            track(client)
            threading.Thread(target=bridge, args=(client,), daemon=True).start()

    thread = threading.Thread(target=accept_loop, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        stop.set()
        try:
            server.close()
        except OSError:
            pass
        with sockets_lock:
            for sock in list(active):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass
        thread.join(timeout=2)


def _private_db_url(checkpoint_database: str, host: str, port: int, *, user: str | None = None, password: str | None = None) -> str:
    params = conninfo_to_dict(checkpoint_database)
    db_user = user or params["user"]
    db_pass = password or params.get("password", "")
    dbname = params["dbname"]
    return f"postgresql://{db_user}:{db_pass}@{host}:{port}/{dbname}"


def test_private_service_targets_end_to_end(checkpoint_database):
    params = conninfo_to_dict(checkpoint_database)
    pg_host = str(params["host"])
    pg_port = int(params["port"])

    with tcp_forwarder("127.0.0.2", pg_host, pg_port) as forward_port:
        private_db = _private_db_url(checkpoint_database, "127.0.0.2", forward_port)
        mcp_port = _free_port("127.0.0.2")
        private_mcp_url = f"http://127.0.0.2:{mcp_port}/mcp"

        base_env = os.environ.copy()
        for key in (
            "POSTGRES_TRUSTED_HOSTS", "MCP_TRUSTED_URLS", "MCP_ALLOWED_HOSTS",
            "API_BIND_HOST", "MCP_BIND_HOST", "INVESTIGATION_EXPECTED_EVENT",
            "APP_OPERATOR_BEARER_TOKEN", "CORPUS_SNAPSHOT_ID",
        ):
            base_env.pop(key, None)
        base_env.update({
            "OPERATOR_DATABASE_URL": private_db,
            "CORPUS_DATABASE_URL": private_db,
            "CORPUS_READ_DATABASE_URL": private_db,
            "DATABASE_URL": private_db,
            "APP_OPERATOR_CREDENTIAL": PRIMARY_OP_TOKEN,
            "MCP_LOCAL_TOKEN": PRIMARY,
            "MCP_SERVICE_CREDENTIAL": PRIMARY,
            "MCP_SERVER_URL": private_mcp_url,
            "INVESTIGATION_INTEGRATION_REF": "lab-demo",
            "LANGGRAPH_STRICT_MSGPACK": "true",
        })

        # Default loopback profile rejects private PostgreSQL and MCP targets.
        default_migrate = subprocess.run(
            [sys.executable, "-m", "api_debugger.cli", "db-migrate", "--include-corpus"],
            env=base_env, capture_output=True, text=True, timeout=20,
        )
        assert default_migrate.returncode == 1
        assert json.loads(default_migrate.stdout)["error"] == "invalid_configuration"

        private_env = base_env | {
            "POSTGRES_TRUSTED_HOSTS": '["127.0.0.2"]',
            "API_BIND_HOST": "0.0.0.0",
            "MCP_BIND_HOST": "0.0.0.0",
            "MCP_PORT": str(mcp_port),
            "MCP_ALLOWED_HOSTS": json.dumps([f"mcp:{mcp_port}", f"127.0.0.2:{mcp_port}"]),
            "MCP_TRUSTED_URLS": json.dumps([private_mcp_url]),
        }

        def cli(*args, env=private_env, code=0):
            proc = subprocess.run(
                [sys.executable, "-m", "api_debugger.cli", *args],
                env=env, capture_output=True, text=True, timeout=45,
            )
            assert proc.returncode == code, (proc.args, proc.stdout, proc.stderr)
            return json.loads(proc.stdout)

        with psycopg.connect(checkpoint_database, autocommit=True) as admin:
            admin.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA app")

        migrated = cli("db-migrate", "--include-corpus")
        assert migrated["status"] == "passed"
        assert "langgraph-checkpoint-postgres" in migrated["migrations_applied"]

        indexed = cli("docs-index", "--manifest", "knowledge/manifest.yaml")
        snapshot = indexed["snapshot_id"]
        private_env["CORPUS_SNAPSHOT_ID"] = snapshot

        seeded = cli(
            "seed-integration", "--integration", "lab-demo", "--fixture", "events",
            "--expected-event", "customer.updated", "--required-version", "v1",
        )
        assert seeded["status"] == "passed"

        mcp_proc = subprocess.Popen(
            [sys.executable, "-m", "api_debugger.cli", "serve-mcp"],
            env=private_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            with httpx.Client(trust_env=False, timeout=1.0) as probe:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and mcp_proc.poll() is None:
                    try:
                        resp = probe.get(private_mcp_url, headers={"Host": f"mcp:{mcp_port}"})
                    except httpx.TransportError:
                        time.sleep(0.05)
                    else:
                        assert resp.status_code == 401 and resp.json() == {"code": "NOT_AUTHORIZED"}
                        break
                else:
                    pytest.fail("private MCP server did not start")

                headers = {
                    "Accept": "application/json, text/event-stream",
                    "Authorization": f"Bearer {PRIMARY}",
                }
                init = {
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "smoke", "version": "1"},
                    },
                }
                assert probe.post(
                    private_mcp_url, json=init, headers=headers | {"Host": f"evil.invalid:{mcp_port}"},
                ).status_code == 421
                assert probe.post(
                    private_mcp_url, json=init,
                    headers=headers | {"Host": f"mcp:{mcp_port}", "Origin": "https://evil.example"},
                ).status_code == 403
                ok_mcp = probe.post(private_mcp_url, json=init, headers=headers | {"Host": f"mcp:{mcp_port}"})
                assert ok_mcp.status_code == 200

            api_port = _free_port("127.0.0.2")
            api_proc = subprocess.Popen(
                [sys.executable, "-m", "api_debugger.cli", "serve-api", "--port", str(api_port)],
                env=private_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                with httpx.Client(base_url=f"http://127.0.0.2:{api_port}", trust_env=False, timeout=10) as client:
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline and api_proc.poll() is None:
                        try:
                            ready = client.get("/health/ready")
                        except httpx.TransportError:
                            time.sleep(0.05)
                        else:
                            assert ready.status_code == 200
                            assert ready.json() == {"status": "ready", "checks": {"database": "passed", "mcp": "passed"}}
                            break
                    else:
                        pytest.fail("private API server did not become ready")

                    started = client.post(
                        "/api/runs",
                        headers={"Authorization": f"Bearer {PRIMARY_OP_TOKEN}", "Idempotency-Key": "private-1"},
                        json={"integration_ref": "lab-demo", "symptom": "A customer event is missing from the sync."},
                    )
                    assert started.status_code == 202
                    run_ref = started.json()["run_ref"]
                    worked = cli("runs", "work-once")
                    assert worked["run_ref"] == run_ref
                    assert worked["status"] == "clarification_required"
            finally:
                if api_proc.poll() is None:
                    api_proc.terminate()
                api_out, api_err = api_proc.communicate(timeout=5)
                assert PRIMARY_OP_TOKEN not in api_out + api_err
                assert PRIMARY not in api_out + api_err
        finally:
            if mcp_proc.poll() is None:
                mcp_proc.terminate()
            mcp_out, mcp_err = mcp_proc.communicate(timeout=5)
            assert PRIMARY_OP_TOKEN not in mcp_out + mcp_err
            assert PRIMARY not in mcp_out + mcp_err


def test_db_migrate_bootstraps_checkpoints_idempotently_and_preserves_existing(checkpoint_database):
    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    seed_integration(SecretStr(checkpoint_database), "lab-demo", "events", expected_event="customer.updated")
    env = os.environ.copy()
    env.pop("INVESTIGATION_EXPECTED_EVENT", None)
    env.pop("APP_OPERATOR_BEARER_TOKEN", None)
    env.update({
        "OPERATOR_DATABASE_URL": checkpoint_database,
        "DATABASE_URL": checkpoint_database,
        "APP_OPERATOR_CREDENTIAL": PRIMARY_OP_TOKEN,
        "MCP_SERVICE_CREDENTIAL": PRIMARY,
        "INVESTIGATION_INTEGRATION_REF": "lab-demo",
        "CORPUS_SNAPSHOT_ID": snapshot,
        "LANGGRAPH_STRICT_MSGPACK": "true",
    })

    def cli(*args):
        proc = subprocess.run(
            [sys.executable, "-m", "api_debugger.cli", *args],
            env=env, capture_output=True, text=True, timeout=45,
        )
        assert proc.returncode == 0, (proc.args, proc.stdout, proc.stderr)
        return json.loads(proc.stdout)

    with observation_server(settings={
        "CORPUS_READ_DATABASE_URL": checkpoint_database,
        "CORPUS_SNAPSHOT_ID": snapshot,
        "DATABASE_URL": checkpoint_database,
    }) as mcp_url:
        env["MCP_SERVER_URL"] = mcp_url
        run_ref = cli("runs", "enqueue", "--demo", "A customer event is missing from the sync.")["run_ref"]
        waiting = cli("runs", "work-once")
        assert waiting["status"] == "clarification_required"

        with psycopg.connect(checkpoint_database) as conn:
            before_cp = conn.execute("SELECT thread_id, checkpoint_id FROM app.checkpoints ORDER BY checkpoint_id").fetchall()
            before_mig = conn.execute("SELECT v FROM app.checkpoint_migrations ORDER BY v").fetchall()
            assert len(before_cp) > 0 and before_mig

        # Re-run db-migrate after checkpoints exist; schema setup stays idempotent and keeps existing rows.
        rerun = cli("db-migrate", "--include-corpus")
        assert rerun["status"] == "passed"
        assert rerun["checkpoint_schema_version"] >= 9

        with psycopg.connect(checkpoint_database) as conn:
            after_cp = conn.execute("SELECT thread_id, checkpoint_id FROM app.checkpoints ORDER BY checkpoint_id").fetchall()
            after_mig = conn.execute("SELECT v FROM app.checkpoint_migrations ORDER BY v").fetchall()
            assert after_cp == before_cp
            assert after_mig == before_mig

        cli("runs", "reply", "--run-ref", run_ref, "--question-id", waiting["question_id"], "--event", "customer.updated")
        resumed = cli("runs", "work-once")
        assert resumed["status"] == "candidate_ready_for_review"


def test_misconfigured_worker_leaves_job_queued(checkpoint_database):
    # First: database migrated WITHOUT LangGraph checkpoint schema setup.
    with psycopg.connect(checkpoint_database, autocommit=True) as conn:
        for name in (
            "003-durable-execution.sql", "004-investigation-queue.sql", "005-confirmed-stop.sql",
            "006-console-requests.sql", "007-worker-backend.sql", "008-gcs-exports.sql",
        ):
            conn.execute(cast(LiteralString, (MIGRATIONS_DIR / name).read_text()))

    seed_integration(SecretStr(checkpoint_database), "lab-demo", "events", expected_event="customer.updated")
    env = os.environ.copy()
    env.pop("APP_OPERATOR_BEARER_TOKEN", None)
    env.update({
        "DATABASE_URL": checkpoint_database,
        "APP_OPERATOR_CREDENTIAL": PRIMARY_OP_TOKEN,
        "MCP_SERVICE_CREDENTIAL": PRIMARY,
        "MCP_SERVER_URL": "http://127.0.0.1:8765/mcp",
        "INVESTIGATION_INTEGRATION_REF": "lab-demo",
        "CORPUS_SNAPSHOT_ID": "a" * 64,
        "LANGGRAPH_STRICT_MSGPACK": "true",
    })

    enqueued = subprocess.run(
        [sys.executable, "-m", "api_debugger.cli", "runs", "enqueue", "--demo", DEMO_SYMPTOM],
        env=env, capture_output=True, text=True, timeout=20,
    )
    assert enqueued.returncode == 0, (enqueued.stdout, enqueued.stderr)
    run_ref = json.loads(enqueued.stdout)["run_ref"]

    for args in (["runs", "work-once"], ["worker", "--poll-interval", "0.1"]):
        proc = subprocess.run(
            [sys.executable, "-m", "api_debugger.cli", *args],
            env=env, capture_output=True, text=True, timeout=20,
        )
        assert proc.returncode == 1
        assert "ready" not in proc.stdout
        assert json.loads(proc.stdout)["error"] == "MIGRATION_REQUIRED"

    # Now complete bootstrap with db-migrate, then test misconfigured settings and late strict env.
    _setup_execution_db(checkpoint_database)

    bad_cases = [
        ("LANGGRAPH_STRICT_MSGPACK", "false"),
        ("MCP_SERVER_URL", "http://mcp:8765/mcp"),
        ("MCP_SERVICE_CREDENTIAL", None),
        ("APP_OPERATOR_CREDENTIAL", "short"),
    ]
    for field, value in bad_cases:
        bad_env = env.copy()
        if value is None:
            bad_env.pop(field, None)
        else:
            bad_env[field] = value
        for args in (["runs", "work-once"], ["worker", "--poll-interval", "0.1"]):
            proc = subprocess.run(
                [sys.executable, "-m", "api_debugger.cli", *args],
                env=bad_env, capture_output=True, text=True, timeout=20,
            )
            assert proc.returncode == 1
            assert "ready" not in proc.stdout
            assert PRIMARY_OP_TOKEN not in proc.stdout + proc.stderr
            assert PRIMARY not in proc.stdout + proc.stderr

    # Late export of LANGGRAPH_STRICT_MSGPACK after _msgpack import must fail before claiming.
    late_script = """
import os, sys
from langgraph.checkpoint.serde import _msgpack
assert not _msgpack.STRICT_MSGPACK_ENABLED
os.environ["LANGGRAPH_STRICT_MSGPACK"] = "true"
from api_debugger.cli import main
raise SystemExit(main(sys.argv[1:]))
"""
    late_env = env.copy()
    late_env.pop("LANGGRAPH_STRICT_MSGPACK", None)
    for args in (["runs", "work-once"], ["worker", "--poll-interval", "0.1"]):
        proc = subprocess.run(
            [sys.executable, "-c", late_script, *args],
            env=late_env, capture_output=True, text=True, timeout=20,
        )
        assert proc.returncode == 1
        assert "ready" not in proc.stdout
        assert json.loads(proc.stdout)["error"] == "STRICT_SERIALIZATION_REQUIRED"

    with psycopg.connect(checkpoint_database) as conn:
        job_row = conn.execute(
            "SELECT status, worker_id, claim_id FROM app.jobs WHERE run_ref = %s", (run_ref,),
        ).fetchone()
        run_row = conn.execute("SELECT status FROM app.runs WHERE run_ref = %s", (run_ref,)).fetchone()
        assert job_row == ("queued", None, None)
        assert run_row == ("queued",)


def test_runtime_role_without_ddl_processes_seeded_job_after_bootstrap(checkpoint_database):
    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    seed_integration(SecretStr(checkpoint_database), "lab-demo", "events", expected_event="customer.updated")

    runtime_role = f"runtime_{uuid4().hex[:16]}"
    no_cp_role = f"nocp_{uuid4().hex[:16]}"
    role_pass = "runtime-role-pass-123"
    params = conninfo_to_dict(checkpoint_database)
    dbname = str(params["dbname"])

    with psycopg.connect(checkpoint_database, autocommit=True) as owner:
        for role in (runtime_role, no_cp_role):
            owner.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} NOCREATEDB NOSUPERUSER NOCREATEROLE").format(
                    sql.Identifier(role), sql.Literal(role_pass),
                )
            )
        try:
            for role in (runtime_role, no_cp_role):
                owner.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    sql.Identifier(dbname), sql.Identifier(role),
                ))
                owner.execute(sql.SQL("GRANT USAGE ON SCHEMA app TO {}").format(sql.Identifier(role)))
                owner.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA app TO {}").format(
                    sql.Identifier(role),
                ))
            owner.execute(sql.SQL("REVOKE INSERT ON app.checkpoints FROM {}").format(sql.Identifier(no_cp_role)))

            runtime_url = make_conninfo(
                **(params | {"user": runtime_role, "password": role_pass, "options": "-c search_path=app"}),
            )
            no_cp_url = make_conninfo(
                **(params | {"user": no_cp_role, "password": role_pass, "options": "-c search_path=app"}),
            )

            with psycopg.connect(runtime_url, autocommit=True) as conn:
                privs = conn.execute(
                    "SELECT has_schema_privilege(current_user, 'app', 'CREATE'), "
                    "has_schema_privilege(current_user, 'public', 'CREATE')",
                ).fetchone()
                assert privs == (False, False)
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute("CREATE TABLE app.ddl_forbidden (id int)")

            env = os.environ.copy()
            for key in ("OPERATOR_DATABASE_URL", "INVESTIGATION_EXPECTED_EVENT", "APP_OPERATOR_BEARER_TOKEN"):
                env.pop(key, None)
            env.update({
                "DATABASE_URL": runtime_url,
                "CORPUS_READ_DATABASE_URL": runtime_url,
                "APP_OPERATOR_CREDENTIAL": PRIMARY_OP_TOKEN,
                "APP_OPERATOR_ID": "restricted-runtime-op",
                "MCP_SERVICE_CREDENTIAL": PRIMARY,
                "INVESTIGATION_INTEGRATION_REF": "lab-demo",
                "CORPUS_SNAPSHOT_ID": snapshot,
                "LANGGRAPH_STRICT_MSGPACK": "true",
            })

            def cli(*args, use_env=env, code=0):
                proc = subprocess.run(
                    [sys.executable, "-m", "api_debugger.cli", *args],
                    env=use_env, capture_output=True, text=True, timeout=45,
                )
                assert proc.returncode == code, (proc.args, proc.stdout, proc.stderr)
                return json.loads(proc.stdout)

            with observation_server(settings={
                "CORPUS_READ_DATABASE_URL": runtime_url,
                "CORPUS_SNAPSHOT_ID": snapshot,
                "DATABASE_URL": runtime_url,
            }) as mcp_url:
                env["MCP_SERVER_URL"] = mcp_url
                with console_server(env) as client:
                    assert client.get("/health/ready").json() == {
                        "status": "ready", "checks": {"database": "passed", "mcp": "passed"},
                    }
                    started = client.post(
                        "/api/runs",
                        headers={"Authorization": f"Bearer {PRIMARY_OP_TOKEN}", "Idempotency-Key": "runtime-1"},
                        json={"integration_ref": "lab-demo", "symptom": "A customer event is missing from the sync."},
                    )
                    assert started.status_code == 202
                    run_ref = started.json()["run_ref"]

                    # Role missing checkpoint INSERT privilege fails before claiming and leaves job queued.
                    for worker_args in (["runs", "work-once"], ["worker", "--poll-interval", "0.1"]):
                        bad_priv_res = cli(*worker_args, use_env=env | {"DATABASE_URL": no_cp_url}, code=1)
                        assert bad_priv_res["error"] == "DATABASE_PRIVILEGE_REQUIRED"
                    with psycopg.connect(checkpoint_database) as check:
                        assert check.execute(
                            "SELECT status, worker_id, claim_id FROM app.jobs WHERE run_ref = %s", (run_ref,),
                        ).fetchone() == ("queued", None, None)

                    waiting = cli("runs", "work-once")
                    assert waiting["status"] == "clarification_required"

                    ans = client.post(
                        f"/api/runs/{run_ref}/answers",
                        headers={"Authorization": f"Bearer {PRIMARY_OP_TOKEN}", "Idempotency-Key": "runtime-2"},
                        json={"question_id": waiting["question_id"], "event": "customer.updated"},
                    )
                    assert ans.status_code == 202

                    review = cli("runs", "work-once")
                    assert review["status"] == "candidate_ready_for_review"
                    prop = review["report"]["proposals"][0]

                    approved = client.post(
                        f"/api/runs/{run_ref}/approvals",
                        headers={"Authorization": f"Bearer {PRIMARY_OP_TOKEN}", "Idempotency-Key": "runtime-3"},
                        json={
                            "proposal_ref": prop["proposal_ref"],
                            "proposal_revision": prop["proposal_revision"],
                            "decision": "approved",
                        },
                    )
                    assert approved.status_code == 202

                    final = cli("runs", "work-once")
                    assert final["status"] == "resolved_verified"
                    assert final["apply_outcome"]["checks"]["saved"]["event_consumed"]

            with psycopg.connect(checkpoint_database) as check:
                assert check.execute(
                    "SELECT config_seq, config->>'event_type' FROM app.integrations WHERE integration_ref = 'lab-demo'",
                ).fetchone() == (2, "customer.updated")
                assert check.execute(
                    "SELECT count(*) FROM app.checkpoints WHERE thread_id = %s", (run_ref,),
                ).fetchone()[0] >= 1
        finally:
            owner.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(runtime_role)))
            owner.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(no_cp_role)))
            owner.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(runtime_role)))
            owner.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(no_cp_role)))
