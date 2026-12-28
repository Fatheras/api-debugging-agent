"""Offline unit checks for the continuous local worker loop and pre-claim validation."""

import json
import os
import socket
import threading

import pytest
from pydantic import SecretStr, ValidationError

from api_debugger import investigation_worker
from api_debugger.cli import main
from api_debugger.config import OperatorAuthSettings, WorkerRuntimeSettings, safe_validation_errors
from api_debugger.durable_execution import OperatorPrincipal
from api_debugger.execution_database import ExecutionError
from api_debugger.investigation import RunContext
from api_debugger.investigation_worker import _build_strict_serializer, run_one_job, run_worker_loop

pytestmark = pytest.mark.offline

TOKEN = "primary-operator-token-24chars"
MCP_TOKEN = "local-mcp-service-token-24"
DB_URL = "postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe"
MCP_URL = "http://127.0.0.1:8765/mcp"


@pytest.fixture(autouse=True)
def isolated_worker_env(monkeypatch):
    for key in list(os.environ):
        if key.upper().startswith((
            "APP_", "DATABASE_", "OPERATOR_", "MCP_", "POSTGRES_", "LANGGRAPH_",
            "AGENT_", "GOOGLE_", "MAX_", "PROBE_",
        )):
            monkeypatch.delenv(key, raising=False)

    def forbidden(*args, **kwargs):
        raise AssertionError("offline test attempted networking")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)


def _settings() -> OperatorAuthSettings:
    return OperatorAuthSettings(
        database_url=SecretStr(DB_URL),
        app_operator_credential=SecretStr(TOKEN),
        app_operator_id="worker-unit",
    )


def _worker_env(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", DB_URL)
    monkeypatch.setenv("APP_OPERATOR_CREDENTIAL", TOKEN)
    monkeypatch.setenv("MCP_SERVER_URL", MCP_URL)
    monkeypatch.setenv("MCP_SERVICE_CREDENTIAL", MCP_TOKEN)
    monkeypatch.setenv("LANGGRAPH_STRICT_MSGPACK", "true")


def _live_worker_env(monkeypatch) -> None:
    _worker_env(monkeypatch)
    monkeypatch.setenv("AGENT_MODE", "live")
    monkeypatch.setenv("AGENT_MODEL_ID", "gemini-3.8-flash")
    monkeypatch.setenv("AGENT_MODEL_API_VERSION", "v1")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")
    monkeypatch.setenv("MAX_MODEL_TURNS", "15")
    monkeypatch.setenv("MAX_TOOL_CALLS", "25")
    monkeypatch.setenv("MAX_TRIALS", "3")
    monkeypatch.setenv("MAX_LAB_HTTP_REQUESTS", "100")
    monkeypatch.setenv("MAX_RUN_TOKENS", "300000")
    monkeypatch.setenv("MAX_MODEL_OUTPUT_TOKENS", "4096")
    monkeypatch.setenv("MAX_ATTEMPTS_PER_REQUEST", "3")
    monkeypatch.setenv("MAX_ACTIVE_SECONDS", "300")
    monkeypatch.setenv("MAX_ESTIMATED_RUN_COST", "0.30")
    monkeypatch.setenv("PROBE_REQUEST_TIMEOUT_SECONDS", "30")
    monkeypatch.setenv("PROBE_INPUT_TOKEN_ALLOWANCE", "45000")
    monkeypatch.setenv("PROBE_INPUT_USD_PER_MILLION", "0.75")
    monkeypatch.setenv("PROBE_OUTPUT_USD_PER_MILLION", "3.75")
    monkeypatch.setenv("PROBE_PRICING_REVISION", "vertex-gemini-3.8-flash-global-2026-11-29")


def test_worker_loop_waits_on_idle_and_stops_cleanly_between_jobs(monkeypatch):
    stop = threading.Event()
    waits: list[float] = []
    monkeypatch.setattr(stop, "wait", lambda timeout=None: waits.append(float(timeout or 0)) or False)
    calls = 0

    def fake_run_one_job(_settings, _credential):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"status": "idle"}
        if calls == 2:
            # Request stop while this job is running; loop must finish it and stop before job 3.
            stop.set()
            return {"run_ref": "run-1", "status": "clarification_required"}
        pytest.fail("worker claimed another job after stop was requested")

    monkeypatch.setattr("api_debugger.investigation_worker.run_one_job", fake_run_one_job)
    monkeypatch.setattr(
        "api_debugger.investigation_worker.validate_worker_runtime",
        lambda *_args, **_kwargs: (OperatorPrincipal(operator_id="worker-unit", allowed_scopes=("primary",)), None),
    )
    results: list[dict[str, object]] = []
    completed = run_worker_loop(
        _settings(), SecretStr(TOKEN), poll_interval=0.25, stop_event=stop,
        install_signal_handlers=False, on_result=results.append,
    )
    assert completed == 1
    assert waits == [0.25]
    assert results == [{"run_ref": "run-1", "status": "clarification_required"}]


