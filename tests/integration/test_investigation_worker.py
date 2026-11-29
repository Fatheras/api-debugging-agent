"""Drive the seeded webhook through PostgreSQL with fresh worker processes."""

import json
import os
import subprocess
import sys
from uuid import uuid4

import psycopg
from pydantic import SecretStr
import pytest

from api_debugger.execution_database import execution_connection, seed_integration
from api_debugger.job_queue import claim_job, local_worker_slot
from test_durable_execution import PRIMARY_OP_TOKEN, _setup_execution_db
from test_observation_mcp import PRIMARY, observation_server

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_webhook_worker_interrupts(checkpoint_database, decision):
    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    seed_integration(SecretStr(checkpoint_database), "lab-demo", "events", expected_event="customer.updated")
    env = os.environ.copy()
    env.pop("INVESTIGATION_EXPECTED_EVENT", None)
    env.pop("APP_OPERATOR_BEARER_TOKEN", None)
    env.update({
        "DATABASE_URL": checkpoint_database, "APP_OPERATOR_CREDENTIAL": PRIMARY_OP_TOKEN,
        "APP_OPERATOR_ID": "local-worker-test", "MCP_SERVICE_CREDENTIAL": PRIMARY,
        "INVESTIGATION_INTEGRATION_REF": "lab-demo", "CORPUS_SNAPSHOT_ID": snapshot,
        "LANGGRAPH_STRICT_MSGPACK": "true",
    })

    def cli(*args, code=0):
        process = subprocess.run(
            [sys.executable, "-m", "api_debugger.cli", *args],
            env=env, capture_output=True, text=True, timeout=60,
        )
        assert process.returncode == code, (process.args, process.stdout, process.stderr)
        return json.loads(process.stdout)

    def saved_config():
        with psycopg.connect(checkpoint_database) as conn:
            return conn.execute(
                "SELECT config_seq, config->>'event_type' FROM app.integrations WHERE integration_ref='lab-demo'",
            ).fetchone()

    with observation_server(settings={
        "CORPUS_READ_DATABASE_URL": checkpoint_database, "CORPUS_SNAPSHOT_ID": snapshot,
        "DATABASE_URL": checkpoint_database,
    }) as url:
        env["MCP_SERVER_URL"] = url
        enqueued = cli("runs", "enqueue", "--demo", "A customer event is missing from the sync.")
        run_ref = enqueued["run_ref"]
        run = ("--run-ref", run_ref)
        assert cli("runs", "status", *run)["status"] == "queued"
        waiting = cli("runs", "work-once")
        assert waiting["status"] == "clarification_required"
        assert waiting == cli("runs", "status", *run)
        assert waiting["thread_id"] == enqueued["thread_id"] == run_ref
        assert waiting["report"]["counters"]["model_attempts"] == 1
        assert 0 < waiting["remaining_active_seconds"] < 30
        assert [job["status"] for job in waiting["jobs"]] == ["completed"]
        assert cli("runs", "work-once") == {"status": "idle"}

        answer = ("runs", "reply", *run, "--question-id", waiting["question_id"])
        assert cli(
            "runs", "reply", *run, "--question-id", "stale-question", "--event", "customer.updated", code=1,
        )["error"] == "STALE_QUESTION"
        submitted = cli(*answer, "--event", "customer.updated")
        repeated = cli(*answer, "--event", "customer.updated")
        assert repeated == submitted | {"reused": True}
        assert cli(*answer, "--event", "customer.created", code=1)["error"] == "CLARIFICATION_CONFLICT"

        # A fresh process uses the persisted pin. The MCP server still advertises the real snapshot.
        env["CORPUS_SNAPSHOT_ID"] = "0" * 64
        waiting_review = cli("runs", "work-once")
        report = waiting_review["report"]
        assert waiting_review["status"] == "candidate_ready_for_review", report
        assert waiting_review["thread_id"] == run_ref and waiting_review["question_id"] is None
        assert 0 < waiting_review["remaining_active_seconds"] < waiting["remaining_active_seconds"]
        assert report["context"]["corpus_snapshot_id"] == snapshot
        assert report["context"]["expected_event"] == "customer.updated"
        assert report["action_trace"][0]["action"] == "ask_user"
        assert report["counters"]["model_attempts"] == 4
        assert report["counters"]["mcp_attempts"] == 3
        assert report["counters"]["trial_http_attempts"] == 18
        assert report["citations"]
        assert saved_config() == (1, "customer.created")

    # Approval can resume with the model and observation server offline.
    prop = report["proposals"][0]
    proposal = ("--proposal-ref", prop["proposal_ref"], "--proposal-revision", "1")
    assert cli("review", decision, *proposal[:-1], "2", code=1)["error"] == "NOT_FOUND"
    recorded = cli("review", decision, *proposal)
    repeated = cli("review", decision, *proposal)
    assert repeated == recorded | {"reused": True}
    other = "reject" if decision == "approve" else "approve"
    assert cli("review", other, *proposal, code=1)["error"] == "PROPOSAL_ALREADY_DECIDED"
    queued = cli("runs", "status", *run)
    assert [job["status"] for job in queued["jobs"]] == ["completed", "completed", "queued"]
    assert saved_config() == (1, "customer.created")
    if decision == "approve":
        assert queued["jobs"][-1]["operation_id"]
        assert cli("review", "apply", *proposal, code=1)["error"] == "WORKER_APPLY_REQUIRED"

    final = cli("runs", "work-once")
    assert final["report"] == report
    assert [job["status"] for job in final["jobs"]] == ["completed"] * 3
    assert len({job["claim_id"] for job in final["jobs"]}) == 3
    assert len({job["worker_id"] for job in final["jobs"]}) == 3
    if decision == "approve":
        assert final["status"] == "resolved_verified"
        assert final["apply_outcome"]["operation_id"] == queued["jobs"][-1]["operation_id"]
        assert final["apply_outcome"]["checks"]["saved"]["event_consumed"]
        assert saved_config() == (2, "customer.updated")
    else:
        assert final["status"] == "diagnosed" and final["terminal_reason"] == "proposal_rejected"
        assert final["apply_outcome"] is None
        assert saved_config() == (1, "customer.created")
    assert cli("review", decision, *proposal)["approval_ref"] == recorded["approval_ref"]
    assert cli("runs", "work-once") == {"status": "idle"}
    with psycopg.connect(checkpoint_database) as conn:
        expected_revisions = 2 if decision == "approve" else 1
        assert conn.execute("SELECT count(*) FROM app.integration_revisions").fetchone() == (expected_revisions,)
        assert conn.execute("SELECT count(*) FROM app.operations").fetchone() == (expected_revisions - 1,)
        assert conn.execute("SELECT count(DISTINCT thread_id) FROM app.checkpoints").fetchone() == (1,)


