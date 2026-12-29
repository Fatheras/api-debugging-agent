"""Exercise the private console over real loopback HTTP with the seeded worker."""

from collections.abc import Iterator, Mapping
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

from api_debugger.config import APIServerSettings, WorkerRuntimeSettings
from api_debugger.execution_database import seed_integration
from test_durable_execution import PRIMARY_OP_TOKEN, SECONDARY_OP_TOKEN, _setup_execution_db
from test_observation_mcp import PRIMARY, observation_server

pytestmark = pytest.mark.integration

_STRIPPED_ENV_PREFIXES = (
    "AGENT_",
    "GOOGLE_",
    "MAX_",
    "PROBE_",
    "ARTIFACT_",
    "LIVE_",
    "GCS_",
    "APP_OPERATOR_",
    "INVESTIGATION_",
    "CHECKPOINT_",
    "CORPUS_",
    "MCP_",
    "POSTGRES_",
    "DATABASE_URL",
    "OPERATOR_DATABASE_URL",
    "WEB_DIST_DIR",
    "LANGGRAPH_STRICT_MSGPACK",
)


def _scripted_console_env(
    base_env: Mapping[str, str],
    checkpoint_database: str,
    snapshot: str,
    *,
    mcp_url: str | None = None,
) -> dict[str, str]:
    """Build an isolated subprocess environment pinned to stub mode and local artifacts."""
    env = {
        key: value
        for key, value in base_env.items()
        if not key.upper().startswith(_STRIPPED_ENV_PREFIXES)
    }
    env.update({
        "AGENT_MODE": "stub",
        "ARTIFACT_BACKEND": "local",
        "DATABASE_URL": checkpoint_database,
        "APP_OPERATOR_CREDENTIAL": PRIMARY_OP_TOKEN,
        "APP_OPERATOR_ID": "console-primary",
        "APP_OPERATOR_SCOPES": '["primary"]',
        "APP_SECONDARY_OPERATOR_CREDENTIAL": SECONDARY_OP_TOKEN,
        "APP_SECONDARY_OPERATOR_SCOPES": '["secondary"]',
        "MCP_SERVICE_CREDENTIAL": PRIMARY,
        "INVESTIGATION_INTEGRATION_REF": "lab-demo",
        "CORPUS_SNAPSHOT_ID": snapshot,
        "LANGGRAPH_STRICT_MSGPACK": "true",
    })
    if mcp_url is not None:
        env["MCP_SERVER_URL"] = mcp_url
    return env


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
    assert snapshot is not None
    seed_integration(SecretStr(checkpoint_database), "lab-demo", "events", expected_event="customer.updated")
    env = _scripted_console_env(os.environ, checkpoint_database, snapshot)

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
            assert queued["agent_backend"] is None
            assert queued["model_id"] is None
            assert queued["symptom"] == symptom["symptom"]
            assert queued["operation_sequences"] is None
            assert client.get(f"{run_path}/report", headers=primary).status_code == 404
            assert client.get(f"{run_path}/events?limit=101", headers=primary).status_code == 422

            assert work()["status"] == "clarification_required"
            waiting = client.get(run_path, headers=primary).json()
            assert waiting["agent_backend"] == "stub"
            assert waiting["model_id"] == "scripted-gemini"
            assert waiting["symptom"] == symptom["symptom"]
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
            requeued = client.get(run_path, headers=primary).json()
            assert requeued["status"] == "queued"
            assert requeued["agent_backend"] == "stub"
            assert requeued["model_id"] == "scripted-gemini"

            assert work()["status"] == "candidate_ready_for_review"
            review = client.get(run_path, headers=primary).json()
            assert review["agent_backend"] == "stub"
            assert review["model_id"] == "scripted-gemini"
            assert review["operation_sequences"] is None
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
            requeued_review = client.get(run_path, headers=primary).json()
            assert requeued_review["status"] == "queued"
            assert requeued_review["agent_backend"] == "stub"
            assert requeued_review["model_id"] == "scripted-gemini"

    # A fresh API process can read completed work and replay the committed decision with MCP stopped.
    with console_server(env) as client:
        unready = client.get("/health/ready")
        assert unready.status_code == 503 and unready.json()["checks"] == {"database": "passed", "mcp": "failed"}
        assert work()["status"] == "resolved_verified"
        final_status = client.get(run_path, headers=primary).json()
        assert final_status["status"] == "resolved_verified"
        assert final_status["agent_backend"] == "stub"
        assert final_status["model_id"] == "scripted-gemini"
        assert final_status["operation_sequences"] == {
            "operation_id": final_status["proposal"]["latest_operation"]["operation_id"],
            "previous_seq": 1,
            "applied_seq": 2,
            "restored_seq": None,
        }
        final = client.get(f"{run_path}/report", headers=primary).json()
        assert final["status"] == "resolved_verified"
        assert "operation_sequences" not in final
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


