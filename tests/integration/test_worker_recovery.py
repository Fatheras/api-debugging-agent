"""Stop real worker subprocesses at durable state boundaries."""

import json
import os
import select
import signal
import subprocess
import sys
from uuid import uuid4

import psycopg
from pydantic import SecretStr
import pytest

from api_debugger.execution_database import seed_integration
from api_debugger.investigation_cli import DEMO_SYMPTOM
from test_durable_execution import PRIMARY_OP_TOKEN, SECONDARY_OP_TOKEN, _setup_execution_db
from test_observation_mcp import PRIMARY, observation_server

pytestmark = pytest.mark.integration

# Fault injection lives in the test subprocess. All database, graph and HTTP
# code follows the actual CLI path, including durable commit boundaries.
STOP_CHILD = """
import os
import signal
import sys

from api_debugger import durable_execution, investigation_worker
from api_debugger.cli import main
from api_debugger.investigation_cli import DemoTransport
from api_debugger.investigation_trial import VerificationLimits

mode = sys.argv[1]

def stop():
    print("ready", flush=True)
    signal.pause()
    os._exit(99)

if mode == "pending":
    def before_apply(*args, **kwargs):
        stop()
    durable_execution._apply_approved_config_tx = before_apply
elif mode == "wait":
    investigation_worker._publish_report = lambda *args, **kwargs: stop()
elif mode == "model":
    DemoTransport.__call__ = lambda *args, **kwargs: stop()
else:
    if mode == "request":
        target, name = VerificationLimits, "before_trial_request"
    elif mode == "verified":
        target, name = durable_execution, "_record_verification_and_restore_tx"
    else:
        target, name = durable_execution, "_apply_approved_config_tx"
    original = getattr(target, name)

    def stop_after(*args, **kwargs):
        original(*args, **kwargs)
        stop()

    setattr(target, name, stop_after)

raise SystemExit(main(["runs", "work-once"]))
"""


@pytest.fixture
def worker_lab(checkpoint_database):
    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    url = SecretStr(checkpoint_database)
    seed_integration(url, "lab-demo", "events", expected_event="customer.updated")
    env = os.environ.copy()
    env.pop("APP_OPERATOR_BEARER_TOKEN", None)
    env.update({
        "DATABASE_URL": checkpoint_database, "APP_OPERATOR_CREDENTIAL": PRIMARY_OP_TOKEN,
        "APP_SECONDARY_OPERATOR_CREDENTIAL": SECONDARY_OP_TOKEN,
        "APP_OPERATOR_ID": "recovery-operator", "MCP_SERVICE_CREDENTIAL": PRIMARY,
        "INVESTIGATION_INTEGRATION_REF": "lab-demo", "CORPUS_SNAPSHOT_ID": snapshot,
        "INVESTIGATION_EXPECTED_EVENT": "customer.updated", "LANGGRAPH_STRICT_MSGPACK": "true",
    })

    def cli(*args, code=0, credential=None):
        command_env = env if credential is None else env | {"APP_OPERATOR_BEARER_TOKEN": credential}
        process = subprocess.run(
            [sys.executable, "-m", "api_debugger.cli", *args],
            env=command_env, capture_output=True, text=True, timeout=30,
        )
        assert process.returncode == code, (process.args, process.stdout, process.stderr)
        return json.loads(process.stdout)

    with observation_server(settings={
        "CORPUS_READ_DATABASE_URL": checkpoint_database, "CORPUS_SNAPSHOT_ID": snapshot,
        "DATABASE_URL": checkpoint_database,
    }) as mcp_url:
        env["MCP_SERVER_URL"] = mcp_url
        yield cli, env, url


