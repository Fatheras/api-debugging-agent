"""Shared nonbillable Gemini HTTP-transport setup for integration probes."""

from collections.abc import Sequence
import json
import os

import httpx
from google.oauth2.credentials import Credentials
from pydantic import SecretStr
from pydantic_settings import BaseSettings

from api_debugger.config import LiveProbeSettings
from api_debugger.live_probe import model_client


def _encode_env_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return json.dumps(list(value))
    return str(value)


def set_settings_env(monkeypatch, settings: BaseSettings) -> None:
    """Populate environment variables using supported settings encodings."""
    field_names = {name.upper() for name in type(settings).model_fields}
    for key in list(os.environ):
        if key.upper() in field_names:
            monkeypatch.delenv(key, raising=False)
    for key, value in settings.model_dump().items():
        if value is not None:
            monkeypatch.setenv(key.upper(), _encode_env_value(value))


def probe_settings(**overrides):
    values = dict(
        agent_model_id="stub-model", agent_model_api_version="v1",
        google_cloud_project="stub-project", google_cloud_location="us-central1",
        langgraph_strict_msgpack="true", max_model_turns=2, max_tool_calls=1,
        max_trials=1, max_lab_http_requests=1, max_run_tokens=40000,
        max_model_output_tokens=1000, max_attempts_per_request=1,
        max_active_seconds=30, max_estimated_run_cost="0.50",
        probe_request_timeout_seconds=5, probe_input_token_allowance=16000,
        probe_input_usd_per_million="1", probe_output_usd_per_million="5",
        probe_pricing_revision="stub-pricing-v1",
    )
    defaults = {
        name: field.get_default(call_default_factory=True)
        for name, field in LiveProbeSettings.model_fields.items()
        if not field.is_required()
    }
    return LiveProbeSettings(**(defaults | values | overrides))


def stub_model_client(handler):
    return model_client(
        probe_settings(), credentials=Credentials(token="nonbillable-test-token"),
        transport=httpx.MockTransport(handler),
    )
