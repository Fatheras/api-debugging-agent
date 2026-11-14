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
from google.genai import types

from api_debugger.checkpoint_probe import checkpoint_phase
from probe_support import stub_model_client


async def run(payload):
    outbound = []

    def stub(request):
        assert request.method == "POST" and request.url.path.endswith(":generateContent")
        body = json.loads(request.content)
        outbound.append(body)
        assert len(outbound) == 1
        expected = payload["oracle"]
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

    async def send_model(history):
        # Called only by the resumed node; it never opens an MCP connection.
        assert payload["phase"] == "resume"
        client = stub_model_client(stub)
        try:
            response = await client.aio.models.generate_content(
                model="stub-model", contents=history,
                config=types.GenerateContentConfig(
                    max_output_tokens=1000,
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                    automatic_continuation=False,
                    tool_config=types.ToolConfig(function_calling_config=
                        types.FunctionCallingConfig(mode="NONE")),
                ),
            )
            assert "restart-customer-742" in response.candidates[0].content.parts[0].text
        finally:
            await client.aio.aclose()
            client.close()

    result = await checkpoint_phase(
        payload["database_url"], payload["thread_id"], payload["phase"],
        mcp_url=payload["mcp_url"], initial_history=payload.get("initial_history"),
        send_model=send_model,
    )
    result["physical_model_requests"] = len(outbound)
    result["process_pid"] = os.getpid()
    return result


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run(json.load(sys.stdin)))))
