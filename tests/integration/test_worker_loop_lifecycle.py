"""Integration tests for the continuous local worker CLI loop."""

import json
import os
import select
import signal
import subprocess
import sys
import time

import psycopg
from pydantic import SecretStr
import pytest

from api_debugger.execution_database import seed_integration
from api_debugger.investigation_cli import DEMO_SYMPTOM
from test_durable_execution import PRIMARY_OP_TOKEN, _setup_execution_db
from test_observation_mcp import PRIMARY, observation_server

pytestmark = pytest.mark.integration

SLOW_WORKER = """
import signal
import sys
import time

from api_debugger import investigation_worker
from api_debugger.cli import main

original = investigation_worker._publish_report

def slow_publish(*args, **kwargs):
    print("in_flight", flush=True)
    time.sleep(0.4)
    return original(*args, **kwargs)

investigation_worker._publish_report = slow_publish
raise SystemExit(main(["worker", "--poll-interval", "0.1"]))
"""


def _wait_line(proc: subprocess.Popen[str], expected_prefix: str, timeout: float = 20.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        assert proc.stdout is not None
        ready, _, _ = select.select([proc.stdout], [], [], max(0.05, deadline - time.monotonic()))
        if ready:
            line = proc.stdout.readline()
            if line:
                return line.strip()
        if proc.poll() is not None:
            raise AssertionError(f"worker exited early ({proc.returncode}): {proc.stderr.read() if proc.stderr else ''}")
    raise AssertionError(f"timed out waiting for {expected_prefix}")


def test_continuous_worker_completes_full_webhook_lifecycle_and_stops_cleanly(checkpoint_database):
    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    seed_integration(SecretStr(checkpoint_database), "lab-demo", "events", expected_event="customer.updated")
    env = os.environ.copy()
    env.pop("INVESTIGATION_EXPECTED_EVENT", None)
    env.pop("APP_OPERATOR_BEARER_TOKEN", None)
    env.update({
        "DATABASE_URL": checkpoint_database,
        "APP_OPERATOR_CREDENTIAL": PRIMARY_OP_TOKEN,
        "APP_OPERATOR_ID": "continuous-worker-test",
        "MCP_SERVICE_CREDENTIAL": PRIMARY,
        "INVESTIGATION_INTEGRATION_REF": "lab-demo",
        "CORPUS_SNAPSHOT_ID": snapshot,
        "LANGGRAPH_STRICT_MSGPACK": "true",
    })

    def cli(*args):
        process = subprocess.run(
            [sys.executable, "-m", "api_debugger.cli", *args],
            env=env, capture_output=True, text=True, timeout=30,
        )
        assert process.returncode == 0, (process.args, process.stdout, process.stderr)
        return json.loads(process.stdout)

    with observation_server(settings={
        "CORPUS_READ_DATABASE_URL": checkpoint_database,
        "CORPUS_SNAPSHOT_ID": snapshot,
        "DATABASE_URL": checkpoint_database,
    }) as mcp_url:
        env["MCP_SERVER_URL"] = mcp_url
        with subprocess.Popen(
            [sys.executable, "-m", "api_debugger.cli", "worker", "--poll-interval", "0.1"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as worker:
            try:
                ready = json.loads(_wait_line(worker, "ready"))
                assert ready == {"status": "ready", "poll_interval": 0.1}

                enqueued = cli("runs", "enqueue", "--demo", "A customer event is missing from the sync.")
                run_ref = enqueued["run_ref"]
                first = json.loads(_wait_line(worker, "clarification_required"))
                assert first == {"event": "job_completed", "run_ref": run_ref, "status": "clarification_required"}

                status = cli("runs", "status", "--run-ref", run_ref)
                cli("runs", "reply", "--run-ref", run_ref, "--question-id", status["question_id"], "--event", "customer.updated")
                second = json.loads(_wait_line(worker, "candidate_ready_for_review"))
                assert second == {"event": "job_completed", "run_ref": run_ref, "status": "candidate_ready_for_review"}

                review = cli("runs", "status", "--run-ref", run_ref)
                prop = review["report"]["proposals"][0]
                cli("review", "approve", "--proposal-ref", prop["proposal_ref"], "--proposal-revision", "1")
                third = json.loads(_wait_line(worker, "resolved_verified"))
                assert third == {"event": "job_completed", "run_ref": run_ref, "status": "resolved_verified"}

                worker.terminate()
                stdout, stderr = worker.communicate(timeout=10)
                assert worker.returncode == 0, (stdout, stderr)
                stopped = json.loads(stdout.strip().splitlines()[-1])
                assert stopped == {"status": "stopped", "jobs_completed": 3}
                assert PRIMARY_OP_TOKEN not in stdout + stderr
                assert PRIMARY not in stdout + stderr
            finally:
                if worker.poll() is None:
                    worker.kill()
                    worker.communicate(timeout=5)


def test_continuous_worker_finishes_active_job_before_stopping_between_jobs(checkpoint_database):
    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    seed_integration(SecretStr(checkpoint_database), "lab-demo", "events", expected_event="customer.updated")
    env = os.environ.copy()
    env.pop("INVESTIGATION_EXPECTED_EVENT", None)
    env.pop("APP_OPERATOR_BEARER_TOKEN", None)
    env.update({
        "DATABASE_URL": checkpoint_database,
        "APP_OPERATOR_CREDENTIAL": PRIMARY_OP_TOKEN,
        "APP_OPERATOR_ID": "continuous-worker-test",
        "MCP_SERVICE_CREDENTIAL": PRIMARY,
        "INVESTIGATION_INTEGRATION_REF": "lab-demo",
        "CORPUS_SNAPSHOT_ID": snapshot,
        "LANGGRAPH_STRICT_MSGPACK": "true",
    })

    def cli(*args):
        process = subprocess.run(
            [sys.executable, "-m", "api_debugger.cli", *args],
            env=env, capture_output=True, text=True, timeout=30,
        )
        assert process.returncode == 0, (process.args, process.stdout, process.stderr)
        return json.loads(process.stdout)

    with observation_server(settings={
        "CORPUS_READ_DATABASE_URL": checkpoint_database,
        "CORPUS_SNAPSHOT_ID": snapshot,
        "DATABASE_URL": checkpoint_database,
    }) as mcp_url:
        env["MCP_SERVER_URL"] = mcp_url
        first_run = cli("runs", "enqueue", "--demo", DEMO_SYMPTOM)["run_ref"]
        second_run = cli("runs", "enqueue", "--demo", DEMO_SYMPTOM)["run_ref"]
        with subprocess.Popen(
            [sys.executable, "-c", SLOW_WORKER],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as worker:
            try:
                assert json.loads(_wait_line(worker, "ready"))["status"] == "ready"
                assert _wait_line(worker, "in_flight") == "in_flight"
                worker.terminate()
                stdout, stderr = worker.communicate(timeout=15)
                assert worker.returncode == 0, (stdout, stderr)
                lines = [json.loads(line) for line in stdout.strip().splitlines() if line.startswith("{")]
                assert lines[-2]["run_ref"] == first_run
                assert lines[-1] == {"status": "stopped", "jobs_completed": 1}
            finally:
                if worker.poll() is None:
                    worker.kill()
                    worker.communicate(timeout=5)
        with psycopg.connect(checkpoint_database) as conn:
            statuses = dict(conn.execute("SELECT run_ref, status FROM app.jobs").fetchall())
            assert statuses == {first_run: "completed", second_run: "queued"}
