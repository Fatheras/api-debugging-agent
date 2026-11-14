"""Real MCP Streamable HTTP, real lab HTTP, official Gemini SDK stub transport."""

import asyncio
import base64
import json

import httpx
import pytest

from api_debugger.lab.customer_api import CustomerAPI
from api_debugger.live_probe import run_probe
from probe_support import probe_settings, stub_model_client

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("case", ["success", "transient", "bad_name", "bad_arguments", "ungrounded"])
def test_two_turn_probe_with_real_mcp(case):
    signature = b"\x00\xff\x80opaque-signature\x00"
    encoded_signature = base64.b64encode(signature).decode()
    original_parts = [
        {"text": "inspect the first page", "thought": True},
        {"functionCall": {"name": "inspect_customer_page", "args": {}, "id": "call-007"},
         "thoughtSignature": encoded_signature},
        {"text": "waiting for observation"},
    ]
    lab = CustomerAPI({
        None: {"customers": [{"id": "observed-only-742"}, {"id": "customer-2"}],
               "next_cursor": "next-page"},
        "next-page": {"customers": [{"id": "customer-3"}], "next_cursor": "last-page"},
        "last-page": {"customers": [{"id": "customer-4"}], "next_cursor": None},
    })
    outbound = []

    def transport(request):
        assert request.method == "POST"
        assert request.url.path.endswith(":generateContent")
        body = json.loads(request.content)
        outbound.append(body)
        assert body["generationConfig"]["maxOutputTokens"] == 1000
        if len(outbound) == 1:
            assert lab.request_targets == []
            assert body["toolConfig"]["functionCallingConfig"]["mode"] == "ANY"
            assert body["tools"][0]["functionDeclarations"][0]["name"] == "inspect_customer_page"
            if case == "transient":
                return httpx.Response(503, json={"error": {"code": 503, "message": "stub transient"}})
            parts = original_parts
            if case in ("bad_name", "bad_arguments"):
                call = {"name": "inspect_customer_page", "args": {}, "id": "call-007"}
                call.update({"name": "unknown_tool"} if case == "bad_name"
                            else {"args": {"url": "http://untrusted.invalid"}})
                parts = [{"functionCall": call}]
            return httpx.Response(200, json={"candidates": [{"content": {
                "role": "model", "parts": parts}, "finishReason": "STOP"}]})
        assert len(outbound) == 2
        assert lab.request_targets == ["/v1/customers"]
        assert body["toolConfig"]["functionCallingConfig"]["mode"] == "NONE"
        wire_parts = [*original_parts]
        wire_parts[1] = original_parts[1] | {
            "thoughtSignature": base64.urlsafe_b64encode(signature).decode()
        }
        assert body["contents"][1] == {"role": "model", "parts": wire_parts}
        assert base64.urlsafe_b64decode(body["contents"][1]["parts"][1]["thoughtSignature"]) == signature
        actual = body["contents"][2]["parts"][0]["functionResponse"]
        assert actual["name"] == "inspect_customer_page"
        assert actual["id"] == "call-007"
        assert actual["response"] == {
            "status": "ok", "data": {"http_status": 200, "observed_record_count": 2,
                "first_customer_id": "observed-only-742", "continuation_present": True},
            "evidence_refs": ["phase0-first-page"], "truncated": False,
            "next_cursor": None, "warnings": [],
        }
        return httpx.Response(200, json={"candidates": [{"content": {
            "role": "model", "parts": [{"text": "No observation" if case == "ungrounded" else "Observed customer: observed-only-742"}]},
            "finishReason": "STOP"}]})

    async def exercise(lab_url):
        client = stub_model_client(transport)
        try:
            if case != "success":
                with pytest.raises(Exception):
                    await run_probe(probe_settings(), lab_url, client)
                expected = 2 if case == "ungrounded" else 1
                assert len(outbound) == expected
                assert lab.request_targets == (["/v1/customers"] if case == "ungrounded" else [])
                return
            result = await run_probe(probe_settings(), lab_url, client)
            assert result["model_requests"] == 2
            assert result["tool_invocations"] == 1
            assert result["lab_requests"] == 1
            assert result["history_roundtrip"] == result["grounding"] == "passed"
            assert len(outbound) == 2
        finally:
            await client.aio.aclose()
            client.close()

    with lab.serve() as lab_url:
        asyncio.run(exercise(lab_url))
