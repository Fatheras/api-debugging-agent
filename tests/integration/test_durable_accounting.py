"""Real PG transactions are committed before any stub Gemini HTTP request."""
import asyncio
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from google.genai import types
import httpx
import psycopg
import pytest

from api_debugger.accounting import PostgresAccounting, BudgetExceeded, DeadlineExceeded, AttemptAlreadyReserved
from api_debugger.live_probe import generate_with_durable_retry
from probe_support import probe_settings, stub_model_client

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("case", ["transient_then_success", "unknown_after_restart"])
def test_durable_model_accounting(checkpoint_database, case):
    run_id, first_id = uuid4(), uuid4()
    store = PostgresAccounting(checkpoint_database, run_id)
    retry = case == "transient_then_success"
    ceilings = probe_settings(max_model_turns=2 if retry else 1,
        max_run_tokens=34000 if retry else 17000,
        max_estimated_run_cost="0.042" if retry else "0.021",
        max_attempts_per_request=2 if retry else 1, max_active_seconds=120)

    async def setup():
        await store.setup()
        await store.create_run(ceilings)
    asyncio.run(setup())
    with psycopg.connect(checkpoint_database) as conn:
        before = conn.execute("SELECT attempt_ceiling, token_ceiling, cost_ceiling, deadline FROM app.probe_model_runs WHERE run_id=%s", (run_id,)).fetchone()
    requests, visible_ids = [], []
    if retry:
        def transport(request):
            requests.append(json.loads(request.content))
            with psycopg.connect(checkpoint_database) as conn:
                attempts = conn.execute("SELECT attempt_id, outcome FROM app.probe_model_attempts WHERE run_id=%s ORDER BY reserved_at", (run_id,)).fetchall()
                counters = conn.execute("SELECT used_attempts, used_tokens, used_cost FROM app.probe_model_runs WHERE run_id=%s", (run_id,)).fetchone()
            # A separate connection sees each new reservation and its counter
            # update together, before the corresponding physical HTTP send.
            assert len(attempts) == len(requests)
            assert attempts[-1][1] == "unknown"
            assert counters == (len(requests), len(requests)*17000, len(requests)*Decimal("0.021"))
            visible_ids.append(attempts[-1][0])
            if len(requests) == 1:
                return httpx.Response(503, json={"error": {"code": 503, "message": "synthetic transient"}})
            assert len(requests) == 2
            return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [{"text": "two synthetic records"}]}}],
                                           "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15}})

        async def exercise():
            client = stub_model_client(transport)
            config = types.GenerateContentConfig(max_output_tokens=1000, automatic_continuation=False,
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True))
            try:
                result = await generate_with_durable_retry(client, ceilings, store,
                    [types.Content(role="user", parts=[types.Part(text="Synthetic pagination observation")])], config,
                    first_attempt_id=first_id)
                assert result.candidates[0].content.parts[0].text == "two synthetic records"
                # Known outcomes never authorize resending the same attempt ID.
                with pytest.raises(AttemptAlreadyReserved):
                    await generate_with_durable_retry(client, ceilings, store, [], config, first_attempt_id=first_id)
                assert len(requests) == 2
                # Independent checks prove that tokens, cost, and the saved
                # deadline can each refuse a send while attempt slots remain.
                for overrides, expected in [
                    ({"max_run_tokens": 16999}, BudgetExceeded),
                    ({"max_estimated_run_cost": "0.0209"}, BudgetExceeded),
                    ({"max_active_seconds": 1}, DeadlineExceeded),
                ]:
                    limited = PostgresAccounting(checkpoint_database, uuid4())
                    await limited.create_run(probe_settings(**overrides))
                    with pytest.raises(expected):
                        await generate_with_durable_retry(client, ceilings, limited, [], config)
                    saved = await limited.get_run()
                    assert saved["used_attempts"] == saved["used_tokens"] == saved["used_cost"] == 0
                assert len(requests) == 2
            finally:
                await client.aio.aclose()
                client.close()
        asyncio.run(exercise())
        assert len(requests) == len(set(visible_ids)) == 2
    else:
        child_path = Path(__file__).with_name("accounting_child.py")
        payload = {"database_url": checkpoint_database, "run_id": str(run_id), "attempt_id": str(first_id)}

        def child(phase):
            result = subprocess.run([sys.executable, str(child_path)], input=json.dumps(payload | {"phase": phase}),
                                    capture_output=True, text=True, timeout=30)
            assert result.returncode == 0, result.stderr
            return json.loads(result.stdout)

        abandoned = child("abandon")  # subprocess.run reaps A before B starts.
        assert abandoned["http_requests"] == 1 and abandoned["reservation_visible"]
        resumed = child("resume")
        assert resumed["pid"] != abandoned["pid"]
        assert resumed["http_requests"] == 0
        assert resumed["refusals"] == ["AttemptAlreadyReserved", "BudgetExceeded"]
    with psycopg.connect(checkpoint_database) as conn:
        after = conn.execute("SELECT attempt_ceiling, token_ceiling, cost_ceiling, deadline FROM app.probe_model_runs WHERE run_id=%s", (run_id,)).fetchone()
        rows = conn.execute("SELECT attempt_id, outcome, reserved_tokens, reserved_cost, usage FROM app.probe_model_attempts WHERE run_id=%s ORDER BY reserved_at", (run_id,)).fetchall()
        totals = conn.execute("SELECT used_attempts, used_tokens, used_cost FROM app.probe_model_runs WHERE run_id=%s", (run_id,)).fetchone()
    assert after == before  # ceilings and deadline were not reset by a fresh process.
    assert totals == (2 if retry else 1, before[1], before[2])
    assert [r[1] for r in rows] == (["failed", "succeeded"] if retry else ["unknown"])
    if retry:
        assert rows[1][4]["total_token_count"] == 15
    else:
        assert rows[0][0] == first_id and rows[0][4] is None
    print(json.dumps({"case": case, "http_requests": 2 if retry else 1,
                      "restart_http_requests": 0, "reservations": len(rows),
                      "committed_before_send": True}))
