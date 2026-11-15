"""Fresh-interpreter driver for the local checkpoint integration test."""

import asyncio
import base64
import json
import os
import sys

# This assertion runs before importing any project or LangGraph module.
assert os.environ.get("LANGGRAPH_STRICT_MSGPACK") == "true"
assert not any(name.startswith("langgraph") for name in sys.modules)

import httpx

from api_debugger.restart_probe import restart_child
from api_debugger.probe_diagnostics import CheckpointFailure
from probe_support import stub_model_client


async def run(payload):
    outbound = []
    budgets = []

    def stub(request):
        assert request.method == "POST" and request.url.path.endswith(":generateContent")
        if payload.get("failure_phase") == payload["phase"]:
            return httpx.Response(403, json={"error": {
                "code": 403, "message": "CANARY_PRIVATE_PROVIDER_BODY", "status": "PERMISSION_DENIED"}})
        body = json.loads(request.content)
        outbound.append(body)
        assert len(outbound) == 1
        expected = payload["oracle"]
        import psycopg
        with psycopg.connect(payload["database_url"]) as conn:
            total = conn.execute("SELECT used_attempts, attempt_ceiling, transport_attempt_ceiling FROM app.probe_model_runs WHERE run_id=%s", (payload["run_id"],)).fetchone()
            assert total == (1 if payload["phase"] == "store" else 2, 2, 1)
            saved = conn.execute("SELECT attempt_ceiling, token_ceiling, cost_ceiling, deadline FROM app.probe_model_runs WHERE run_id=%s", (payload["run_id"],)).fetchone()
            budgets.append([saved[0], saved[1], str(saved[2]), saved[3].isoformat()])
        if payload["phase"] == "store":
            assert body["toolConfig"]["functionCallingConfig"]["mode"] == "ANY"
            assert body["tools"][0]["functionDeclarations"][0]["name"] == "inspect_customer_page"
            return httpx.Response(200, json={"candidates": [{"content": {
                "role": "model", "parts": expected["parts"]}, "finishReason": "STOP"}]})
        model = body["contents"][1]
        actual_parts = model["parts"]
        assert model["role"] == "model"
        assert [set(part) for part in actual_parts] == [
            {"text", "thought"}, {"functionCall", "thoughtSignature"}, {"text"}
        ]
        assert actual_parts[0] == expected["parts"][0]
        assert actual_parts[2] == expected["parts"][2]
        assert actual_parts[1]["functionCall"] == expected["parts"][1]["functionCall"]
        assert base64.urlsafe_b64decode(actual_parts[1]["thoughtSignature"]) == base64.b64decode(
            expected["parts"][1]["thoughtSignature"])
        response = body["contents"][2]["parts"][0]["functionResponse"]
        assert response == expected["tool_response"]
        assert body["toolConfig"]["functionCallingConfig"]["mode"] == "NONE"
        return httpx.Response(200, json={"candidates": [{"content": {
            "role": "model", "parts": [{"text": "Observed " + response["response"]["data"]["first_customer_id"]}]
        }, "finishReason": "STOP"}]})

    result = await restart_child(payload, client_factory=lambda settings: stub_model_client(stub))
    result["budget_snapshot"] = budgets[0]
    result["physical_model_requests"] = len(outbound)
    result["process_pid"] = os.getpid()
    return result


if __name__ == "__main__":
    try:
        result = asyncio.run(run(json.load(sys.stdin)))
    except CheckpointFailure as error:
        print(json.dumps({"failure": error.public()}))
        sys.exit(1)
    print(json.dumps(result))