def test_job_claim_locks_and_abandoned_job(checkpoint_database, monkeypatch):
    from api_debugger.cli import main

    _setup_execution_db(checkpoint_database)
    url = SecretStr(checkpoint_database)
    seed_integration(url, "lab-demo", "events")
    monkeypatch.setenv("DATABASE_URL", checkpoint_database)
    monkeypatch.setenv("APP_OPERATOR_CREDENTIAL", PRIMARY_OP_TOKEN)
    monkeypatch.setenv("MCP_SERVICE_CREDENTIAL", PRIMARY)
    monkeypatch.setenv("MCP_SERVER_URL", "http://127.0.0.1:8765/mcp")
    monkeypatch.setenv("INVESTIGATION_INTEGRATION_REF", "lab-demo")
    monkeypatch.setenv("CORPUS_SNAPSHOT_ID", "0" * 64)
    assert main(["runs", "enqueue", "--demo", "Missing delivery"]) == 0
    assert main(["runs", "enqueue", "--demo", "Missing delivery again"]) == 0

    with execution_connection(url) as worker, execution_connection(url) as locked:
        with local_worker_slot(worker) as acquired, local_worker_slot(locked) as duplicate:
            assert acquired and not duplicate
            with locked.transaction():
                first = locked.execute(
                    "SELECT * FROM app.jobs ORDER BY queued_at, job_id LIMIT 1 FOR UPDATE",
                ).fetchone()
                claimed = claim_job(worker, uuid4(), ("primary",))
                assert claimed["job_id"] != first["job_id"]
        assert locked.execute(
            "SELECT status FROM app.jobs WHERE job_id = %s FOR UPDATE NOWAIT", (claimed["job_id"],),
        ).fetchone()["status"] == "claimed"

    with execution_connection(url) as fresh:
        second_claim = claim_job(fresh, uuid4(), ("primary",))
        assert second_claim["job_id"] == first["job_id"]
        assert claim_job(fresh, uuid4(), ("primary",)) is None
    with psycopg.connect(checkpoint_database) as conn, pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("INSERT INTO app.jobs (job_id, run_ref, kind) VALUES (%s, %s, 'start')",
                     (uuid4(), claimed["run_ref"]))
