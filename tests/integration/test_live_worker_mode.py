"""Integration tests for explicit live Vertex worker mode and stub/live isolation."""

from collections.abc import Mapping
from decimal import Decimal
import json
import os
import subprocess
import sys

from google.oauth2.credentials import Credentials
import httpx
import psycopg
from pydantic import SecretStr
import pytest

from api_debugger import investigation_worker
from api_debugger.config import OperatorAuthSettings
from api_debugger.execution_database import seed_integration
from api_debugger.investigation_cli import DemoTransport
from api_debugger.investigation_worker import run_one_job, run_worker_loop
from api_debugger.live_probe import model_client
from test_console_api import console_server
from test_durable_execution import PRIMARY_OP_TOKEN, _setup_execution_db
from test_observation_mcp import PRIMARY, observation_server

pytestmark = pytest.mark.integration

_LIVE_ENV = {
    "AGENT_MODE": "live",
    "AGENT_MODEL_ID": "gemini-3.8-flash",
    "AGENT_MODEL_API_VERSION": "v1",
    "GOOGLE_CLOUD_PROJECT": "demo-project",
    "GOOGLE_CLOUD_LOCATION": "global",
    "MAX_MODEL_TURNS": "15",
    "MAX_TOOL_CALLS": "25",
    "MAX_TRIALS": "3",
    "MAX_LAB_HTTP_REQUESTS": "100",
    "MAX_RUN_TOKENS": "300000",
    "MAX_MODEL_OUTPUT_TOKENS": "4096",
    "MAX_ATTEMPTS_PER_REQUEST": "3",
    "MAX_ACTIVE_SECONDS": "300",
    "MAX_ESTIMATED_RUN_COST": "0.30",
    "PROBE_REQUEST_TIMEOUT_SECONDS": "30",
    "PROBE_INPUT_TOKEN_ALLOWANCE": "45000",
    "PROBE_INPUT_USD_PER_MILLION": "0.75",
    "PROBE_OUTPUT_USD_PER_MILLION": "3.75",
    "PROBE_PRICING_REVISION": "vertex-gemini-3.8-flash-global-2026-11-29",
}


def _clean_env(base_env: Mapping[str, str]) -> dict[str, str]:
    cleaned = dict(base_env)
    for key in list(cleaned):
        if key.startswith((
            "AGENT_", "GOOGLE_", "MAX_", "PROBE_", "APP_OPERATOR_BEARER_TOKEN",
            "INVESTIGATION_EXPECTED_EVENT", "INVESTIGATION_REQUIRED_API_VERSION",
        )):
            cleaned.pop(key, None)
    return cleaned


def _clear_worker_mode_env(monkeypatch) -> None:
    for key in list(os.environ):
        if key.startswith((
            "AGENT_", "GOOGLE_", "MAX_", "PROBE_", "APP_OPERATOR_BEARER_TOKEN",
            "INVESTIGATION_EXPECTED_EVENT", "INVESTIGATION_REQUIRED_API_VERSION",
        )):
            monkeypatch.delenv(key, raising=False)


