"""PostgreSQL restart and strict deserialization in two real child processes."""

import asyncio
import base64
import json
from pathlib import Path
import sys

import pytest

from api_debugger.lab.customer_api import CustomerAPI
from probe_support import probe_settings

pytestmark = pytest.mark.integration



@pytest.mark.parametrize("failure_phase", [None, "store", "resume"])
def test_checkpoint_confirmed_stop_restart(checkpoint_database, failure_phase):
    signature = b"\x00\xff\x80restart-signature\x00"
    parts = [
        {"text": "observe the customer page", "thought": True},
        {"functionCall": {"name": "inspect_customer_page", "args": {}, "id": "restart-call-007"},
         "thoughtSignature": base64.b64encode(signature).decode()},
        {"text": "awaiting the diagnostic result"},
    ]
    observation = {"status": "ok", "data": {
        "http_status": 200, "observed_record_count": 2,
        "first_customer_id": "restart-customer-742", "continuation_present": True,
    }, "evidence_refs": ["phase0-first-page"], "truncated": False,
        "next_cursor": None, "warnings": []}
    # Only executable pages enter the API. The expected observation stays here.
    lab = CustomerAPI({
        None: {"customers": [{"id": "restart-customer-742"}, {"id": "customer-2"}], "next_cursor": "page-2"},
        "page-2": {"customers": [{"id": "customer-3"}], "next_cursor": "page-3"},
        "page-3": {"customers": [{"id": "customer-4"}], "next_cursor": None},
    })
    from api_debugger.restart_probe import run_checkpoint_restart
    from api_debugger.probe_diagnostics import CheckpointFailure
    import psycopg

    probe = run_checkpoint_restart(
        probe_settings(max_active_seconds=120), checkpoint_database,
        child_command=[sys.executable, str(Path(__file__).with_name("checkpoint_child.py"))],
        child_extra={"failure_phase": failure_phase, "oracle": {"parts": parts, "tool_response": {
            "name": "inspect_customer_page", "id": "restart-call-007", "response": observation}}},
        lab=lab,
    )
    if failure_phase:
        with pytest.raises(CheckpointFailure) as caught:
            asyncio.run(probe)
        assert caught.value.public() == {
            "process": failure_phase,
            "stage": "first_model_request" if failure_phase == "store" else "second_model_request",
            "code": "provider_http_403",
        }
        assert "CANARY" not in json.dumps(caught.value.public())
        with psycopg.connect(checkpoint_database) as conn:
            outcomes = conn.execute("SELECT outcome FROM app.probe_model_attempts ORDER BY reserved_at").fetchall()
            assert outcomes == ([("failed",)] if failure_phase == "store" else [("succeeded",), ("failed",)])
            assert conn.execute("SELECT used_attempts, used_tool_calls, used_lab_requests FROM app.probe_model_runs").fetchone() == (
                (1, 0, 0) if failure_phase == "store" else (2, 1, 1))
        assert lab.request_targets == ([] if failure_phase == "store" else ["/v1/customers"])
        return
    result = asyncio.run(probe)
    stored, resumed = result["phases"]
    assert stored["budget_snapshot"] == resumed["budget_snapshot"]
    assert stored["interrupted"] and not resumed["interrupted"]
    assert stored["physical_model_requests"] == resumed["physical_model_requests"] == 1
    assert stored["model_requests"] == 1 and resumed["model_requests"] == 2
    assert stored["process_pid"] != resumed["process_pid"]
    assert stored["backend_pid"] != resumed["backend_pid"]
    for phase in (stored, resumed):
        assert phase["history_entries"] == 3
        assert phase["schema"] == "app"
        assert phase["run_id"] == result["run_id"] and phase["thread_id"] == result["thread_id"]
        assert phase["strict_msgpack"] and phase["unregistered_type_blocked"]
    assert result["restart"] == result["grounding"] == result["history_roundtrip"] == "passed"
    assert result["accounting"] == "durable"
    assert (result["model_requests"], result["tool_invocations"], result["lab_requests"]) == (2, 1, 1)
    assert lab.request_targets == ["/v1/customers"]
    with psycopg.connect(checkpoint_database) as conn:
        assert conn.execute("SELECT count(*), count(DISTINCT attempt_id) FROM app.probe_model_attempts WHERE run_id=%s AND outcome='succeeded'", (result["run_id"],)).fetchone() == (2, 2)
    print(json.dumps({key: value for key, value in result.items() if key != "phases"}))
