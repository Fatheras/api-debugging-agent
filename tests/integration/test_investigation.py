"""Verify the CLI's Gemini history, authenticated tools, and corpus citations."""

import asyncio
import base64
import json
from pathlib import Path

import httpx
from google.genai import types
from mcp.types import CallToolResult, Tool
import psycopg
from pydantic import SecretStr
import pytest

from api_debugger.cli import main
from api_debugger.config import CorpusIndexSettings
from api_debugger.corpus_index import index_corpus
from api_debugger.investigation import Counters, InvestigationState, RunContext, build_report, investigation_graph
from api_debugger.investigation_cli import DEMO_SYMPTOM, DemoTransport
from api_debugger.live_probe import LocalAttemptLimits, pack_content
from api_debugger.schema_bridge import ToolCatalog, function_declaration
from probe_support import probe_settings, stub_model_client
from test_observation_mcp import PRIMARY, SECONDARY, observation_server


@pytest.mark.integration
def test_seeded_cli_investigation(checkpoint_database, monkeypatch, capsys):
    writer = CorpusIndexSettings(corpus_database_url=SecretStr(checkpoint_database))
    with psycopg.connect(checkpoint_database, autocommit=True) as db:
        db.execute("CREATE EXTENSION vector WITH SCHEMA app")
        db.execute(Path("deploy/postgres/002-corpus.sql").read_text())
    snapshot = index_corpus(Path("knowledge/manifest.yaml"), writer)["snapshot_id"]

    outbound = []
    scripted_call = DemoTransport.__call__

    def capture(self, request):
        outbound.append(json.loads(request.content))
        return scripted_call(self, request)

    monkeypatch.setattr(DemoTransport, "__call__", capture)
    with observation_server(settings={"CORPUS_READ_DATABASE_URL": checkpoint_database,
                                      "CORPUS_SNAPSHOT_ID": snapshot}) as url:
        monkeypatch.setenv("MCP_SERVER_URL", url)
        monkeypatch.setenv("MCP_SERVICE_CREDENTIAL", PRIMARY)
        monkeypatch.setenv("INVESTIGATION_INTEGRATION_REF", "lab-demo")
        monkeypatch.setenv("INVESTIGATION_EXPECTED_EVENT", "customer.updated")
        monkeypatch.setenv("CORPUS_SNAPSHOT_ID", snapshot)
        assert main(["investigate", "--demo", DEMO_SYMPTOM]) == 0
        output = capsys.readouterr().out
        report = json.loads(output)
        assert report["status"] == "candidate_ready_for_review"
        assert report["terminal_reason"] == "candidate_ready"
        assert report["counters"]["model_attempts"] == 3
        assert report["counters"]["mcp_attempts"] == 3
        assert report["counters"]["trial_attempts"] == 1
        assert report["counters"]["trial_http_attempts"] == 18
        assert [item["action"] for item in report["action_trace"]] == [
            "get_integration_context", "inspect_event_delivery", "search_docs", "propose_config_patch", "verify_candidate",
        ]
        proposal, = report["proposals"]
        trial, = report["trials"]
        assert proposal["diff"] == [{"path": "/event_type", "before": "customer.created", "after": "customer.updated"}]
        assert proposal["candidate_fingerprint"] == trial["candidate_fingerprint"]
        assert trial["baseline"]["received_topics"] == ["customer.created"]
        assert trial["baseline"]["event_delivered"] is False and trial["baseline"]["event_consumed"] is False
        assert trial["candidate"]["received_topics"] == ["customer.updated"]
        assert trial["candidate"]["event_delivered"] is True and trial["candidate"]["event_consumed"] is True
        assert trial["candidate"]["record_values"] is True and trial["healthy_regression"]["record_values"] is True
        assert trial["reproduced"] is True and trial["baseline"] == trial["repeat_baseline"]
        assert len(outbound) == 3
        declared = {tool["name"] for tool in outbound[0]["tools"][0]["functionDeclarations"]}
        assert {"ask_user", "finish_investigation", "get_integration_context", "search_docs", "propose_config_patch"} <= declared
        assert "run_client_trial" not in declared

        previous = outbound[1]["contents"]
        signature = previous[1]["parts"][0]["thoughtSignature"]
        assert base64.urlsafe_b64decode(signature) == b"\x00\xff\x80"
        context = previous[-1]["parts"][0]["functionResponse"]
        assert context["id"] == "context"
        assert context["response"]["observation"]["data"]["integration_ref"] == "lab-demo"
        responses = [part["functionResponse"] for part in outbound[2]["contents"][-1]["parts"]]
        assert [part["id"] for part in responses] == ["delivery", "docs"]
        docs = responses[1]["response"]["observation"]
        assert docs["data"]["snapshot_id"] == snapshot
        assert {hit["api_version"] for hit in docs["data"]["results"]} == {"v1"}
        observed = {hit["chunk_id"]: hit for hit in docs["data"]["results"]}
        citation = report["citations"][1]["document"]
        assert citation["chunk_id"] in observed
        for field, value in citation.items():
            assert observed[citation["chunk_id"]][field] == value
        assert citation["section_anchor"] == "#/paths/~1v1~1event-deliveries/post"
        assert "functionResponse" not in output and signature not in output and PRIMARY not in output

        for field, wrong_value in [
            ("MCP_SERVICE_CREDENTIAL", SECONDARY), ("CORPUS_SNAPSHOT_ID", "0" * 64),
        ]:
            with monkeypatch.context() as context:
                context.setenv(field, wrong_value)
                assert main(["investigate", "--demo", DEMO_SYMPTOM]) == 1
                report = json.loads(capsys.readouterr().out)
                assert report["terminal_reason"] == "scope_mismatch"
                assert report["counters"]["model_attempts"] == 0
        assert len(outbound) == 3