def test_worker_cli_stops_on_busy_without_leaking_credentials(monkeypatch, capsys):
    _worker_env(monkeypatch)
    monkeypatch.setattr(
        "api_debugger.investigation_worker.validate_worker_runtime",
        lambda *_args, **_kwargs: (OperatorPrincipal(operator_id="worker-unit", allowed_scopes=("primary",)), None),
    )

    def busy(_settings, _credential):
        raise ExecutionError("WORKER_BUSY")

    monkeypatch.setattr("api_debugger.investigation_worker.run_one_job", busy)
    assert main(["worker", "--poll-interval", "0.1"]) == 1
    output = capsys.readouterr().out
    assert TOKEN not in output
    assert MCP_TOKEN not in output
    lines = [json.loads(line) for line in output.strip().splitlines()]
    assert lines == [{"poll_interval": 0.1, "status": "ready"}, {"error": "WORKER_BUSY", "status": "failed"}]


@pytest.mark.parametrize("command", [["worker", "--poll-interval", "0.1"], ["runs", "work-once"]])
@pytest.mark.parametrize("bad_field,bad_value", [
    ("LANGGRAPH_STRICT_MSGPACK", "false"),
    ("LANGGRAPH_STRICT_MSGPACK", None),
    ("MCP_SERVER_URL", "http://mcp:8765/mcp"),
    ("MCP_SERVICE_CREDENTIAL", None),
    ("MCP_SERVICE_CREDENTIAL", TOKEN),
    ("DATABASE_URL", "postgresql://user:CANARY@postgres:5432/checkpoint_probe"),
])
def test_worker_entry_points_reject_misconfigured_settings_before_claim(
    monkeypatch, capsys, command, bad_field, bad_value,
):
    _worker_env(monkeypatch)
    if bad_value is None:
        monkeypatch.delenv(bad_field, raising=False)
    else:
        monkeypatch.setenv(bad_field, bad_value)
    monkeypatch.setattr(
        investigation_worker, "claim_job", lambda *_args, **_kwargs: pytest.fail("claim_job should not be called"),
    )
    assert main(command) == 1
    captured = capsys.readouterr()
    assert not captured.err
    assert TOKEN not in captured.out
    assert MCP_TOKEN not in captured.out
    assert "CANARY" not in captured.out
    lines = [json.loads(line) for line in captured.out.strip().splitlines()]
    assert len(lines) == 1
    assert lines[0]["status"] == "failed"
    assert lines[0]["error"] == "invalid_configuration"


@pytest.mark.parametrize("entry", ["loop", "once"])
def test_worker_entry_points_reject_ineffective_strict_serialization_before_claim(monkeypatch, entry):
    from langgraph.checkpoint.serde import _msgpack

    _worker_env(monkeypatch)
    monkeypatch.setattr(_msgpack, "STRICT_MSGPACK_ENABLED", False)
    monkeypatch.setattr(
        investigation_worker, "claim_job", lambda *_args, **_kwargs: pytest.fail("claim_job should not be called"),
    )
    ready_called = False

    def on_ready():
        nonlocal ready_called
        ready_called = True

    with pytest.raises(ExecutionError) as err:
        if entry == "loop":
            run_worker_loop(
                _settings(), SecretStr(TOKEN), install_signal_handlers=False, on_ready=on_ready, max_cycles=1,
            )
        else:
            run_one_job(_settings(), SecretStr(TOKEN))
    assert err.value.code == "STRICT_SERIALIZATION_REQUIRED"
    assert not ready_called


@pytest.mark.parametrize("bad_interval", ["0", "-1", "61", "nan", "inf"])
def test_worker_cli_rejects_invalid_poll_interval(bad_interval):
    with pytest.raises(SystemExit) as exc:
        main(["worker", "--poll-interval", bad_interval])
    assert exc.value.code == 2


def test_worker_runtime_settings_default_to_stub_without_live_env(monkeypatch):
    _worker_env(monkeypatch)
    runtime = WorkerRuntimeSettings.from_environment()
    assert runtime.agent_mode == "stub"
    assert runtime.live_settings is None
    loaded = WorkerRuntimeSettings.from_operator_settings(_settings())
    assert loaded.agent_mode == "stub"
    assert loaded.live_settings is None


def test_worker_runtime_settings_accept_complete_live_env(monkeypatch):
    _live_worker_env(monkeypatch)
    runtime = WorkerRuntimeSettings.from_environment()
    assert runtime.agent_mode == "live"
    assert runtime.live_settings is not None
    assert runtime.live_settings.agent_model_id == "gemini-3.8-flash"
    assert runtime.live_settings.google_cloud_project == "demo-project"
    assert runtime.live_settings.google_cloud_location == "global"
    assert runtime.live_settings.probe_pricing_revision == "vertex-gemini-3.8-flash-global-2026-11-29"


