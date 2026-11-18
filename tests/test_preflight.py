"""Configuration boundaries exercised without credentials or network access."""

import json
import os
import socket
import subprocess
import sys
from decimal import Decimal

import pytest
from pydantic import ValidationError

from api_debugger.cli import main
from api_debugger.config import CommonSettings, LiveWorkerSettings

pytestmark = pytest.mark.offline

LIVE = {
    "AGENT_MODEL_ID": "example-model",
    "AGENT_MODEL_API_VERSION": "v1",
    "GOOGLE_CLOUD_PROJECT": "example-project",
    "GOOGLE_CLOUD_LOCATION": "example-location",
    "LANGGRAPH_STRICT_MSGPACK": "true",
    "MAX_MODEL_TURNS": "15",
    "MAX_TOOL_CALLS": "25",
    "MAX_TRIALS": "3",
    "MAX_LAB_HTTP_REQUESTS": "100",
    "MAX_RUN_TOKENS": "20000",
    "MAX_MODEL_OUTPUT_TOKENS": "2000",
    "MAX_ATTEMPTS_PER_REQUEST": "3",
    "MAX_ACTIVE_SECONDS": "300",
    "MAX_ESTIMATED_RUN_COST": "0.50",
}
BUDGETS = [key for key in LIVE if key.startswith("MAX_")]


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for key in list(os.environ):
        monkeypatch.delenv(key)

    def forbidden(*args, **kwargs):
        raise AssertionError("offline code attempted networking")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)


def live_env(monkeypatch):
    for key, value in LIVE.items():
        monkeypatch.setenv(key, value)


def invoke(capsys, component="worker", mode="live"):
    code = main(["preflight", "--component", component, "--mode", mode])
    output = capsys.readouterr()
    assert output.err == ""
    return code, json.loads(output.out), output.out


def test_valid_live_settings(monkeypatch, capsys):
    live_env(monkeypatch)
    assert LiveWorkerSettings().max_estimated_run_cost == Decimal("0.50")
    code, report, output = invoke(capsys)
    assert code == 0
    assert report["checks"][0] == {"check": "configuration", "status": "passed"}
    assert all(LIVE[key] not in output for key in ("AGENT_MODEL_ID", "GOOGLE_CLOUD_PROJECT"))
    assert next(check for check in report["checks"] if check["check"] == "model_access")["status"] == "not_run"


