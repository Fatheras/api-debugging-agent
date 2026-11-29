"""Budget refusal happens before constructing a model client or sending HTTP."""

import pytest

from api_debugger.config import LiveProbeSettings
from api_debugger.live_probe import ProbeFailure, ProbeLimits

pytestmark = pytest.mark.offline


@pytest.fixture
def settings():
    return LiveProbeSettings(
        _env_file=".env.example",
        max_model_turns=2, max_attempts_per_request=1, max_run_tokens=40000, max_model_output_tokens=1000,
        max_active_seconds=30, max_estimated_run_cost="0.5",
        probe_request_timeout_seconds=5, probe_input_token_allowance=16000,
        probe_input_usd_per_million="1", probe_output_usd_per_million="5",
        probe_pricing_revision="stub-v1",
    )


@pytest.mark.parametrize("update", [
    {"max_model_turns": 1}, {"max_run_tokens": 1000},
    {"max_estimated_run_cost": "0.0001"}, {"max_active_seconds": 1},
])
def test_insufficient_limits_refused(settings, update):
    # Revalidate the settings too; the model-turn ceiling requires attempts=1.
    data = settings.model_dump() | {"max_attempts_per_request": 1} | update
    with pytest.raises(ProbeFailure):
        ProbeLimits(LiveProbeSettings(**data))


def test_reservations_are_bounded_and_not_refunded(settings):
    limits = ProbeLimits(settings)
    limits.reserve_model([])
    limits.reserve_model([])
    assert limits.model_requests == 2
    with pytest.raises(ProbeFailure):
        limits.reserve_model([])
    limits.reserve_tool()
    with pytest.raises(ProbeFailure):
        limits.reserve_tool()
    limits.reserve_lab()
    with pytest.raises(ProbeFailure):
        limits.reserve_lab()
    assert limits.tokens == 34000
    assert str(limits.cost) == "0.042"


@pytest.mark.parametrize("fifth_usage", [None, {"prompt_token_count": 5000}])
def test_known_usage_admits_fifth_call_and_incomplete_usage_keeps_full_charge(settings, fifth_usage):
    import asyncio
    from decimal import Decimal
    from types import SimpleNamespace

    from google.genai import types

    from api_debugger.live_probe import LocalAttemptLimits, generate_once

    budget = settings.model_copy(update={
        "max_model_turns": 6, "probe_input_token_allowance": 32000, "max_model_output_tokens": 4096,
        "max_run_tokens": 150000, "max_estimated_run_cost": Decimal("0.30"),
        "probe_input_usd_per_million": Decimal("0.75"), "probe_output_usd_per_million": Decimal("3.75"),
    })
    limits = LocalAttemptLimits(budget)
    sends = []
    known = {"prompt_token_count": 5000, "total_token_count": 6000, "thoughts_token_count": 1000}

    async def reply(**kwargs):
        sends.append(limits.tokens_charged)
        usage = known if len(sends) <= 4 else fifth_usage
        return types.GenerateContentResponse(usage_metadata=usage)

    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=reply)))

    async def run():
        for _ in range(4):
            await generate_once(client, budget, limits, [], types.GenerateContentConfig())
        assert limits.tokens == 144384 and limits.tokens + limits.per_request_tokens > budget.max_run_tokens
        assert limits.tokens_charged == 24000
        assert limits.cost_charged == Decimal("0.030")
        limits.settle_model(4, known)
        assert (limits.tokens_charged, limits.cost_charged) == (24000, Decimal("0.030"))

        await generate_once(client, budget, limits, [], types.GenerateContentConfig())
        assert len(sends) == limits.model_requests == 5
        assert sends[-1] == 60096
        assert limits.tokens_charged == 60096
        assert limits.cost_charged == Decimal("0.06936")

    asyncio.run(run())


def test_input_refusal_has_only_sanitized_estimate_and_admission_balances(settings):
    import json
    from decimal import Decimal

    from google.genai import types

    from api_debugger.live_probe import InputAllowanceExceeded, LocalAttemptLimits

    limits = LocalAttemptLimits(settings)
    attempt = limits.reserve_model([])
    limits.settle_model(attempt, {"prompt_token_count": 10, "total_token_count": 15})
    contents = [types.Content(role="user", parts=[types.Part(text="private-input" * 2000)])]
    expected = len(json.dumps([item.model_dump(mode="json") for item in contents]).encode())
    with pytest.raises(InputAllowanceExceeded, match="^input_allowance_exceeded$") as refused:
        limits.reserve_model(contents)
    diagnostic = refused.value.diagnostic
    assert diagnostic.estimate == expected
    assert diagnostic.unit == "serialized_utf8_bytes"
    assert diagnostic.limit == 16000
    assert diagnostic.remaining_model_attempts == 1
    assert diagnostic.remaining_tokens == 39985
    assert diagnostic.remaining_cost_usd == Decimal("0.499965")
    assert 0 < diagnostic.remaining_active_seconds <= settings.max_active_seconds
    assert "private-input" not in diagnostic.model_dump_json()
    assert limits.model_requests == 1