@pytest.mark.parametrize("env_key", [
    "DATABASE_URL",
    "APP_OPERATOR_CREDENTIAL",
    "MCP_SERVER_URL",
    "MCP_SERVICE_CREDENTIAL",
    "LANGGRAPH_STRICT_MSGPACK",
])
def test_worker_runtime_settings_require_core_env_fields(monkeypatch, env_key):
    _worker_env(monkeypatch)
    monkeypatch.delenv(env_key)
    with pytest.raises(ValidationError) as err:
        WorkerRuntimeSettings.from_environment()
    assert {"field": env_key.lower(), "type": "missing"} in safe_validation_errors(err.value)


def test_worker_runtime_settings_ignore_live_settings_env_override(monkeypatch):
    _worker_env(monkeypatch)
    monkeypatch.setenv("APP_OPERATOR_ID", "env-operator")
    monkeypatch.setenv("MAX_LAB_HTTP_REQUESTS", "42")
    monkeypatch.setenv("LIVE_SETTINGS", "{not-json")
    stub_runtime = WorkerRuntimeSettings.from_environment()
    assert stub_runtime.agent_mode == "stub"
    assert stub_runtime.live_settings is None
    assert stub_runtime.app_operator_id == "env-operator"
    assert stub_runtime.max_lab_http_requests == 42

    _live_worker_env(monkeypatch)
    monkeypatch.setenv("LIVE_SETTINGS", '{"agent_model_id": "spoofed"}')
    live_runtime = WorkerRuntimeSettings.from_environment()
    assert live_runtime.live_settings is not None
    assert live_runtime.live_settings.agent_model_id == "gemini-3.8-flash"

    monkeypatch.setenv("MAX_RUN_TOKENS", "5000")
    with pytest.raises(ValidationError):
        WorkerRuntimeSettings.from_environment()


def test_worker_runtime_settings_reject_matching_operator_and_mcp_credentials(monkeypatch):
    _worker_env(monkeypatch)
    monkeypatch.setenv("MCP_SERVICE_CREDENTIAL", TOKEN)
    with pytest.raises(ValidationError) as err:
        WorkerRuntimeSettings.from_environment()
    assert TOKEN not in json.dumps(safe_validation_errors(err.value))


@pytest.mark.parametrize("command", [["worker", "--poll-interval", "0.1"], ["runs", "work-once"]])
@pytest.mark.parametrize("bad_field,bad_value", [
    ("AGENT_MODE", "vertex"),
    ("AGENT_MODEL_ID", None),
    ("GOOGLE_CLOUD_PROJECT", None),
    ("GOOGLE_CLOUD_LOCATION", None),
    ("AGENT_MODEL_API_VERSION", None),
    ("PROBE_PRICING_REVISION", None),
    ("MAX_RUN_TOKENS", None),
    ("MAX_RUN_TOKENS", "5000"),
    ("MAX_ESTIMATED_RUN_COST", "0.01"),
])
def test_worker_entry_points_reject_incomplete_live_settings_before_claim(
    monkeypatch, capsys, command, bad_field, bad_value,
):
    _live_worker_env(monkeypatch)
    if bad_value is None:
        monkeypatch.delenv(bad_field, raising=False)
    else:
        monkeypatch.setenv(bad_field, bad_value)
    monkeypatch.setattr(
        investigation_worker, "claim_job", lambda *_args, **_kwargs: pytest.fail("claim_job should not be called"),
    )
    assert main(command) == 1
    captured = capsys.readouterr()
    assert not captured.err
    assert TOKEN not in captured.out
    assert MCP_TOKEN not in captured.out
    lines = [json.loads(line) for line in captured.out.strip().splitlines()]
    assert len(lines) == 1
    assert lines[0]["status"] == "failed"
    assert lines[0]["error"] == "invalid_configuration"


def test_run_context_defaults_legacy_checkpoints_to_stub_and_round_trips(monkeypatch):
    from langgraph.checkpoint.serde import _msgpack

    monkeypatch.setenv("LANGGRAPH_STRICT_MSGPACK", "true")
    monkeypatch.setattr(_msgpack, "STRICT_MSGPACK_ENABLED", True)
    serializer = _build_strict_serializer()
    legacy = RunContext.model_validate({
        "integration_ref": "lab-demo",
        "corpus_snapshot_id": "0" * 64,
        "model_id": "scripted-gemini",
    })
    assert legacy.agent_backend == "stub"
    live = RunContext(
        integration_ref="lab-demo",
        corpus_snapshot_id="0" * 64,
        model_id="gemini-3.8-flash",
        agent_backend="live",
    )
    for item in (legacy, live):
        restored = serializer.loads_typed(serializer.dumps_typed(item))
        assert restored == item
