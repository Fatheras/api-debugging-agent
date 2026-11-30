"""Offline tests for loopback defaults and explicit private service networking."""

import asyncio
from contextlib import contextmanager
import json
import os
import socket

import httpx
from psycopg.conninfo import conninfo_to_dict
import pytest
from pydantic import SecretStr, ValidationError

from api_debugger import corpus_database
from api_debugger.config import (
    APIServerSettings,
    CheckpointRestartSettings,
    CorpusIndexSettings,
    CorpusReadSettings,
    ExecutionDatabaseSettings,
    InvestigationConnectionSettings,
    InvestigationMCPSettings,
    LocalDependencySettings,
    LocalMCPSettings,
    OperatorAuthSettings,
    OperatorDatabaseSettings,
    WorkerRuntimeSettings,
    safe_validation_errors,
)
from api_debugger.console_api import serve_local_api
from api_debugger.corpus_database import corpus_connection
from api_debugger.corpus_sources import CorpusError
from api_debugger.evaluation_run import EvaluationDatabaseSettings
from api_debugger.execution_database import ExecutionError, local_execution_conninfo
from api_debugger.lab.customer_client import EventSyncConfig
from api_debugger.lab.observations import IntegrationObservation
from api_debugger.local_checks import database_checks
from api_debugger.mcp_server import IntegrationScope, observation_app, serve_local_mcp
from api_debugger.mcp_transport import loopback_config, server_config

pytestmark = pytest.mark.offline

MCP_TOKEN = "local-mcp-service-token-24chars"
OP_TOKEN = "primary-operator-token-24chars"
SNAPSHOT = "a" * 64
LOOPBACK_DB = "postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe"
PRIVATE_DB = "postgresql://app_runtime:secret-pass@postgres:5432/checkpoint_probe"


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith((
            "API_", "APP_", "CHECKPOINT_", "CORPUS_", "DATABASE_", "EVAL_",
            "INVESTIGATION_", "LANGGRAPH_", "MCP_", "OPERATOR_", "POSTGRES_",
        )):
            monkeypatch.delenv(key, raising=False)

    real_socket = socket.socket

    def forbidden_socket(*args, **kwargs):
        family = args[0] if args else kwargs.get("family", socket.AF_INET)
        if family == socket.AF_UNIX:
            return real_socket(*args, **kwargs)
        raise AssertionError("offline test attempted networking")

    def forbidden(*args, **kwargs):
        raise AssertionError("offline test attempted networking")

    monkeypatch.setattr(socket, "socket", forbidden_socket)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)


def test_default_profile_remains_loopback_strict():
    api = APIServerSettings(database_url=SecretStr(LOOPBACK_DB), app_operator_credential=SecretStr(OP_TOKEN))
    assert api.api_bind_host == "127.0.0.1"
    assert api.api_port == 8000
    assert api.postgres_trusted_hosts == ()
    assert api.mcp_trusted_urls == ()

    mcp = LocalMCPSettings(mcp_local_token=SecretStr(MCP_TOKEN))
    assert mcp.mcp_bind_host == "127.0.0.1"
    assert mcp.mcp_port == 8765
    assert mcp.mcp_allowed_hosts == ("127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*")
    assert mcp.mcp_allowed_origins == ("http://127.0.0.1:*", "http://localhost:*")

    assert loopback_config(object()).host == "127.0.0.1"  # type: ignore[arg-type]

    for bad_db in (
        PRIVATE_DB,
        "postgresql://app_runtime:secret@127.0.0.2:5432/checkpoint_probe",
        "postgresql://app_runtime:secret@10.0.0.5:5432/checkpoint_probe",
    ):
        for builder in (
            lambda dsn: ExecutionDatabaseSettings(database_url=SecretStr(dsn)),
            lambda dsn: OperatorDatabaseSettings(operator_database_url=SecretStr(dsn)),
            lambda dsn: CorpusIndexSettings(corpus_database_url=SecretStr(dsn)),
            lambda dsn: CorpusReadSettings(corpus_read_database_url=SecretStr(dsn)),
            lambda dsn: LocalMCPSettings(mcp_local_token=SecretStr(MCP_TOKEN), database_url=SecretStr(dsn)),
            lambda dsn: EvaluationDatabaseSettings(eval_database_url=SecretStr(dsn)),
        ):
            with pytest.raises(ValidationError):
                builder(bad_db)

        with pytest.raises(ExecutionError) as exec_err:
            local_execution_conninfo(SecretStr(bad_db))
        assert exec_err.value.code == "INVALID_DATABASE_URL"

        with pytest.raises(CorpusError) as corpus_err:
            with corpus_connection(SecretStr(bad_db)):
                pass
        assert str(corpus_err.value) == "invalid_corpus_database_url"

    for bad_mcp in ("http://mcp:8765/mcp", "http://127.0.0.2:8765/mcp", "http://127.0.0.1/mcp"):
        with pytest.raises(ValidationError):
            LocalDependencySettings(mcp_server_url=bad_mcp)
        with pytest.raises(ValidationError):
            InvestigationMCPSettings(mcp_server_url=bad_mcp, mcp_service_credential=SecretStr(MCP_TOKEN))


