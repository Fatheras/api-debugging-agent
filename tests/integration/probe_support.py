"""Shared nonbillable Gemini HTTP-transport setup for integration probes."""

import httpx
from google.oauth2.credentials import Credentials

from api_debugger.config import LiveProbeSettings
from api_debugger.live_probe import model_client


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
    return LiveProbeSettings(**(values | overrides))


def stub_model_client(handler):
    return model_client(
        probe_settings(), credentials=Credentials(token="nonbillable-test-token"),
        transport=httpx.MockTransport(handler),
    )