def test_scripted_console_env_blocks_inherited_live_and_cloud_settings(monkeypatch):
    inert_poison = {
        "AGENT_MODE": "live",
        "agent_mode": "live",
        "AGENT_MODEL_ID": "gemini-inert-fake",
        "AGENT_MODEL_API_VERSION": "v1",
        "GOOGLE_CLOUD_PROJECT": "inert-fake-project",
        "GOOGLE_CLOUD_LOCATION": "global",
        "GOOGLE_APPLICATION_CREDENTIALS": "/nonexistent/inert-creds.json",
        "MAX_MODEL_TURNS": "99",
        "PROBE_PRICING_REVISION": "inert-fake-rev",
        "LIVE_SETTINGS": '{"agent_model_id": "inert"}',
        "ARTIFACT_BACKEND": "gcs",
        "artifact_backend": "gcs",
        "ARTIFACT_BUCKET": "inert-fake-bucket",
        "GCS_BUCKET": "inert-fake-bucket",
        "APP_OPERATOR_BEARER_TOKEN": "inert-stale-operator-token-24",
    }
    for key, value in inert_poison.items():
        monkeypatch.setenv(key, value)

    sanitized = _scripted_console_env(
        os.environ,
        "postgresql://checkpoint:local@127.0.0.1:55432/checkpoint_probe",
        "a" * 64,
        mcp_url="http://127.0.0.1:8765/mcp",
    )
    assert sanitized["AGENT_MODE"] == "stub"
    assert sanitized["ARTIFACT_BACKEND"] == "local"
    for key in inert_poison:
        if key not in ("AGENT_MODE", "ARTIFACT_BACKEND"):
            assert key not in sanitized

    for key in list(os.environ):
        monkeypatch.delenv(key, raising=False)
    for key, value in sanitized.items():
        monkeypatch.setenv(key, value)

    worker_cfg = WorkerRuntimeSettings.from_environment()
    api_cfg = APIServerSettings.from_environment()
    assert worker_cfg.agent_mode == "stub"
    assert worker_cfg.live_settings is None
    assert worker_cfg.artifact_backend == "local"
    assert worker_cfg.artifact_bucket is None
    assert api_cfg.artifact_backend == "local"
    assert api_cfg.artifact_bucket is None


def test_seeded_webhook_rejection_preserves_original_state(checkpoint_database, monkeypatch):
    # Poison inherited env with inert fake live/GCS settings to prove isolation holds end to end.
    monkeypatch.setenv("AGENT_MODE", "live")
    monkeypatch.setenv("AGENT_MODEL_ID", "gemini-inert-fake")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "inert-fake-project")
    monkeypatch.setenv("ARTIFACT_BACKEND", "gcs")
    monkeypatch.setenv("ARTIFACT_BUCKET", "inert-fake-bucket")

    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    assert snapshot is not None
    seed_integration(SecretStr(checkpoint_database), "lab-demo", "events", expected_event="customer.updated")
    env = _scripted_console_env(os.environ, checkpoint_database, snapshot)

    primary = {"Authorization": f"Bearer {PRIMARY_OP_TOKEN}"}

    def work():
        process = subprocess.run(
            [sys.executable, "-m", "api_debugger.cli", "runs", "work-once"],
            env=env, capture_output=True, text=True, timeout=45,
        )
        assert process.returncode == 0, (process.stdout, process.stderr)
        return json.loads(process.stdout)

    def post(client, path, key, data, *, code=202):
        response = client.post(path, headers=primary | {"Idempotency-Key": key}, json=data)
        assert response.status_code == code, response.text
        return response.json()

    symptom = {"integration_ref": "lab-demo", "symptom": "A customer event is missing from the sync.", "expected_event": None}
    with observation_server(settings={
        "CORPUS_READ_DATABASE_URL": checkpoint_database, "CORPUS_SNAPSHOT_ID": snapshot, "DATABASE_URL": checkpoint_database,
    }) as mcp_url:
        env["MCP_SERVER_URL"] = mcp_url
        with console_server(env) as client:
            enqueued = post(client, "/api/runs", "rej-start", symptom)
            run_ref = enqueued["run_ref"]
            run_path = f"/api/runs/{run_ref}"
            queued = client.get(run_path, headers=primary).json()
            assert queued["agent_backend"] is None and queued["model_id"] is None

            assert work()["status"] == "clarification_required"
            waiting = client.get(run_path, headers=primary).json()
            assert waiting["agent_backend"] == "stub" and waiting["model_id"] == "scripted-gemini"
            post(
                client,
                f"{run_path}/answers",
                "rej-answer",
                {"question_id": waiting["clarification"]["question_id"], "event": "customer.updated"},
            )
            assert work()["status"] == "candidate_ready_for_review"
            review = client.get(run_path, headers=primary).json()
            proposal = review["proposal"]
            assert review["agent_backend"] == "stub" and review["model_id"] == "scripted-gemini"

            rejected = post(
                client,
                f"{run_path}/approvals",
                "rej-decision",
                {
                    "proposal_ref": proposal["proposal_ref"],
                    "proposal_revision": proposal["proposal_revision"],
                    "decision": "rejected",
                    "reason": "Hold for maintenance window",
                },
            )
            assert rejected["decision"] == "rejected"
            assert work()["status"] == "diagnosed"

            final_status = client.get(run_path, headers=primary).json()
            assert final_status["status"] == "diagnosed"
            assert final_status["terminal_reason"] == "proposal_rejected"
            assert final_status["agent_backend"] == "stub"
            assert final_status["model_id"] == "scripted-gemini"
            assert final_status["operation_sequences"] is None
            assert final_status["proposal"]["status"] == "rejected"
            assert final_status["proposal"]["approval"]["decision"] == "rejected"
            assert final_status["proposal"]["approval"]["reason"] == "Hold for maintenance window"
            assert final_status["proposal"]["latest_operation"] is None
            assert final_status["proposal"]["verification"] is None
            assert final_status["export"] is None

            with psycopg.connect(checkpoint_database) as db:
                assert db.execute("SELECT config_seq, config->>'event_type' FROM app.integrations").fetchone() == (1, "customer.created")
                assert db.execute("SELECT count(*) FROM app.operations WHERE run_ref = %s", (run_ref,)).fetchone() == (0,)
                assert db.execute("SELECT count(*) FROM app.verification_results WHERE run_ref = %s", (run_ref,)).fetchone() == (0,)