def _apply_env(monkeypatch, values: dict[str, str]) -> None:
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def test_incomplete_live_worker_settings_leave_job_queued(checkpoint_database):
    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    seed_integration(SecretStr(checkpoint_database), "lab-demo", "events", expected_event="customer.updated")
    api_env = _clean_env(os.environ) | {
        "DATABASE_URL": checkpoint_database,
        "APP_OPERATOR_CREDENTIAL": PRIMARY_OP_TOKEN,
        "APP_OPERATOR_ID": "console-primary",
        "APP_OPERATOR_SCOPES": '["primary"]',
        "MCP_SERVICE_CREDENTIAL": PRIMARY,
        "INVESTIGATION_INTEGRATION_REF": "lab-demo",
        "CORPUS_SNAPSHOT_ID": snapshot,
        "LANGGRAPH_STRICT_MSGPACK": "true",
    }
    headers = {"Authorization": f"Bearer {PRIMARY_OP_TOKEN}"}

    with observation_server(settings={
        "CORPUS_READ_DATABASE_URL": checkpoint_database,
        "CORPUS_SNAPSHOT_ID": snapshot,
        "DATABASE_URL": checkpoint_database,
    }) as mcp_url:
        api_env["MCP_SERVER_URL"] = mcp_url
        with console_server(api_env) as client:
            assert client.get("/health/ready").json() == {
                "status": "ready",
                "checks": {"database": "passed", "mcp": "passed"},
            }
            created = client.post(
                "/api/runs",
                headers=headers | {"Idempotency-Key": "start-live-incomplete"},
                json={"integration_ref": "lab-demo", "symptom": "A customer event is missing from the sync."},
            )
            assert created.status_code == 202, created.text
            run_ref = created.json()["run_ref"]

            for command in (["worker", "--poll-interval", "0.1"], ["runs", "work-once"]):
                for missing_key in ("GOOGLE_CLOUD_PROJECT", "PROBE_PRICING_REVISION"):
                    bad_env = api_env | _LIVE_ENV
                    bad_env.pop(missing_key)
                    process = subprocess.run(
                        [sys.executable, "-m", "api_debugger.cli", *command],
                        env=bad_env, capture_output=True, text=True, timeout=30,
                    )
                    assert process.returncode == 1, (process.stdout, process.stderr)
                    assert PRIMARY_OP_TOKEN not in process.stdout
                    assert PRIMARY not in process.stdout
                    payload = json.loads(process.stdout)
                    assert payload["status"] == "failed"
                    assert payload["error"] == "invalid_configuration"

            with psycopg.connect(checkpoint_database) as conn:
                run_row = conn.execute(
                    "SELECT status, agent_backend, model_id FROM app.runs WHERE run_ref = %s",
                    (run_ref,),
                ).fetchone()
                assert run_row == ("queued", None, "scripted-gemini")
                job_row = conn.execute(
                    "SELECT status, worker_id, claim_id FROM app.jobs WHERE run_ref = %s",
                    (run_ref,),
                ).fetchone()
                assert job_row == ("queued", None, None)