def test_diagnostic_probes_stay_loopback_even_with_private_targets_configured():
    with pytest.raises(ValidationError) as err:
        CheckpointRestartSettings(
            agent_model_id="m", agent_model_api_version="v1",
            google_cloud_project="p", google_cloud_location="l", langgraph_strict_msgpack="true",
            max_model_turns=2, max_tool_calls=1, max_trials=1, max_lab_http_requests=1,
            max_run_tokens=1000, max_model_output_tokens=100, max_attempts_per_request=1,
            max_active_seconds=60, max_estimated_run_cost="0.50",
            probe_request_timeout_seconds=10, probe_input_token_allowance=500,
            probe_input_usd_per_million="1", probe_output_usd_per_million="2", probe_pricing_revision="v1",
            postgres_trusted_hosts=("postgres",),
            checkpoint_database_url=SecretStr(PRIVATE_DB),
        )
    assert safe_validation_errors(err.value)[0]["field"] == "checkpoint_database_url"

    dep = LocalDependencySettings(
        postgres_trusted_hosts=("postgres",),
        checkpoint_database_url=SecretStr(PRIVATE_DB),
    )
    checks = database_checks(dep, True)
    assert checks[0] == {"check": "database", "status": "failed", "code": "local_database_check_failed"}


def test_explicit_private_deployment_configuration_and_validation(monkeypatch):
    monkeypatch.setenv("API_BIND_HOST", "0.0.0.0")
    monkeypatch.setenv("API_PORT", "8080")
    monkeypatch.setenv("MCP_BIND_HOST", "0.0.0.0")
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", '["mcp:8765", "127.0.0.1:8765"]')
    monkeypatch.setenv("MCP_TRUSTED_URLS", '["http://mcp:8765/mcp"]')
    monkeypatch.setenv("POSTGRES_TRUSTED_HOSTS", '["postgres"]')
    monkeypatch.setenv("DATABASE_URL", PRIVATE_DB)
    monkeypatch.setenv("OPERATOR_DATABASE_URL", PRIVATE_DB)
    monkeypatch.setenv("CORPUS_DATABASE_URL", PRIVATE_DB)
    monkeypatch.setenv("CORPUS_READ_DATABASE_URL", PRIVATE_DB)
    monkeypatch.setenv("EVAL_DATABASE_URL", PRIVATE_DB)
    monkeypatch.setenv("APP_OPERATOR_CREDENTIAL", OP_TOKEN)
    monkeypatch.setenv("MCP_LOCAL_TOKEN", MCP_TOKEN)
    monkeypatch.setenv("MCP_SERVICE_CREDENTIAL", MCP_TOKEN)
    monkeypatch.setenv("MCP_SERVER_URL", "http://mcp:8765/mcp")
    monkeypatch.setenv("INVESTIGATION_INTEGRATION_REF", "lab-demo")
    monkeypatch.setenv("CORPUS_SNAPSHOT_ID", SNAPSHOT)
    monkeypatch.setenv("LANGGRAPH_STRICT_MSGPACK", "true")

    api = APIServerSettings.from_environment()
    assert api.api_bind_host == "0.0.0.0" and api.api_port == 8080
    assert server_config(object(), host=api.api_bind_host, port=api.api_port).host == "0.0.0.0"  # type: ignore[arg-type]

    mcp = LocalMCPSettings.from_environment()
    assert mcp.mcp_bind_host == "0.0.0.0"
    assert mcp.mcp_allowed_hosts == ("mcp:8765", "127.0.0.1:8765")
    assert mcp.postgres_trusted_hosts == ("postgres",)

    assert OperatorDatabaseSettings.from_environment().postgres_trusted_hosts == ("postgres",)
    assert CorpusIndexSettings.from_environment().postgres_trusted_hosts == ("postgres",)
    assert EvaluationDatabaseSettings.from_environment().postgres_trusted_hosts == ("postgres",)
    assert InvestigationConnectionSettings.from_environment().mcp_server_url == "http://mcp:8765/mcp"
    assert WorkerRuntimeSettings.from_environment().mcp_server_url == "http://mcp:8765/mcp"

    # Untrusted targets remain rejected even when other private targets are enabled.
    for bad_host in ("8.8.8.8", "169.254.169.254", "evil.invalid", "0.0.0.0:8000", ""):
        with pytest.raises(ValidationError):
            APIServerSettings(
                database_url=SecretStr(LOOPBACK_DB),
                app_operator_credential=SecretStr(OP_TOKEN),
                api_bind_host=bad_host,
            )
    for bad_allowed in ('[]', '""', '["*"]', '["*.mcp.internal"]', '["0.0.0.0"]', '["http://mcp:8765"]'):
        monkeypatch.setenv("MCP_ALLOWED_HOSTS", bad_allowed)
        with pytest.raises(ValidationError):
            LocalMCPSettings.from_environment()
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", '["mcp:8765"]')

    for bad_url in (
        "http://mcp:9999/mcp",
        "http://other-mcp:8765/mcp",
        "https://mcp:8765/mcp",
        "http://mcp:8765/other",
        "http://user:pass@mcp:8765/mcp",
        "http://mcp:8765/mcp?x=1",
    ):
        monkeypatch.setenv("MCP_SERVER_URL", bad_url)
        with pytest.raises(ValidationError):
            InvestigationConnectionSettings.from_environment()
    monkeypatch.setenv("MCP_SERVER_URL", "http://mcp:8765/mcp")

    for bad_db in (
        "postgresql://user:CANARY@other-postgres:5432/db",
        "postgresql://user:CANARY@postgres:5432/db?hostaddr=8.8.8.8",
        "postgresql://user:CANARY@postgres,evil:5432/db",
        "service=CANARY_svc",
    ):
        monkeypatch.setenv("DATABASE_URL", bad_db)
        with pytest.raises(ValidationError) as db_err:
            ExecutionDatabaseSettings.from_environment()
        assert "CANARY" not in json.dumps(safe_validation_errors(db_err.value))


