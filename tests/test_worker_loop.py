"""Offline unit checks for the continuous local worker loop."""

import json
import threading

import pytest
from pydantic import SecretStr

from api_debugger.cli import main
from api_debugger.config import OperatorAuthSettings
from api_debugger.durable_execution import OperatorPrincipal
from api_debugger.execution_database import ExecutionError
from api_debugger.investigation_worker import run_worker_loop

pytestmark = pytest.mark.offline

TOKEN = "primary-operator-token-24chars"


def _settings() -> OperatorAuthSettings:
    return OperatorAuthSettings(
        database_url=SecretStr("postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe"),
        app_operator_credential=SecretStr(TOKEN),
        app_operator_id="worker-unit",
    )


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
        "api_debugger.investigation_worker.authenticate_operator",
        lambda *_args, **_kwargs: OperatorPrincipal(operator_id="worker-unit", allowed_scopes=("primary",)),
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
    monkeypatch.setenv("DATABASE_URL", "postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe")
    monkeypatch.setenv("APP_OPERATOR_CREDENTIAL", TOKEN)
    monkeypatch.setattr(
        "api_debugger.investigation_worker.authenticate_operator",
        lambda *_args, **_kwargs: OperatorPrincipal(operator_id="worker-unit", allowed_scopes=("primary",)),
    )

    def busy(_settings, _credential):
        raise ExecutionError("WORKER_BUSY")

    monkeypatch.setattr("api_debugger.investigation_worker.run_one_job", busy)
    assert main(["worker", "--poll-interval", "0.1"]) == 1
    output = capsys.readouterr().out
    assert TOKEN not in output
    lines = [json.loads(line) for line in output.strip().splitlines()]
    assert lines == [{"poll_interval": 0.1, "status": "ready"}, {"error": "WORKER_BUSY", "status": "failed"}]


@pytest.mark.parametrize("bad_interval", ["0", "-1", "61", "nan", "inf"])
def test_worker_cli_rejects_invalid_poll_interval(bad_interval):
    with pytest.raises(SystemExit) as exc:
        main(["worker", "--poll-interval", bad_interval])
    assert exc.value.code == 2