def test_live_worker_resume_pinning_usage_and_stub_isolation(checkpoint_database, monkeypatch):
    from langgraph.checkpoint.serde import _msgpack

    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    seed_integration(SecretStr(checkpoint_database), "lab-demo", "events", expected_event="customer.updated")
    _clear_worker_mode_env(monkeypatch)
    monkeypatch.setattr(_msgpack, "STRICT_MSGPACK_ENABLED", True)

    api_env = _clean_env(os.environ) | {
        "DATABASE_URL": checkpoint_database,
        "APP_OPERATOR_CREDENTIAL": PRIMARY_OP_TOKEN,
        "APP_OPERATOR_ID": "console-primary",
        "APP_OPERATOR_SCOPES": '["primary"]',
        "MCP_SERVICE_CREDENTIAL": PRIMARY,
        "INVESTIGATION_INTEGRATION_REF": "lab-demo",
        "CORPUS_SNAPSHOT_ID": snapshot,
        "LANGGRAPH_STRICT_MSGPACK": "true",
    }
    headers = {"Authorization": f"Bearer {PRIMARY_OP_TOKEN}"}

    vertex_requests: list[str] = []
    inner_transport = DemoTransport()

    class UsageVertexTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            vertex_requests.append(str(request.url))
            response = inner_transport(request)
            payload = json.loads(response.content)
            payload["usageMetadata"] = {
                "promptTokenCount": 1200,
                "candidatesTokenCount": 120,
                "thoughtsTokenCount": 30,
                "totalTokenCount": 1350,
            }
            return httpx.Response(200, json=payload)

    def fake_live_model_client(settings, *, credentials=None, transport=None):
        if credentials is None and transport is None:
            return model_client(
                settings,
                credentials=Credentials(token="mock-vertex-adc"),
                transport=UsageVertexTransport(),
            )
        return model_client(settings, credentials=credentials, transport=transport)

    monkeypatch.setattr(investigation_worker, "model_client", fake_live_model_client)

    with observation_server(settings={
        "CORPUS_READ_DATABASE_URL": checkpoint_database,
        "CORPUS_SNAPSHOT_ID": snapshot,
        "DATABASE_URL": checkpoint_database,
    }) as mcp_url:
        api_env["MCP_SERVER_URL"] = mcp_url
        with console_server(api_env) as client:
            # First prove default stub compatibility through API -> default worker (no live env vars).
            stub_start = client.post(
                "/api/runs",
                headers=headers | {"Idempotency-Key": "start-stub-run"},
                json={"integration_ref": "lab-demo", "symptom": "A customer event is missing from the sync."},
            )
            assert stub_start.status_code == 202, stub_start.text
            stub_run_ref = stub_start.json()["run_ref"]

            _apply_env(monkeypatch, api_env)
            op_settings = OperatorAuthSettings(
                database_url=SecretStr(checkpoint_database),
                app_operator_credential=SecretStr(PRIMARY_OP_TOKEN),
                app_operator_id="worker-unit",
            )
            stub_paused = run_one_job(op_settings, SecretStr(PRIMARY_OP_TOKEN))
            assert stub_paused["run_ref"] == stub_run_ref
            assert stub_paused["status"] == "clarification_required"
            assert vertex_requests == []

            # A live worker must not claim a paused stub run.
            _apply_env(monkeypatch, _LIVE_ENV)
            assert run_one_job(op_settings, SecretStr(PRIMARY_OP_TOKEN)) == {"status": "idle"}

            # Finish the stub clarification so no queued job remains before testing the live run.
            stub_reply = client.post(
                f"/api/runs/{stub_run_ref}/answers",
                headers=headers | {"Idempotency-Key": "answer-stub-run"},
                json={"question_id": stub_paused["question_id"], "event": "customer.updated"},
            )
            assert stub_reply.status_code == 202
            _clear_worker_mode_env(monkeypatch)
            _apply_env(monkeypatch, api_env)
            assert run_one_job(op_settings, SecretStr(PRIMARY_OP_TOKEN))["status"] == "candidate_ready_for_review"

            # Now enqueue a fresh API run while API & MCP still have no Vertex settings.
            live_start = client.post(
                "/api/runs",
                headers=headers | {"Idempotency-Key": "start-live-run"},
                json={"integration_ref": "lab-demo", "symptom": "A customer event is missing from the sync."},
            )
            assert live_start.status_code == 202, live_start.text
            live_run_ref = live_start.json()["run_ref"]
            run_path = f"/api/runs/{live_run_ref}"

            # Claim and execute Turn 1 via continuous worker loop in live mode.
            _apply_env(monkeypatch, _LIVE_ENV)
            loop_results: list[dict[str, object]] = []
            completed = run_worker_loop(
                op_settings, SecretStr(PRIMARY_OP_TOKEN),
                install_signal_handlers=False, max_cycles=1, on_result=loop_results.append,
            )
            assert completed == 1
            assert len(loop_results) == 1
            assert loop_results[0]["run_ref"] == live_run_ref
            assert loop_results[0]["status"] == "clarification_required"
            assert len(vertex_requests) == 1
            assert "demo-project/locations/global/publishers/google/models/gemini-3.8-flash:generateContent" in vertex_requests[0]

            turn1_view = client.get(run_path, headers=headers).json()
            assert turn1_view["status"] == "clarification_required"
            assert turn1_view["agent_backend"] == "live"
            assert turn1_view["model_id"] == "gemini-3.8-flash"
            assert turn1_view["budget"]["max_run_tokens"] == 300000
            assert turn1_view["budget"]["max_model_turns"] == 15
            assert turn1_view["usage"]["model_attempts"] == 1
            assert turn1_view["usage"]["tokens_reserved"] == 49096
            assert turn1_view["usage"]["tokens_charged"] == 1350
            assert Decimal(turn1_view["usage"]["estimated_cost_charged_usd"]) == Decimal("0.0014625")
            assert turn1_view["usage"]["provider_usage"] == {
                "responses": 1,
                "prompt_token_count": 1200,
                "candidates_token_count": 120,
                "thoughts_token_count": 30,
                "total_token_count": 1350,
            }

            with psycopg.connect(checkpoint_database) as conn:
                bound_row = conn.execute(
                    "SELECT r.agent_backend, r.model_id, t.budget->>'probe_pricing_revision' "
                    "FROM app.runs r JOIN app.investigation_threads t USING (run_ref) WHERE r.run_ref = %s",
                    (live_run_ref,),
                ).fetchone()
                assert bound_row == ("live", "gemini-3.8-flash", "vertex-gemini-3.8-flash-global-2026-11-29")

            # Answer clarification over API.
            ans = client.post(
                f"{run_path}/answers",
                headers=headers | {"Idempotency-Key": "answer-live-run"},
                json={"question_id": turn1_view["clarification"]["question_id"], "event": "customer.updated"},
            )
            assert ans.status_code == 202, ans.text

            # Neither a stub worker nor a differently configured live worker may claim the paused live job.
            _clear_worker_mode_env(monkeypatch)
            _apply_env(monkeypatch, api_env)
            assert run_one_job(op_settings, SecretStr(PRIMARY_OP_TOKEN)) == {"status": "idle"}

            _apply_env(monkeypatch, _LIVE_ENV | {"AGENT_MODEL_ID": "gemini-3.8-pro"})
            assert run_one_job(op_settings, SecretStr(PRIMARY_OP_TOKEN)) == {"status": "idle"}

            _apply_env(monkeypatch, _LIVE_ENV | {"GOOGLE_CLOUD_LOCATION": "us-central1"})
            assert run_one_job(op_settings, SecretStr(PRIMARY_OP_TOKEN)) == {"status": "idle"}

            # Matching live worker resumes via works-once, completes MCP investigation, and settles usage.
            _apply_env(monkeypatch, _LIVE_ENV)
            waiting_review = run_one_job(op_settings, SecretStr(PRIMARY_OP_TOKEN))
            assert waiting_review["run_ref"] == live_run_ref
            assert waiting_review["status"] == "candidate_ready_for_review"
            assert len(vertex_requests) == 4

            review_view = client.get(run_path, headers=headers).json()
            assert review_view["agent_backend"] == "live"
            assert review_view["model_id"] == "gemini-3.8-flash"
            assert review_view["usage"]["model_attempts"] == 4
            assert review_view["usage"]["tokens_reserved"] == 196384
            assert review_view["usage"]["tokens_charged"] == 5400
            assert Decimal(review_view["usage"]["estimated_cost_charged_usd"]) == Decimal("0.00585")
            assert review_view["usage"]["provider_usage"] == {
                "responses": 4,
                "prompt_token_count": 4800,
                "candidates_token_count": 480,
                "thoughts_token_count": 120,
                "total_token_count": 5400,
            }
            proposal = review_view["proposal"]
            assert proposal["diff"] == [{"path": "/event_type", "before": "customer.created", "after": "customer.updated"}]

            # Human approval + live worker apply + verification.
            approved = client.post(
                f"{run_path}/approvals",
                headers=headers | {"Idempotency-Key": "approve-live-run"},
                json={
                    "proposal_ref": proposal["proposal_ref"],
                    "proposal_revision": proposal["proposal_revision"],
                    "decision": "approved",
                },
            )
            assert approved.status_code == 202, approved.text

            # Stub worker cannot claim the review job of a live run.
            _clear_worker_mode_env(monkeypatch)
            _apply_env(monkeypatch, api_env)
            assert run_one_job(op_settings, SecretStr(PRIMARY_OP_TOKEN)) == {"status": "idle"}

            # Matching live worker applies and verifies.
            _apply_env(monkeypatch, _LIVE_ENV)
            final = run_one_job(op_settings, SecretStr(PRIMARY_OP_TOKEN))
            assert final["run_ref"] == live_run_ref
            assert final["status"] == "resolved_verified"
            assert final["apply_outcome"]["checks"]["saved"]["event_consumed"]
            assert final["apply_outcome"]["checks"]["healthy_regression"]["passed"]

            final_view = client.get(run_path, headers=headers).json()
            assert final_view["status"] == "resolved_verified"
            assert final_view["agent_backend"] == "live"
            assert final_view["model_id"] == "gemini-3.8-flash"
            assert final_view["operation_sequences"]["previous_seq"] == 1
            assert final_view["operation_sequences"]["applied_seq"] == 2
            assert final_view["operation_sequences"]["restored_seq"] is None
            assert final_view["usage"]["tokens_charged"] == 5400

            final_report = client.get(f"{run_path}/report", headers=headers).json()
            assert final_report["status"] == "resolved_verified"
            assert final_report["proposal"]["verification"]["passed"]
            assert final_report["investigation"]["context"]["agent_backend"] == "live"
            assert final_report["investigation"]["context"]["model_id"] == "gemini-3.8-flash"
            assert final_report["investigation"]["counters"]["tokens_charged"] == 5400
            assert len(vertex_requests) == 4