def test_db_connection_helpers_use_private_target_without_forcing_loopback(monkeypatch):
    conninfo = local_execution_conninfo(
        SecretStr(PRIVATE_DB), search_path="app", trusted_hosts=("postgres",),
    )
    parsed = conninfo_to_dict(conninfo)
    assert parsed["host"] == "postgres"
    assert parsed["port"] == "5432"
    assert parsed["options"] == "-c search_path=app"
    assert "hostaddr" not in parsed

    loopback_conninfo = local_execution_conninfo(
        SecretStr("postgresql://checkpoint:local@localhost:55432/checkpoint_probe"),
        trusted_hosts=("postgres",),
    )
    assert conninfo_to_dict(loopback_conninfo)["hostaddr"] == "127.0.0.1"

    connect_calls: list[tuple[str, dict]] = []

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, *_args, **_kwargs):
            return self

    def fake_connect(dsn, **kwargs):
        connect_calls.append((dsn, kwargs))
        return FakeConn()

    monkeypatch.setattr(corpus_database.psycopg, "connect", fake_connect)
    with corpus_connection(SecretStr(PRIVATE_DB), read_only=True, trusted_hosts=("postgres",)):
        pass
    assert len(connect_calls) == 1
    assert connect_calls[0][0] == PRIVATE_DB
    assert "hostaddr" not in connect_calls[0][1]

    connect_calls.clear()
    with corpus_connection(SecretStr("postgresql://checkpoint:local@localhost:55432/checkpoint_probe")):
        pass
    assert connect_calls[0][1]["hostaddr"] == "127.0.0.1"


def test_mcp_app_preserves_auth_and_host_origin_validation(monkeypatch, capsys):
    observation = IntegrationObservation("lab-demo", EventSyncConfig(event_type="customer.created"), (), ())
    scope = IntegrationScope(observation, 42, fixture="events")
    app = observation_app({MCP_TOKEN: scope}, allowed_hosts=("mcp:8765",))

    async def exercise():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mcp:8765") as client:
                headers = {"Accept": "application/json, text/event-stream"}
                init = {
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                }
                assert (await client.post("/mcp", json=init, headers=headers)).status_code == 401
                assert (await client.post(
                    "/mcp", json=init, headers=headers | {"Authorization": "Bearer wrong-token-24-characters"},
                )).status_code == 401
                assert (await client.post(
                    "/mcp", json=init,
                    headers=headers | {"Authorization": f"Bearer {MCP_TOKEN}", "Host": "evil.invalid:8765"},
                )).status_code == 421
                assert (await client.post(
                    "/mcp", json=init,
                    headers=headers | {"Authorization": f"Bearer {MCP_TOKEN}", "Origin": "https://evil.example"},
                )).status_code == 403
                ok = await client.post(
                    "/mcp", json=init,
                    headers=headers | {"Authorization": f"Bearer {MCP_TOKEN}", "Host": "mcp:8765"},
                )
                assert ok.status_code == 200
                assert ok.json()["result"]["serverInfo"]["name"] == "local-lab-observations"

    asyncio.run(exercise())

    monkeypatch.setenv("MCP_LOCAL_TOKEN", MCP_TOKEN)
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "[]")
    assert serve_local_mcp() == 1
    out = capsys.readouterr().out
    assert "mcp_invalid_configuration" in out and MCP_TOKEN not in out

    monkeypatch.setenv("DATABASE_URL", PRIVATE_DB)
    monkeypatch.setenv("APP_OPERATOR_CREDENTIAL", OP_TOKEN)
    monkeypatch.setenv("MCP_SERVER_URL", "http://mcp:8765/mcp")
    monkeypatch.setenv("MCP_SERVICE_CREDENTIAL", MCP_TOKEN)
    monkeypatch.setenv("INVESTIGATION_INTEGRATION_REF", "lab-demo")
    monkeypatch.setenv("CORPUS_SNAPSHOT_ID", SNAPSHOT)
    assert serve_local_api() == 1
    api_out = json.loads(capsys.readouterr().out)
    assert api_out["error"] == "invalid_configuration"
    assert OP_TOKEN not in json.dumps(api_out) and MCP_TOKEN not in json.dumps(api_out)
