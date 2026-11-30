"""Exercise the private console over real loopback HTTP with the seeded worker."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
import socket
import subprocess
import sys
import time

import httpx
import psycopg
from pydantic import SecretStr
import pytest

from api_debugger.execution_database import seed_integration
from test_durable_execution import PRIMARY_OP_TOKEN, SECONDARY_OP_TOKEN, _setup_execution_db
from test_observation_mcp import PRIMARY, observation_server

pytestmark = pytest.mark.integration


@contextmanager
def console_server(env: dict[str, str]) -> Iterator[httpx.Client]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    command = [sys.executable, "-m", "api_debugger.cli", "serve-api", "--port", str(port)]
    with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10) as client:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and process.poll() is None:
                    try:
                        response = client.get("/health/live", timeout=0.5)
                    except httpx.TransportError:
                        time.sleep(0.02)
                    else:
                        assert response.status_code == 200 and response.json() == {"status": "alive"}
                        break
                else:
                    pytest.fail("local API CLI did not start")
                yield client
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                stdout, stderr = process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                pytest.fail("local API CLI did not stop")
            for token in (PRIMARY_OP_TOKEN, SECONDARY_OP_TOKEN, PRIMARY):
                assert token not in stdout + stderr


def test_seeded_webhook_http_flow(checkpoint_database):
    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    seed_integration(SecretStr(checkpoint_database), "lab-demo", "events", expected_event="customer.updated")
    env = os.environ | {
        "DATABASE_URL": checkpoint_database, "APP_OPERATOR_CREDENTIAL": PRIMARY_OP_TOKEN,
        "APP_OPERATOR_ID": "console-primary", "APP_OPERATOR_SCOPES": '["primary"]',
        "APP_SECONDARY_OPERATOR_CREDENTIAL": SECONDARY_OP_TOKEN, "APP_SECONDARY_OPERATOR_SCOPES": '["secondary"]',
        "MCP_SERVICE_CREDENTIAL": PRIMARY, "INVESTIGATION_INTEGRATION_REF": "lab-demo",
        "CORPUS_SNAPSHOT_ID": snapshot, "LANGGRAPH_STRICT_MSGPACK": "true",
    }
    for name in ("APP_OPERATOR_BEARER_TOKEN", "INVESTIGATION_EXPECTED_EVENT", "INVESTIGATION_REQUIRED_API_VERSION"):
        env.pop(name, None)

    primary = {"Authorization": f"Bearer {PRIMARY_OP_TOKEN}"}
    restricted = {"Authorization": f"Bearer {SECONDARY_OP_TOKEN}"}

    def work():
        process = subprocess.run(
            [sys.executable, "-m", "api_debugger.cli", "runs", "work-once"],
            env=env, capture_output=True, text=True, timeout=45,
        )
        assert process.returncode == 0, (process.stdout, process.stderr)
        return json.loads(process.stdout)

    def post(client, path, key, data, *, headers=primary, code=202):
        response = client.post(path, headers=headers | {"Idempotency-Key": key}, json=data)
        assert response.status_code == code, response.text
        return response.json()

    symptom = {"integration_ref": "lab-demo", "symptom": "A customer event is missing from the sync."}
    with observation_server(settings={
        "CORPUS_READ_DATABASE_URL": checkpoint_database, "CORPUS_SNAPSHOT_ID": snapshot, "DATABASE_URL": checkpoint_database,
    }) as mcp_url:
        env["MCP_SERVER_URL"] = mcp_url
        with console_server(env) as client:
            assert client.get("/health/ready").json() == {"status": "ready", "checks": {"database": "passed", "mcp": "passed"}}
            assert client.post("/api/runs", headers=primary, json=symptom).status_code == 422
            assert post(client, "/api/runs", "start", symptom, headers=restricted, code=403)["detail"] == "NOT_AUTHORIZED"
            enqueued = post(client, "/api/runs", "start", symptom)
            run_ref = enqueued["run_ref"]
            run_path = f"/api/runs/{run_ref}"
            assert post(client, "/api/runs", "start", symptom) == enqueued | {"reused": True}
            assert post(client, "/api/runs", "start", symptom | {"symptom": "Different"}, code=409)["detail"] == "REQUEST_KEY_CONFLICT"
            assert client.get(run_path).status_code == 401
            assert client.get(run_path, headers={"Authorization": f"Bearer {PRIMARY}"}).status_code == 401
            queued = client.get(run_path, headers=primary).json()
            assert queued["status"] == "queued" and queued["usage"]["model_attempts"] == 0
            assert client.get(f"{run_path}/report", headers=primary).status_code == 404
            assert client.get(f"{run_path}/events?limit=101", headers=primary).status_code == 422

            assert work()["status"] == "clarification_required"
            waiting = client.get(run_path, headers=primary).json()
            assert waiting["usage"]["model_attempts"] == 1
            question = waiting["clarification"]
            assert "customer.updated" in question["allowed_choices"]
            early_page = client.get(f"{run_path}/events", headers=primary).json()
            assert early_page["events"][0]["action"] == "ask_user"
            assert client.get(f"{run_path}/report", headers=primary).json()["status"] == "clarification_required"
            answer_path = f"{run_path}/answers"
            reply = {"question_id": question["question_id"], "event": "customer.updated"}
            assert post(client, answer_path, "answer", reply | {"question_id": "obsolete"}, code=409)["detail"] == "STALE_QUESTION"
            assert post(client, answer_path, "answer", reply, headers=restricted, code=403)["detail"] == "NOT_AUTHORIZED"
            accepted = post(client, answer_path, "answer", reply)
            assert post(client, answer_path, "answer", reply) == accepted | {"reused": True}
            assert post(client, answer_path, "answer", reply | {"event": "customer.created"}, code=409)["detail"] == "REQUEST_KEY_CONFLICT"
            assert post(client, answer_path, "new-key", reply | {"event": "customer.created"}, code=409)["detail"] == "CLARIFICATION_CONFLICT"

            assert work()["status"] == "candidate_ready_for_review"
            review = client.get(run_path, headers=primary).json()
            assert review["clarification"] is None
            assert review["usage"]["trial_http_attempts"] == 18
            proposal = review["proposal"]
            assert proposal["diff"] == [{"path": "/event_type", "before": "customer.created", "after": "customer.updated"}]
            assert proposal["trial_summary"]["candidate_passed"] and proposal["trial_summary"]["healthy_regression_passed"]
            cursor = early_page["next_after"]
            page = client.get(f"{run_path}/events", params={"after": cursor, "limit": 1}, headers=primary).json()
            assert len(page["events"]) == 1 and page["events"][0]["sequence"] == cursor + 1 and page["has_more"]
            for artifact in review["artifacts"]:
                evidence = client.get(f"/api/evidence/{artifact['id']}", headers=primary)
                assert evidence.status_code == 200 and evidence.json()["artifact"] == artifact
            assert {a["kind"] for a in review["artifacts"]} >= {"citation", "observation", "trial"}
            approvals = f"{run_path}/approvals"
            decision = {name: proposal[name] for name in ("proposal_ref", "proposal_revision")} | {"decision": "approved"}
            assert post(client, approvals, "approval", decision | {"proposal_revision": 2}, code=409)["detail"] == "STALE_REVIEW"
            assert post(client, approvals, "approval", decision, headers=restricted, code=403)["detail"] == "NOT_AUTHORIZED"
            with ThreadPoolExecutor(2) as pool:
                attempts = list(pool.map(lambda _: post(client, approvals, "approval", decision), range(2)))
            assert len({attempt["approval_ref"] for attempt in attempts}) == 1
            assert sorted(attempt["reused"] for attempt in attempts) == [False, True]
            approved = next(attempt for attempt in attempts if not attempt["reused"])
            assert post(client, approvals, "approval-copy", decision)["reused"]
            assert post(client, approvals, "approval-other", decision | {"decision": "rejected"}, code=409)["detail"] == "PROPOSAL_ALREADY_DECIDED"
            with psycopg.connect(checkpoint_database) as db:
                assert db.execute(
                    "SELECT count(*) FROM app.jobs WHERE run_ref = %s AND kind = 'review' AND status = 'queued'",
                    (run_ref,),
                ).fetchone() == (1,)

    # A fresh API process can read completed work and replay the committed decision with MCP stopped.
    with console_server(env) as client:
        unready = client.get("/health/ready")
        assert unready.status_code == 503 and unready.json()["checks"] == {"database": "passed", "mcp": "failed"}
        assert work()["status"] == "resolved_verified"
        final = client.get(f"{run_path}/report", headers=primary).json()
        assert final["status"] == "resolved_verified"
        verification = final["proposal"]["verification"]
        assert verification["passed"]
        assert final["resolved_revision"] == verification["verified_revision"]
        assert verification["checks"]["saved"]["event_consumed"] and verification["checks"]["healthy_regression"]["passed"]
        artifact = next(a for a in final["artifacts"] if a["kind"] == "verification")
        evidence_path = f"/api/evidence/{artifact['id']}"
        assert client.get(evidence_path, headers=primary).json()["data"] == verification
        assert post(client, approvals, "approval", decision) == approved | {"reused": True}
        for path in (run_path, f"{run_path}/events", f"{run_path}/report", evidence_path):
            assert client.get(path, headers=restricted).status_code == 403
        assert work() == {"status": "idle"}
        with psycopg.connect(checkpoint_database) as db:
            assert db.execute(
                "SELECT count(*) FROM app.jobs WHERE run_ref = %s AND kind = 'review'", (run_ref,),
            ).fetchone() == (1,)
            assert db.execute("SELECT config_seq, config->>'event_type' FROM app.integrations").fetchone() == (2, "customer.updated")
