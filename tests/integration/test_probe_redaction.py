"""Canaries at the existing CLI, stderr and stdlib logging sinks."""
import json
import logging

import httpx
import pytest

from api_debugger import live_probe
from api_debugger.cli import main
from probe_support import probe_settings, set_settings_env, stub_model_client

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("source", ["provider", "transport", "tool"])
def test_probe_failure_sinks(source, monkeypatch, capsys, caplog):
    caplog.set_level(logging.INFO)
    settings = probe_settings()
    set_settings_env(monkeypatch, settings)
    sends = []

    def transport(request):
        sends.append(request)
        assert len(sends) == 1
        if source == "provider":
            return httpx.Response(403, headers={"x-private": "CANARY_HEADER"}, json={
                "error": {"code": 403, "message": "CANARY_BODY"}})
        if source == "transport":
            private = httpx.Request("POST", "https://user:CANARY_PASSWORD@example.invalid/?token=CANARY_QUERY",
                                    headers={"authorization": "Bearer CANARY_TOKEN"})
            raise httpx.ConnectError("CANARY_TRANSPORT " + str(private.url), request=private)
        return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [
            {"functionCall": {"name": "inspect_customer_page", "args": {}}}]} }]})

    if source == "tool":
        async def fail_get(self, url, **kwargs):
            request = httpx.Request("GET", "http://127.0.0.1/?token=CANARY_TOOL_QUERY",
                                    headers={"authorization": "CANARY_TOOL_HEADER"})
            response = httpx.Response(500, request=request, text="CANARY_TOOL_BODY")
            raise httpx.HTTPStatusError("CANARY_TOOL_ERROR", request=request, response=response)
        monkeypatch.setattr(httpx.AsyncClient, "get", fail_get)
    monkeypatch.setattr(live_probe, "model_client", lambda settings: stub_model_client(transport))
    code = main(["preflight", "--component", "worker", "--mode", "live", "--live-probe"])
    captured = capsys.readouterr()
    assert code == 1
    assert len(sends) == 1
    checks = json.loads(captured.out)["checks"]
    live_checks = [check for check in checks if check["check"] == "live_probe"]
    assert len(live_checks) == 1, f"expected one live_probe check, got checks: {[check['check'] for check in checks]}"
    assert live_checks[0]["status"] == "failed"
    assert live_checks[0]["errors"] == [{"field": "$", "type": "probe_failed"}]
    assert "CANARY" not in captured.out + captured.err + caplog.text