def test_lab_without_google_or_dotenv(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("APP_EXPOSURE_MODE=invalid\n")
    assert invoke(capsys, "lab", "deterministic")[0] == 0


@pytest.mark.parametrize("field", list(LIVE))
def test_every_live_setting_is_required(field, monkeypatch, capsys):
    live_env(monkeypatch)
    monkeypatch.delenv(field)
    code, report, _ = invoke(capsys)
    assert code != 0
    assert {"field": field.lower(), "type": "missing"} in report["checks"][0]["errors"]


@pytest.mark.parametrize("field", BUDGETS)
@pytest.mark.parametrize("value", ["0", "-1", "NaN", "Infinity", "-Infinity", "inf", "1e1000"])
def test_bad_budgets_fail(field, value, monkeypatch, capsys):
    live_env(monkeypatch)
    monkeypatch.setenv(field, value)
    code, report, _ = invoke(capsys)
    assert code != 0
    assert report["checks"][0]["errors"][0]["field"] == field.lower()


@pytest.mark.parametrize("field", ["AGENT_MODEL_ID", "AGENT_MODEL_API_VERSION", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION"])
@pytest.mark.parametrize("value", ["", "  "])
def test_nonempty_identifiers(field, value, monkeypatch, capsys):
    live_env(monkeypatch)
    monkeypatch.setenv(field, value)
    assert invoke(capsys)[0] != 0


@pytest.mark.parametrize("field,value", [("MAX_ATTEMPTS_PER_REQUEST", "4"), ("MAX_ACTIVE_SECONDS", "86401"), ("MAX_ESTIMATED_RUN_COST", "1001"), ("MAX_MODEL_TURNS", "1000001"), ("MAX_MODEL_OUTPUT_TOKENS", "20001"), ("LANGGRAPH_STRICT_MSGPACK", "false"), ("APP_EXPOSURE_MODE", "public"), ("ARTIFACT_BACKEND", "unknown"), ("ARTIFACT_BACKEND", "gcs")])
def test_upper_bounds_and_compatible_settings(field, value, monkeypatch, capsys):
    live_env(monkeypatch)
    monkeypatch.setenv(field, value)
    assert invoke(capsys)[0] != 0


def test_sanitized_errors(monkeypatch, capsys):
    live_env(monkeypatch)
    canary = "https://user:CANARY_SECRET@host/private?token=CANARY_SECRET"
    monkeypatch.setenv("MAX_RUN_TOKENS", canary)
    monkeypatch.setenv("LANGGRAPH_STRICT_MSGPACK", canary)
    monkeypatch.setenv("DATABASE_URL", canary)
    code, report, output = invoke(capsys)
    assert code != 0
    assert "CANARY" not in output
    assert "https://" not in output
    assert report["checks"][0]["errors"] == [
        {"field": "langgraph_strict_msgpack", "type": "literal_error"},
        {"field": "max_run_tokens", "type": "int_parsing"},
    ]
    with pytest.raises(ValidationError) as error:
        LiveWorkerSettings()
    assert "CANARY" not in str(error.value)


def test_explicit_local_profile_environment_precedence(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("LOG_LEVEL=DEBUG\n")
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    assert CommonSettings(_env_file=path).log_level == "ERROR"


@pytest.mark.parametrize("component,mode,env,expected", [("lab", "deterministic", {}, 0), ("worker", "live", LIVE, 0), ("worker", "live", {}, 1)])
def test_module_exit_codes(component, mode, env, expected):
    result = subprocess.run([sys.executable, "-m", "api_debugger.cli", "preflight", "--component", component, "--mode", mode], env=env, capture_output=True, text=True)
    assert result.returncode == expected
    assert result.stderr == ""
    assert json.loads(result.stdout)["component"] == component


def test_plain_preflight_never_imports_live_probe(monkeypatch, capsys):
    import sys

    live_env(monkeypatch)
    monkeypatch.setitem(sys.modules, "api_debugger.live_probe", None)
    assert invoke(capsys)[0] == 0


def test_live_probe_requires_additional_settings(monkeypatch, capsys):
    live_env(monkeypatch)
    code = main(["preflight", "--component", "worker", "--mode", "live", "--live-probe"])
    output = json.loads(capsys.readouterr().out)
    assert code == 1
    assert {"field": "probe_pricing_revision", "type": "missing"} in output["checks"][0]["errors"]


def test_live_probe_rejects_lab(capsys):
    assert main(["preflight", "--component", "lab", "--mode", "deterministic", "--live-probe"]) == 1
    assert json.loads(capsys.readouterr().out)["checks"][0]["status"] == "failed"


def test_probe_selector_requires_live_flag(monkeypatch, capsys):
    live_env(monkeypatch)
    assert main(["preflight", "--component", "worker", "--mode", "live",
                 "--probe", "structured-output"]) == 1
    assert json.loads(capsys.readouterr().out)["checks"][0]["status"] == "failed"


def test_default_live_probe_remains_round_trip(monkeypatch, capsys):
    from api_debugger import live_probe

    live_env(monkeypatch)
    for key, value in {
        "PROBE_REQUEST_TIMEOUT_SECONDS": "5", "PROBE_INPUT_TOKEN_ALLOWANCE": "4000",
        "PROBE_INPUT_USD_PER_MILLION": "1", "PROBE_OUTPUT_USD_PER_MILLION": "5",
        "PROBE_PRICING_REVISION": "test-v1",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(live_probe, "manual_probe", lambda settings: {"selected": "round-trip"})

    def unexpected(settings):
        raise AssertionError("structured output must require explicit selection")

    monkeypatch.setattr(live_probe, "manual_structured_probe", unexpected)
    assert main(["preflight", "--component", "worker", "--mode", "live", "--live-probe"]) == 0
    assert json.loads(capsys.readouterr().out)["checks"][-1]["selected"] == "round-trip"


@pytest.mark.parametrize("database_url", [None, "postgresql://user:CANARY@remote.invalid/db", "not-a-url-CANARY"])
def test_checkpoint_selector_requires_local_database(monkeypatch, capsys, database_url):
    live_env(monkeypatch)
    for key, value in {
        "PROBE_REQUEST_TIMEOUT_SECONDS": "5", "PROBE_INPUT_TOKEN_ALLOWANCE": "4000",
        "PROBE_INPUT_USD_PER_MILLION": "1", "PROBE_OUTPUT_USD_PER_MILLION": "5",
        "PROBE_PRICING_REVISION": "test-v1",
    }.items():
        monkeypatch.setenv(key, value)
    if database_url is not None:
        monkeypatch.setenv("CHECKPOINT_DATABASE_URL", database_url)
    assert main(["preflight", "--component", "worker", "--mode", "live",
                 "--live-probe", "--probe", "checkpoint-restart"]) == 1
    output = capsys.readouterr().out
    assert "CANARY" not in output
    assert json.loads(output)["checks"][0]["errors"][0]["field"] == "checkpoint_database_url"


def test_checkpoint_selector_routes_to_restart_runner(monkeypatch, capsys):
    from api_debugger import restart_probe

    live_env(monkeypatch)
    for key, value in {
        "PROBE_REQUEST_TIMEOUT_SECONDS": "5", "PROBE_INPUT_TOKEN_ALLOWANCE": "4000",
        "PROBE_INPUT_USD_PER_MILLION": "1", "PROBE_OUTPUT_USD_PER_MILLION": "5",
        "PROBE_PRICING_REVISION": "test-v1",
        "CHECKPOINT_DATABASE_URL": "postgresql://user:CANARY@127.0.0.1/db",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(restart_probe, "manual_checkpoint_restart", lambda settings: {
        "restart": "passed", "grounding": "passed", "accounting": "durable",
        "model_requests": 2, "tool_invocations": 1, "lab_requests": 1})
    assert main(["preflight", "--component", "worker", "--mode", "live",
                 "--live-probe", "--probe", "checkpoint-restart"]) == 0
    output = capsys.readouterr().out
    assert "CANARY" not in output
    assert json.loads(output)["checks"][-1]["restart"] == "passed"


@pytest.mark.parametrize("failure_kind", ["safe", "raw"])
def test_checkpoint_failure_diagnostics_are_sanitized(monkeypatch, capsys, failure_kind):
    from api_debugger import restart_probe
    from api_debugger.probe_diagnostics import CheckpointFailure

    live_env(monkeypatch)
    for key, value in {
        "PROBE_REQUEST_TIMEOUT_SECONDS": "5", "PROBE_INPUT_TOKEN_ALLOWANCE": "4000",
        "PROBE_INPUT_USD_PER_MILLION": "1", "PROBE_OUTPUT_USD_PER_MILLION": "5",
        "PROBE_PRICING_REVISION": "test-v1",
        "CHECKPOINT_DATABASE_URL": "postgresql://user:CANARY@127.0.0.1/db",
    }.items():
        monkeypatch.setenv(key, value)

    def fail(settings):
        if failure_kind == "safe":
            raise CheckpointFailure("second_model_request", "provider_http_403", "resume")
        raise RuntimeError("CANARY raw response, DSN and history")

    monkeypatch.setattr(restart_probe, "manual_checkpoint_restart", fail)
    assert main(["preflight", "--component", "worker", "--mode", "live",
                 "--live-probe", "--probe", "checkpoint-restart"]) == 1
    output = capsys.readouterr()
    assert output.err == ""
    assert "CANARY" not in output.out
    detail = json.loads(output.out)["checks"][-1]["errors"][0]
    assert detail["type"] == "probe_failed"
    if failure_kind == "safe":
        assert detail == {"field": "$", "type": "probe_failed", "process": "resume",
                          "stage": "second_model_request", "code": "provider_http_403"}
    else:
        assert detail == {"field": "$", "type": "probe_failed"}


def lab_checks(capsys, *flags):
    code = main(["preflight", "--component", "lab", "--mode", "deterministic", *flags])
    output = capsys.readouterr()
    assert output.err == ""
    return code, {check["check"]: check for check in json.loads(output.out)["checks"]}, output.out


def test_default_does_not_read_database_or_import_driver(monkeypatch, capsys):
    monkeypatch.setenv("CHECKPOINT_DATABASE_URL", "CANARY_invalid_DSN")
    monkeypatch.setitem(sys.modules, "psycopg", None)
    code, checks, output = lab_checks(capsys)
    assert code == 0
    assert checks["database"]["status"] == "not_run"
    assert "CANARY" not in output
    assert checks["runtime_database_grants"]["prerequisite"].startswith("Phase 5")
    assert checks["mcp"]["prerequisite"].startswith("Phase 2")


def test_default_preflight_ignores_mcp_settings(monkeypatch, capsys):
    monkeypatch.setenv("MCP_SERVER_URL", "http://CANARY.invalid:8765/mcp")
    monkeypatch.setenv("MCP_SERVICE_CREDENTIAL", "CANARY")
    monkeypatch.setitem(sys.modules, "api_debugger.schema_bridge", None)
    code, checks, output = lab_checks(capsys)
    assert code == 0 and checks["mcp"]["status"] == "not_run"
    assert "CANARY" not in output


def test_dependency_flag_without_database_has_explicit_prerequisite(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "psycopg", None)
    code, checks, _ = lab_checks(capsys, "--check-dependencies")
    assert code == 0
    assert checks["database"]["status"] == "not_run"
    assert "CHECKPOINT_DATABASE_URL" in checks["database"]["prerequisite"]


@pytest.mark.parametrize("failure", [None, "missing_directory", "bad_manifest", "bad_hash", "missing_file", "unsafe_filename"])
def test_local_artifacts_and_manifest_via_cli(tmp_path, monkeypatch, capsys, failure):
    import hashlib

    root = tmp_path / "CANARY_PRIVATE"
    root.mkdir()
    model = root / "model.onnx"
    model.write_bytes(b"deterministic fixture, not an actual ONNX model")
    manifest = root / "manifest.json"
    manifest.write_text(json.dumps({
        "model": "fixture-model", "repository": "fixture/repo", "revision": "a" * 40,
        "files": {"../secret" if failure == "unsafe_filename" else "model.onnx": hashlib.sha256(model.read_bytes()).hexdigest()},
    }))
    if failure == "bad_manifest":
        manifest.write_text('{"secret": "CANARY"}')
    if failure == "bad_hash":
        model.write_bytes(b"changed")
    if failure == "missing_file":
        model.unlink()
    monkeypatch.setenv("ARTIFACT_DIRECTORY", str(root / "missing" if failure == "missing_directory" else root))
    monkeypatch.setenv("EMBEDDING_ARTIFACT_MANIFEST", str(manifest))
    monkeypatch.setenv("EMBEDDING_MODEL_PATH", str(root))
    for flags in ((), ("--check-dependencies",)):
        code, checks, output = lab_checks(capsys, *flags)
        assert code == (0 if failure is None else 1)
        assert "CANARY" not in output
        if failure is None:
            assert checks["artifact_presence"]["status"] == "passed"
            assert checks["embedding_manifest"]["status"] == "passed"
            assert checks["embedding_artifacts"]["status"] == "passed"
            assert checks["artifact_presence"]["scope"] == ("read_write" if flags else "directory_presence")
        assert sorted(path.name for path in root.iterdir()) == (
            ["manifest.json"] if failure == "missing_file" else ["manifest.json", "model.onnx"]
        )  # No write-probe artifacts remain.


def test_database_error_is_sanitized_and_failed(monkeypatch, capsys):
    import psycopg

    monkeypatch.setenv("CHECKPOINT_DATABASE_URL", "postgresql://user:CANARY@127.0.0.1/db")
    def fail(*args, **kwargs):
        raise RuntimeError("CANARY DSN server error")
    monkeypatch.setattr(psycopg, "connect", fail)
    code, checks, output = lab_checks(capsys, "--check-dependencies")
    assert code == 1
    assert "CANARY" not in output
    assert checks["database"]["status"] == "failed"
    assert checks["database_identity"]["status"] == "not_run"


def test_missing_local_artifact_cache_is_not_a_manifest_pass(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("EMBEDDING_ARTIFACT_MANIFEST", str(tmp_path / "missing-CANARY.json"))
    code, checks, output = lab_checks(capsys)
    assert code == 1
    assert checks["embedding_manifest"]["status"] == "failed"
    assert checks["embedding_artifacts"]["status"] == "not_run"
    assert "CANARY" not in output
