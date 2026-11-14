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