def workers_at_boundary(cli, env, run_ref, mode, *, check_live=False):
    run = ("--run-ref", run_ref)
    with subprocess.Popen(
        [sys.executable, "-c", STOP_CHILD, mode], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as child:
        try:
            ready, _, _ = select.select([child.stdout], [], [], 20)
            assert ready and child.stdout.readline().strip() == "ready", child.poll()
            parked = cli("runs", "status", *run)
            claim = parked["jobs"][-1]
            assert claim["status"] == "claimed" and claim["worker_pid"] == child.pid
            recover = ("runs", "recover", *run, "--claim-id", claim["claim_id"])
            if check_live:
                assert cli(*recover, code=1)["error"] == "STOP_CONFIRMATION_REQUIRED"
                assert cli(*recover, "--confirm-stopped", code=1)["error"] == "WORKER_BUSY"
            child.terminate()
            assert child.wait(timeout=10) == -signal.SIGTERM
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
    return parked, recover


def saved_state(url):
    with psycopg.connect(url.get_secret_value()) as conn:
        return conn.execute(
            "SELECT config_seq, config_revision, config->>'event_type' FROM app.integrations WHERE integration_ref='lab-demo'",
        ).fetchone()


@pytest.mark.parametrize("mode", ["applied", "verified", "pending", "uncertain", "request"])
def test_review_confirmed_stop(worker_lab, mode):
    cli, env, url = worker_lab
    seeded = saved_state(url)
    run_ref = cli("runs", "enqueue", "--demo", DEMO_SYMPTOM)["run_ref"]
    run = ("--run-ref", run_ref)
    waiting = cli("runs", "work-once")
    prop = waiting["report"]["proposals"][0]
    cli("review", "approve", "--proposal-ref", prop["proposal_ref"], "--proposal-revision", "1")
    parked, recover = workers_at_boundary(cli, env, run_ref, mode, check_live=(mode == "applied"))
    operation_id = parked["jobs"][-1]["operation_id"]
    at_stop = saved_state(url)
    with psycopg.connect(url.get_secret_value()) as conn:
        assert conn.execute(
            "SELECT status, verification_requests FROM app.operations WHERE operation_id = %s", (operation_id,),
        ).fetchone() == {
            "verified": ("verified_resolved", 8), "pending": ("pending", 0),
            "request": ("applied_pending_verification", 1),
        }.get(mode, ("applied_pending_verification", 0))

    if mode == "pending":
        assert at_stop == seeded
        edit = seed_integration(url, "lab-demo", "events", expected_event="customer.updated", reset=True)
        expected_saved = (2, edit["config_revision"], "customer.created")
    else:
        assert at_stop[0] == 2 and at_stop[1] != seeded[1] and at_stop[2] == "customer.updated"
        expected_saved = at_stop
    if mode == "uncertain":
        with psycopg.connect(url.get_secret_value()) as conn:
            conn.execute("DELETE FROM app.integration_revisions WHERE source_operation_id = %s", (operation_id,))

    if mode == "applied":
        assert cli("runs", "work-once") == {"status": "idle"}
        assert cli(*recover, code=1)["error"] == "STOP_CONFIRMATION_REQUIRED"
        assert cli(*recover[:-1], str(uuid4()), "--confirm-stopped", code=1)["error"] == "STALE_CLAIM"
        assert cli(*recover, "--confirm-stopped", code=1, credential=SECONDARY_OP_TOKEN)["error"] == "NOT_AUTHORIZED"

    recorded = cli(*recover, "--confirm-stopped")
    assert recorded["operator_id"] == "recovery-operator" and recorded["confirmed_at"]
    assert recorded["worker_pid"] == parked["jobs"][-1]["worker_pid"]
    assert recorded["job_id"] == parked["jobs"][-1]["job_id"]
    if mode == "applied":
        assert cli(*recover, "--confirm-stopped") == recorded | {"reused": True}

    if mode == "uncertain":
        assert cli("runs", "work-once", code=1)["error"] == "MUTATION_OUTCOME_UNKNOWN"
        parked_again = cli("runs", "status", *run)
        assert parked_again["status"] == "recovery_required"
        assert parked_again["jobs"][-1]["status"] == "claimed"
        assert cli("runs", "work-once") == {"status": "idle"}
        assert saved_state(url) == expected_saved
        return

    final = cli("runs", "work-once")
    assert final["thread_id"] == waiting["thread_id"] == run_ref
    assert final["jobs"][-1]["job_id"] == recorded["job_id"]
    assert final["jobs"][-1]["claim_id"] != recorded["claim_id"]
    assert final["jobs"][-1]["status"] == "completed"
    assert final["report"] == waiting["report"]
    assert final["remaining_active_seconds"] == waiting["remaining_active_seconds"]
    assert final["apply_outcome"]["operation_id"] == operation_id
    if mode == "pending":
        assert final["status"] == "unresolved" and final["terminal_reason"] == "STALE_BASELINE"
        assert final["apply_outcome"]["status"] == "apply_rejected"
    else:
        assert final["status"] == "resolved_verified"
        assert final["apply_outcome"]["verified_revision"] == expected_saved[1]
        assert final["apply_outcome"]["http_attempts"] == (9 if mode == "request" else 8)
        assert final["apply_outcome"]["checks"]["saved"]["event_consumed"]
        if mode == "verified":
            assert final["apply_outcome"] == parked["apply_outcome"]
    assert saved_state(url) == expected_saved
    with psycopg.connect(url.get_secret_value()) as conn:
        assert conn.execute("SELECT count(*) FROM app.job_recoveries").fetchone() == (1,)
        assert conn.execute("SELECT count(*) FROM app.integration_revisions").fetchone() == (2,)
        assert conn.execute("SELECT count(*) FROM app.operations").fetchone() == (1,)
        assert conn.execute("SELECT count(*) FROM app.verification_results").fetchone() == (int(mode != "pending"),)
        assert conn.execute("SELECT count(DISTINCT thread_id) FROM app.checkpoints").fetchone() == (1,)
    if mode == "applied":
        assert cli(*recover, "--confirm-stopped") == recorded | {"reused": True}
        assert cli("runs", "work-once") == {"status": "idle"}


def test_recover_saved_wait_and_spent_model_attempt(worker_lab):
    cli, env, url = worker_lab
    del env["INVESTIGATION_EXPECTED_EVENT"]
    run_ref = cli("runs", "enqueue", "--demo", "A customer event is missing from the sync.")["run_ref"]
    run = ("--run-ref", run_ref)
    parked, recover = workers_at_boundary(cli, env, run_ref, "wait")
    assert parked["report"] == {}
    cli(*recover, "--confirm-stopped")
    waiting = cli("runs", "work-once")
    assert waiting["status"] == "clarification_required"
    assert waiting["report"]["counters"]["model_attempts"] == 1
    assert 0 < waiting["remaining_active_seconds"] < parked["remaining_active_seconds"]
    cli("runs", "reply", *run, "--question-id", waiting["question_id"], "--event", "customer.updated")

    parked, recover = workers_at_boundary(cli, env, run_ref, "model")
    with psycopg.connect(url.get_secret_value()) as conn:
        assert conn.execute(
            "SELECT reservations->>'model_attempts' FROM app.investigation_threads WHERE run_ref = %s", (run_ref,),
        ).fetchone() == ("2",)
    cli(*recover, "--confirm-stopped")
    final = cli("runs", "work-once")
    assert final["status"] == "partial" and final["terminal_reason"] == "budget_exhausted"
    assert final["report"]["counters"]["model_attempts"] == 4
    assert 0 < final["remaining_active_seconds"] < waiting["remaining_active_seconds"]
    assert saved_state(url)[0] == 1
