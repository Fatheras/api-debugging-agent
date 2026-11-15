"""Fresh processes for an interrupted request with an unknown durable outcome."""
import asyncio
import json
import os
import sys
from uuid import UUID, uuid4

from google.genai import types
import psycopg

from api_debugger.accounting import PostgresAccounting, AttemptAlreadyReserved, BudgetExceeded
from api_debugger.live_probe import generate_with_durable_retry
from probe_support import probe_settings, stub_model_client


async def run(payload):
    store = PostgresAccounting(payload["database_url"], UUID(payload["run_id"]))
    requests = []

    def transport(request):
        requests.append(1)
        # Independent connection sees the committed row/counters before send.
        with psycopg.connect(payload["database_url"]) as conn:
            row = conn.execute("SELECT outcome, reserved_tokens, reserved_cost FROM app.probe_model_attempts WHERE attempt_id=%s",
                               (payload["attempt_id"],)).fetchone()
            assert row is not None and row[0] == "unknown" and row[1] == 17000
            assert conn.execute("SELECT used_attempts FROM app.probe_model_runs WHERE run_id=%s",
                                (payload["run_id"],)).fetchone()[0] == 1
        assert payload["phase"] == "abandon"
        print(json.dumps({"http_requests": len(requests), "reservation_visible": True,
                          "pid": os.getpid()}), flush=True)
        # Simulate the process disappearing after dispatch but before outcome write.
        os._exit(0)

    client = stub_model_client(transport)
    config = types.GenerateContentConfig(
        max_output_tokens=1000, automatic_continuation=False,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True))
    contents = [types.Content(role="user", parts=[types.Part(text="Synthetic pagination observation")])]
    try:
        if payload["phase"] == "abandon":
            await generate_with_durable_retry(client, probe_settings(), store, contents, config,
                                              first_attempt_id=UUID(payload["attempt_id"]))
            raise AssertionError("process should have exited during transport")
        failures = []
        for attempt_id, expected in [(UUID(payload["attempt_id"]), AttemptAlreadyReserved),
                                     (uuid4(), BudgetExceeded)]:
            try:
                await generate_with_durable_retry(client, probe_settings(), store, contents, config,
                                                  first_attempt_id=attempt_id)
            except expected as error:
                failures.append(type(error).__name__)
            else:
                raise AssertionError("request was not refused")
        assert requests == []
        return {"http_requests": 0, "refusals": failures, "pid": os.getpid()}
    finally:
        await client.aio.aclose()
        client.close()


if __name__ == "__main__":
    result = asyncio.run(run(json.load(sys.stdin)))
    if result is not None:
        print(json.dumps(result))
