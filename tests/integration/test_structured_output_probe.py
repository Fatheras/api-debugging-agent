"""One physical stub HTTP request for valid and invalid structured reports."""
import json

import httpx
import pytest

from api_debugger.cli import main
from api_debugger import live_probe
from probe_support import probe_settings, set_settings_env, stub_model_client

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("case", [
    "valid", "string_count", "wrong_count", "missing", "extra", "empty_summary",
    "malformed", "no_candidates", "function_call", "usage_exceeded",
])
def test_structured_output_single_request(case, monkeypatch, capsys):
    expected_status = "passed" if case == "valid" else "failed"
    # A single request's budget must suffice; do not reserve two turns.
    settings = probe_settings(max_model_turns=1, max_run_tokens=17000)
    set_settings_env(monkeypatch, settings)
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
        report = {"summary": "CANARY_OUTPUT: two records, more pages available",
                  "observed_record_count": 2}
        if case == "string_count":
            report["observed_record_count"] = "2"
        elif case == "wrong_count":
            report["observed_record_count"] = 3
        elif case == "missing":
            del report["observed_record_count"]
        elif case == "extra":
            report["CANARY_EXTRA"] = "CANARY_VALUE"
        elif case == "empty_summary":
            report["summary"] = ""
        parts = [{"text": "CANARY_INVALID_JSON{" if case == "malformed" else json.dumps(report)}]
        if case == "function_call":
            parts = [{"functionCall": {"name": "CANARY_TOOL", "args": {}}}]
        response = {"candidates": [] if case == "no_candidates" else [{"content": {
            "role": "model", "parts": parts}, "finishReason": "STOP"}]}
        if case == "usage_exceeded":
            response["usageMetadata"] = {"promptTokenCount": 16001, "totalTokenCount": 17001}
        return httpx.Response(200, json=response)

    monkeypatch.setattr(live_probe, "model_client", lambda settings: stub_model_client(transport))
    code = main(["preflight", "--component", "worker", "--mode", "live",
                 "--live-probe", "--probe", "structured-output"])
    captured = capsys.readouterr()
    assert captured.err == "" and "CANARY" not in captured.out
    checks = json.loads(captured.out)["checks"]
    live_checks = [check for check in checks if check["check"] == "live_probe"]
    assert len(live_checks) == 1, f"expected one live_probe check, got checks: {[check['check'] for check in checks]}"
    result = live_checks[0]
    assert result["status"] == expected_status
    assert len(outbound) == 1
    if expected_status == "passed":
        assert code == 0 and result["model_requests"] == 1
        assert result["structured_output"] == result["grounding"] == "passed"
    else:
        assert code == 1
        assert result["errors"] == [{"field": "$", "type": "probe_failed"}]