def evidence_call():
    return DemoTransport.call("read_evidence", {"evidence_ref": "receipt"}, "read")


@pytest.mark.offline
@pytest.mark.parametrize(
    "case,calls,reason,expected_model,expected_mcp",
    [
        ("clarify", [DemoTransport.call("ask_user", {
            "question": "Which event should be consumed?", "missing_fact": "Intended event type",
        }, "clarify")], "clarification_requested", 1, 0),
        ("input_ceiling", [], "budget_exhausted", 0, 0),
        ("model_ceiling", [evidence_call()], "budget_exhausted", 1, 1),
        ("mcp_ceiling", [evidence_call(), DemoTransport.call(
            "read_evidence", {"evidence_ref": "another-receipt"}, "second",
        )], "budget_exhausted", 1, 1),
        ("unsupported", [evidence_call(), DemoTransport.call("finish_investigation", {
            "outcome_proposal": "diagnosis", "explanation": "A claim without evidence.",
            "evidence_refs": ["invented-citation"],
        }, "finish")], "unsupported_claim", 1, 1),
        ("repeat", [evidence_call()], "repeated_action", 2, 2),
        ("model_deadline", [evidence_call()], "deadline_exhausted", 1, 0),
        ("mcp_deadline", [evidence_call()], "deadline_exhausted", 1, 1),
    ],
)
def test_control_actions_and_pre_dispatch_limits(case, calls, reason, expected_model, expected_mcp):
    requests = []
    mcp_attempts = []
    cancelled = []
    tool = Tool(name="read_evidence", inputSchema={
        "type": "object", "properties": {"evidence_ref": {"type": "string"}},
        "required": ["evidence_ref"], "additionalProperties": False,
    })
    catalog = ToolCatalog({tool.name: tool}, (function_declaration(tool),), "stub")
    settings = probe_settings(
        max_model_turns=1 if case == "model_ceiling" else 3, max_tool_calls=2 if case == "repeat" else 1,
        max_active_seconds=0.5 if case.endswith("_deadline") else 30,
    )

    if case == "input_ceiling":
        settings = settings.model_copy(update={"probe_input_token_allowance": 1})

    async def wait_for_deadline():
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.append(case)
            raise

    class Session:
        async def call_tool(self, name, arguments):
            mcp_attempts.append((name, arguments))
            if case == "mcp_deadline":
                await wait_for_deadline()
            return CallToolResult(content=[], structuredContent={
                "status": "ok", "data": {"excerpt": "Observed receipt"}, "evidence_refs": ["receipt"],
            })

    async def transport(request):
        requests.append(request)
        if case == "model_deadline":
            await wait_for_deadline()
        return httpx.Response(200, json={"candidates": [{
            "content": {"role": "model", "parts": calls}, "finishReason": "STOP",
        }]})

    async def run():
        client = stub_model_client(transport)
        try:
            context = RunContext(integration_ref="lab-demo", corpus_snapshot_id="a" * 64, model_id="stub-model")
            state: InvestigationState = {
                "user_goal": "Events are missing",
                "context": context,
                "provider_history": [pack_content(types.Content(
                    role="user", parts=[types.Part(text="Events are missing")],
                ))],
                "accepted_action": None, "previous_actions": {}, "evidence": {}, "counters": Counters(),
                "terminal_reason": None, "action_trace": [],
            }
            graph = investigation_graph(
                Session(), catalog, client, settings, LocalAttemptLimits(settings), context, PRIMARY,
            )
            return build_report(await graph.ainvoke(state))
        finally:
            await client.aio.aclose()
            client.close()

    report = asyncio.run(run())
    assert report.terminal_reason == reason
    assert len(requests) == report.counters.model_attempts == expected_model
    assert len(mcp_attempts) == report.counters.mcp_attempts == expected_mcp
    if case == "clarify":
        assert report.status == "clarification_required"
        assert report.clarification.missing_fact == "Intended event type"
    elif case == "input_ceiling":
        assert report.model_error == "input_allowance_exceeded"
        assert report.model_input_diagnostic is not None
        diagnostic = report.model_input_diagnostic
        assert diagnostic.estimate > diagnostic.limit == 1
        assert diagnostic.unit == "serialized_utf8_bytes"
        assert diagnostic.remaining_tokens == settings.max_run_tokens
        assert "Events are missing" not in diagnostic.model_dump_json()
        assert report.counters.tokens_reserved == report.counters.tokens_charged == 0
    elif case.endswith("_deadline"):
        assert report.status == "partial"
        assert cancelled == [case]
        assert report.citations == []
    else:
        assert report.status == "partial"
        assert report.clarification is None
        assert report.citations[0].evidence_ref == "receipt"
        assert report.summary != "A claim without evidence."
    if case == "mcp_ceiling":
        assert report.counters.logical_tool_invocations == 2
        assert report.action_trace[-1].outcome == "TOOL_DISPATCH_REFUSED"
