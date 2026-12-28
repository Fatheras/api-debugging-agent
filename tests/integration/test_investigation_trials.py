"""Proposal validation and independent trials on the existing Phase 1 fixtures."""

import asyncio
import json

import httpx
from google.genai import types
import pytest

from api_debugger.investigation import (
    Counters, DocumentCitation, Evidence, RunContext, build_report, investigation_graph,
)
from api_debugger.investigation_cli import DemoTransport
from api_debugger.investigation_trial import ProposeConfigPatch, prepare_proposal, run_trial
from api_debugger.lab.cases import load_saved_integration
from api_debugger.live_probe import LocalAttemptLimits, pack_content
from api_debugger.schema_bridge import ToolCatalog
from probe_support import probe_settings, stub_model_client

SNAPSHOT = "a" * 64
CHUNK = "b" * 64
EVENT_PATCH = {"path": "/event_type", "value": "customer.updated"}


def patch(revision, changes):
    return {
        "base_config_revision": revision, "changes": changes, "evidence_refs": ["receipt", CHUNK],
        "explanation": "The observed behavior differs from the contract.",
        "expected_effect": "The expected records or event will be imported.",
    }


@pytest.mark.integration
@pytest.mark.parametrize("fixture,change,expected_baseline,expected_candidate,expected_http", [
    ("pagination", {"path": "/pagination/continuation_token_field", "value": "next_cursor"}, 2, 5, 6),
    ("version", {"path": "/pagination/records_path", "value": "data.customers"}, 0, 5, 6),
    ("events", EVENT_PATCH, 6, 5, 18),
])
def test_exact_candidate_for_each_family(fixture, change, expected_baseline, expected_candidate, expected_http):
    saved = load_saved_integration("lab-demo", fixture)
    intent = "customer.updated" if fixture == "events" else None
    version = saved.config.pagination.api_version
    proposal, candidate = prepare_proposal(
        ProposeConfigPatch.model_validate(patch(saved.revision, [change])), saved, run_ref="run-test",
        snapshot_id=SNAPSHOT, required_version=version, intended_event=intent,
    )
    limits = LocalAttemptLimits(probe_settings(max_lab_http_requests=expected_http))
    limits.reserve_trial()
    result = run_trial(proposal, candidate, saved, intent, version, limits, None)
    assert result.outcome == "passed"
    assert result.http_attempts == limits.lab_requests == expected_http
    assert result.baseline.customer_count == expected_baseline
    assert result.baseline.passed is False
    assert result.candidate.customer_count == expected_candidate and result.candidate.passed
    assert result.candidate.response_shape and result.candidate.record_values and result.candidate.unique
    assert result.healthy_regression.passed and result.healthy_regression.customer_count == 2
    assert result.reproduced and result.repeat_baseline == result.baseline
    assert result.candidate_fingerprint == proposal.candidate_fingerprint
    assert proposal.diff[0].path == change["path"] and proposal.diff[0].after == change["value"]
    assert saved.revision == load_saved_integration("lab-demo", fixture).revision
    assert saved.config.pagination.api_version == candidate.pagination.api_version == version


async def run_graph(saved, patch_arguments, settings, transcript, *, intent="customer.updated", doc_snapshot=SNAPSHOT,
                    required_version="v1"):
    context = RunContext(
        integration_ref=saved.integration_ref, corpus_snapshot_id=SNAPSHOT, model_id="stub-model",
        fixture=saved.fixture, baseline_revision=saved.revision,
        required_api_version=required_version, expected_event=intent,
    )
    state = {
        "user_goal": "Customer updates are missing", "context": context,
        "provider_history": [pack_content(types.Content(role="user", parts=[types.Part(text="Updates are missing")]))],
        "evidence": {
            "receipt": Evidence(evidence_ref="receipt", observed_via="inspect_event_delivery"),
            CHUNK: Evidence(evidence_ref=CHUNK, observed_via="search_docs", document=DocumentCitation(
                chunk_id=CHUNK, snapshot_id=doc_snapshot, api_version=required_version,
                source_path="events", source_revision="v1", section_anchor="#events",
            )),
        },
        "accepted_action": None, "previous_actions": {}, "counters": Counters(),
        "terminal_reason": None, "action_trace": [],
    }

    def transport(request):
        transcript.append(json.loads(request.content))
        call = DemoTransport.call("propose_config_patch", patch_arguments[len(transcript) - 1], "candidate")
        return httpx.Response(200, json={"candidates": [{
            "content": {"role": "model", "parts": [call]}, "finishReason": "STOP",
        }]})

    class UnexpectedSession:
        async def call_tool(self, name, arguments=None, **kwargs):
            pytest.fail(f"Unexpected MCP call_tool: {name}")

        async def list_tools(self, *args, **kwargs):
            pytest.fail("Unexpected MCP list_tools")

    client = stub_model_client(transport)
    try:
        graph = investigation_graph(
            UnexpectedSession(), ToolCatalog({}, (), "unused"), client, settings, LocalAttemptLimits(settings), context,
            "local-test-credential-token", saved,
        )
        return build_report(await graph.ainvoke(state))
    finally:
        await client.aio.aclose()
        client.close()


