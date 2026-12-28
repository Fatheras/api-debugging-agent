"""Offline regression checks for probe settings-to-environment serialization."""

from decimal import Decimal
import os

import pytest

from api_debugger.config import LiveProbeSettings
from probe_support import probe_settings, set_settings_env

pytestmark = pytest.mark.offline


@pytest.mark.parametrize("case", ["empty_defaults", "nonempty_sequences"])
def test_set_settings_env_round_trips_live_probe_settings(case, monkeypatch):
    monkeypatch.setenv("postgres_trusted_hosts", "()")
    monkeypatch.setenv("MCP_TRUSTED_URLS", "invalid-inherited-url")
    monkeypatch.setenv("embedding_model_path", "/nonexistent/inherited-model")
    monkeypatch.setenv("agent_model_id", "inherited-model")

    overrides = (
        {}
        if case == "empty_defaults"
        else {
            "postgres_trusted_hosts": ("postgres", "127.0.0.1"),
            "mcp_trusted_urls": ("http://mcp:8765/mcp",),
            "max_model_turns": 3,
            "max_active_seconds": 45.5,
            "max_estimated_run_cost": Decimal("1.25"),
            "probe_input_usd_per_million": Decimal("0.75"),
            "probe_output_usd_per_million": Decimal("3.75"),
            "probe_pricing_revision": "synthetic-v2",
        }
    )
    settings = probe_settings(**overrides)
    set_settings_env(monkeypatch, settings)

    assert "embedding_model_path" not in os.environ
    assert "EMBEDDING_MODEL_PATH" not in os.environ
    assert "postgres_trusted_hosts" not in os.environ
    assert "agent_model_id" not in os.environ
    assert os.environ["POSTGRES_TRUSTED_HOSTS"] == (
        "[]" if case == "empty_defaults" else '["postgres", "127.0.0.1"]'
    )
    assert os.environ["MCP_TRUSTED_URLS"] == (
        "[]" if case == "empty_defaults" else '["http://mcp:8765/mcp"]'
    )

    loaded = LiveProbeSettings.from_environment()
    assert loaded == settings
