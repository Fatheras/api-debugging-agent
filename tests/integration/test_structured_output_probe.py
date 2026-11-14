"""One physical stub HTTP request for valid and invalid structured reports."""
import json

import httpx
import pytest

from api_debugger.cli import main
from api_debugger import live_probe
from probe_support import probe_settings, stub_model_client

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("count,expected_status", [(2, "passed"), ("2", "failed")])
def test_structured_output_single_request(count, expected_status, monkeypatch, capsys):
    # A single request's budget must suffice; do not reserve two turns.
    settings = probe_settings(max_model_turns=1, max_run_tokens=17000)
    for key, value in settings.model_dump().items():
        if value is not None:
            monkeypatch.setenv(key.upper(), str(value))
    outbound = []

    def transport(request):
        outbound.append(json.loads(request.content))
        assert len(outbound) == 1
        assert request.method == "POST" and request.url.path.endswith(":generateContent")
        config = outbound[0]["generationConfig"]
        assert config["responseMimeType"] == "application/json"
        schema = config["responseJsonSchema"]
        assert schema["properties"]["summary"]["type"] == "string"
        assert schema["properties"]["observed_record_count"]["type"] == "integer"
        assert set(schema["required"]) == {"summary", "observed_record_count"}
        assert schema["additionalProperties"] is False
        assert "tools" not in outbound[0]
        assert '"observed_record_count": 2' in outbound[0]["contents"][0]["parts"][0]["text"]
        return httpx.Response(200, json={"candidates": [{"content": {
            "role": "model", "parts": [{"text": json.dumps({
                "summary": "CANARY_OUTPUT: two records, more pages available",
                "observed_record_count": count,
            })}]}, "finishReason": "STOP"}]})

    monkeypatch.setattr(live_probe, "model_client", lambda settings: stub_model_client(transport))
    code = main(["preflight", "--component", "worker", "--mode", "live",
                 "--live-probe", "--probe", "structured-output"])
    captured = capsys.readouterr()
    assert captured.err == "" and "CANARY_OUTPUT" not in captured.out
    result = json.loads(captured.out)["checks"][-1]
    assert result["status"] == expected_status
    assert len(outbound) == 1
    if expected_status == "passed":
        assert code == 0 and result["model_requests"] == 1
        assert result["structured_output"] == result["grounding"] == "passed"
    else:
        assert code == 1
        assert result["errors"] == [{"field": "$", "type": "probe_failed"}]