@pytest.mark.offline
@pytest.mark.parametrize("case,code", [
    ("fabricated", "UNOBSERVED_EVIDENCE"),
    ("stale", "STALE_BASELINE"),
    ("snapshot", "PATCH_REQUIRES_SCOPED_EVIDENCE"),
    ("duplicate", "DUPLICATE_PATCH_PATH"),
    ("unsupported", "INVALID_PATCH"),
    ("invalid", "INVALID_PATCH"),
    ("missing_intent", "MISSING_EVENT_INTENT"),
    ("conflicting_intent", "EVENT_INTENT_MISMATCH"),
    ("required_version", "REQUIRED_VERSION_MISMATCH"),
])
def test_invalid_proposal_refused_before_trial(monkeypatch, case, code):
    saved = load_saved_integration("lab-demo", "events")
    arguments = patch(saved.revision, [EVENT_PATCH])
    intent = "customer.updated"
    doc_snapshot = SNAPSHOT
    version = "v1"
    if case == "fabricated":
        arguments["evidence_refs"] = ["unknown", CHUNK]
    elif case == "stale":
        arguments["base_config_revision"] = "0" * 64
    elif case == "snapshot":
        doc_snapshot = "c" * 64
    elif case == "duplicate":
        arguments["changes"] = [EVENT_PATCH, EVENT_PATCH]
    elif case == "unsupported":
        arguments["changes"] = [{"path": "/pagination/api_version", "value": "v2"}]
    elif case == "invalid":
        arguments["changes"] = [{"path": "/pagination/max_requests", "value": True}]
    elif case == "missing_intent":
        intent = None
    elif case == "conflicting_intent":
        intent = "customer.created"
    elif case == "required_version":
        version = "v2"

    def unexpected_trial(*args):
        pytest.fail("Rejected proposal reached the lab")

    monkeypatch.setattr("api_debugger.investigation.run_trial", unexpected_trial)
    report = asyncio.run(run_graph(
        saved, [arguments], probe_settings(max_model_turns=1), [],
        intent=intent, doc_snapshot=doc_snapshot, required_version=version,
    ))
    assert report.action_trace[-1].outcome == code
    assert report.counters.trial_attempts == report.counters.trial_http_attempts == 0
    assert report.trials == report.proposals == []
    if case == "missing_intent":
        assert report.status == "clarification_required"
        assert report.clarification.missing_fact == "Intended customer event topic"


@pytest.mark.integration
@pytest.mark.parametrize("max_trials", [1, 2])
def test_failed_trial_feedback_and_retry_budget(max_trials):
    saved = load_saved_integration("lab-demo", "events")
    first = patch(saved.revision, [EVENT_PATCH, {"path": "/pagination/max_requests", "value": 1}])
    second = patch(saved.revision, [EVENT_PATCH])
    transcript = []
    report = asyncio.run(run_graph(saved, [first, second], probe_settings(
        max_model_turns=2, max_trials=max_trials, max_lab_http_requests=19,
    ), transcript))
    assert report.trials[0].outcome == "failed" and report.trials[0].http_attempts == 6
    assert not report.trials[0].candidate.complete
    assert len(transcript) == 2
    function_response = transcript[1]["contents"][-1]["parts"][0]["functionResponse"]
    assert function_response["id"] == "candidate"
    assert function_response["response"]["trial"]["candidate"]["complete"] is False
    assert report.counters.trial_attempts == max_trials
    if max_trials == 1:
        assert report.terminal_reason == "budget_exhausted"
        assert len(report.trials) == 1 and report.counters.trial_http_attempts == 6
    else:
        assert report.status == "candidate_ready_for_review"
        assert report.trials[1].baseline_reused
        assert report.trials[1].http_attempts == 13
        assert report.counters.trial_http_attempts == 19


@pytest.mark.integration
def test_lab_budget_stops_during_first_trial():
    saved = load_saved_integration("lab-demo", "events")
    report = asyncio.run(run_graph(saved, [patch(saved.revision, [EVENT_PATCH])], probe_settings(
        max_model_turns=1, max_lab_http_requests=1,
    ), []))
    assert report.terminal_reason == "budget_exhausted"
    assert report.counters.trial_attempts == 1
    assert report.counters.trial_http_attempts == report.trials[0].http_attempts == 1
    assert report.trials[0].candidate is None
