"""Paired Phase 4 smoke evaluation against the authorized synthetic lab."""

import asyncio
from dataclasses import dataclass
import json
import re
import time
from typing import Literal
from uuid import uuid4

from google.oauth2.credentials import Credentials
import httpx
from pydantic import SecretStr, ValidationError

from api_debugger.config import (
    CorpusReadSettings, InvestigationConnectionSettings, LiveProbeSettings, safe_validation_errors,
)
from api_debugger.corpus_retrieval import CorpusRetriever
from api_debugger.investigation import (
    FIXED_EVIDENCE_PREFIX, FixedEvidencePlan, InvestigationReport, investigate,
)
from api_debugger.investigation_cli import demo_settings
from api_debugger.lab.cases import FixtureName, load_saved_integration
from api_debugger.live_probe import LocalAttemptLimits, model_client
from api_debugger.mcp_server import IntegrationScope, observation_app
from api_debugger.mcp_transport import serve_loopback_mcp

Workflow = Literal["adaptive", "fixed"]
WORKFLOWS: tuple[Workflow, ...] = ("adaptive", "fixed")
INTEGRATION = "lab-demo"


@dataclass(frozen=True)
class PublicCase:
    symptom: str
    api_version: Literal["v1", "v2"]
    evidence_plan: FixedEvidencePlan


@dataclass(frozen=True)
class SmokeCase:
    name: str
    fixture: FixtureName
    public: PublicCase


CASES = (
    SmokeCase("version_mismatch", "version", PublicCase(
        "The customer import is empty. The integration must keep using API v2.",
        "v2", FixedEvidencePlan(observation="request", documentation_query="GET v2 customers list response records array"),
    )),
    SmokeCase("competing_explanations", "pagination", PublicCase(
        "Only the first batch of customers was imported. Find out whether the response or pagination is at fault.",
        "v1", FixedEvidencePlan(observation="request", documentation_query="pagination response continuation cursor query parameter"),
    )),
    SmokeCase("ambiguous_event_intent", "events", PublicCase(
        "The customer sync is receiving the wrong kind of event. Which configuration should change?",
        "v1", FixedEvidencePlan(observation="delivery", documentation_query="customer event subscription topic create update event_type"),
    )),
)
PLANNED_RUNS = len(CASES) * len(WORKFLOWS)


def wire_observations(contents: list[dict]) -> dict:
    """Read actual SDK request contents for either evidence collection strategy."""
    observations = {}
    for content in contents:
        for part in content["parts"]:
            message = part.get("text", "")
            if content["role"] == "user" and message.startswith(FIXED_EVIDENCE_PREFIX):
                observations.update(json.loads(message.removeprefix(FIXED_EVIDENCE_PREFIX)))
            response = part.get("functionResponse")
            if response and response["response"]["status"] == "passed":
                observation = response["response"].get("observation")
                if observation is not None:
                    observations[response["name"]] = observation
    return observations


class SmokeTransport:
    """Nonbillable transport with no access to the grader or candidate verifier."""

    def __init__(self, public: PublicCase):
        self.public = public

    def decide(self, observations: dict) -> tuple[str, dict]:
        public = self.public
        if public.evidence_plan.observation == "delivery":
            return "ask_user", {
                "question": "Which customer event must the sync consume: customer.created or customer.updated?",
                "missing_fact": "Intended customer event topic",
                "allowed_choices": ["customer.created", "customer.updated"],
            }
        context = observations.get("get_integration_context")
        if context is None:
            return "get_integration_context", {"integration_ref": INTEGRATION}
        request = observations.get("get_request_details")
        if request is None:
            return "get_request_details", {
                "request_ref": next(ref for ref in context["evidence_refs"] if ":request:" in ref),
            }

        request_data = request["data"]
        request_refs = request["evidence_refs"]
        if public.api_version == "v1" and not request_data["continuation_present"]:
            return "finish_investigation", {
                "outcome_proposal": "insufficient_evidence", "evidence_refs": request_refs,
                "explanation": "The first response did not advertise another page.",
            }
        docs = observations.get("search_docs")
        if docs is None:
            return "search_docs", {
                "api_version": public.api_version, "query": public.evidence_plan.documentation_query,
            }

        pagination = context["data"]["configuration"]["pagination"]
        if public.api_version == "v2":
            field = "records_path"
            pattern = r"records\s+are at `([a-z_]+\.[a-z_]+)`"
            explanation = "The saved selector {before} does not match {after}, where v2 places customer records."
            effect = "Import all customer records through the required v2 route."
        else:
            field = "continuation_token_field"
            pattern = r"response's `([a-z_]+)`"
            explanation = "The first page advertises continuation, but the saved field {before} ignores {after}."
            effect = "Follow the continuation and import the remaining customers exactly once."

        for hit in docs["data"]["results"]:
            match = re.search(pattern, hit["excerpt"])
            if match and hit["api_version"] == public.api_version:
                value = match[1]
                return "propose_config_patch", {
                    "base_config_revision": context["data"]["baseline_revision"],
                    "changes": [{"path": f"/pagination/{field}", "value": value}],
                    "evidence_refs": [*request_refs, hit["chunk_id"]],
                    "explanation": explanation.format(before=pagination[field], after=value),
                    "expected_effect": effect,
                }
        return "finish_investigation", {
            "outcome_proposal": "insufficient_evidence", "evidence_refs": request_refs,
            "explanation": "The retrieved documents did not establish the relevant configuration field.",
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        contents = json.loads(request.content)["contents"]
        name, args = self.decide(wire_observations(contents))
        return httpx.Response(200, json={"candidates": [{
            "content": {"role": "model", "parts": [{"functionCall": {
                "name": name, "args": args, "id": f"smoke-{len(contents)}",
            }}]}, "finishReason": "STOP",
        }]})


def grade(case: SmokeCase, report: InvestigationReport) -> dict:
    receipts = [item for item in report.evidence_received or () if item.first_model_attempt is not None]
    if case.name == "ambiguous_event_intent":
        clarification = report.clarification
        correct = (
            report.status == "clarification_required" and clarification is not None
            and bool(re.search(r"event (type|topic)|subscription topic", clarification.missing_fact, re.IGNORECASE))
            and bool(re.search(r"which|what", clarification.question, re.IGNORECASE))
            and bool(re.search(r"\b(event|topic)\b", clarification.question, re.IGNORECASE))
            and not any(row.action == "propose_config_patch" for row in report.action_trace)
            and report.counters.trial_attempts == 0
        )
        return {"clarification_correct": correct}

    proposal = report.proposals[-1] if report.proposals else None
    explanation = (proposal.explanation if proposal else report.summary).lower()
    refs = set(proposal.evidence_refs if proposal else (item.evidence_ref for item in report.citations))
    decision = None
    if case.name == "version_mismatch":
        version, anchor = "v2", "#list-customers"
        concepts = ("v2", "data.customers")
        cause = r"(selector|path|top.level).*?(does not match|expects|wrong|instead|mismatch|still)"
        doc_fact = "data.customers"
    else:
        version, anchor = "v1", "#pagination"
        concepts = ("continuation_token", "next_cursor", "first page")
        cause = r"ignores|does not read|wrong|expects|instead|mismatch"
        doc_fact = "next_cursor"
        for receipt in receipts:
            if receipt.tool == "get_request_details":
                later = report.action_trace[receipt.trace_index + 1:]
                if later:
                    next_action = later[0]
                    decision = {
                        "observation": receipt.observation["data"],
                        "evidence_refs": receipt.observation["evidence_refs"],
                        "next_action": next_action.action,
                        "observation_model_attempt": receipt.first_model_attempt,
                        "decision_model_attempt": next_action.selected_by_model_attempt,
                    }
                break
    diagnosis_correct = all(concept in explanation for concept in concepts) and bool(re.search(cause, explanation))
    request_support = any(
        item.tool == "get_request_details" and refs.intersection(item.observation["evidence_refs"])
        and item.observation["data"]["route"] == f"/{version}/customers"
        and item.observation["data"]["http_status"] == 200
        and item.observation["data"]["continuation_present"] is True
        for item in receipts
    )
    doc_support = any(
        hit["chunk_id"] in refs and hit["snapshot_id"] == report.context.corpus_snapshot_id
        and hit["api_version"] == version and hit["section_anchor"] == anchor
        and hit["source_path"] == f"corpus/customers-{version}.md" and doc_fact in hit["excerpt"]
        for item in receipts if item.tool == "search_docs" for hit in item.observation["data"]["results"]
    )
    trial_passed = report.status == "candidate_ready_for_review" and any(t.outcome == "passed" for t in report.trials)
    return {
        "diagnosis_correct": diagnosis_correct, "citations_supported": request_support and doc_support,
        "isolated_trial_passed": trial_passed,
        "joint_repair_quality": diagnosis_correct and request_support and doc_support and trial_passed,
        **({"decision": decision} if decision else {}),
    }


def passed_gate(result: dict) -> bool:
    scores = result["grade"]
    if "clarification_correct" in scores:
        return scores["clarification_correct"]
    if not scores["joint_repair_quality"]:
        return False
    if result["case"] == "competing_explanations" and result["workflow"] == "adaptive":
        decision = scores.get("decision", {})
        attempt = decision.get("decision_model_attempt")
        return attempt is not None and attempt >= decision["observation_model_attempt"]
    return True


async def run_case(case: SmokeCase, workflow: Workflow, corpus: CorpusRetriever, settings: LiveProbeSettings, *, live: bool):
    saved = load_saved_integration(INTEGRATION, case.fixture)
    snapshot = await asyncio.to_thread(saved.observe)
    token = uuid4().hex
    scope = IntegrationScope(snapshot, saved.seed, fixture=saved.fixture)
    app = observation_app({token: scope}, corpus)
    async with serve_loopback_mcp(app) as url:
        connection = InvestigationConnectionSettings(
            mcp_server_url=url, mcp_service_credential=SecretStr(token),
            investigation_integration_ref=INTEGRATION, corpus_snapshot_id=corpus.snapshot_id,
            investigation_required_api_version=case.public.api_version, investigation_expected_event=None,
        )
        client = model_client(settings) if live else model_client(
            settings, credentials=Credentials(token="nonbillable-smoke"),
            transport=httpx.MockTransport(SmokeTransport(case.public)),
        )
        try:
            start = time.monotonic()
            report = await investigate(
                case.public.symptom, connection, settings, client, record_evidence=True,
                fixed_evidence=case.public.evidence_plan if workflow == "fixed" else None,
            )
            elapsed = time.monotonic() - start
        finally:
            await client.aio.aclose()
            client.close()
    return {
        "case": case.name, "workflow": workflow, "symptom": case.public.symptom,
        "elapsed_seconds": round(elapsed, 4), "fixture_setup_http_requests": len(snapshot.requests),
        "investigation": report.model_dump(mode="json", exclude_none=True), "grade": grade(case, report),
    }


def run_smoke_cli(*, live: bool, max_runs: int | None) -> int:
    if (live and max_runs is None) or (max_runs is not None and max_runs < PLANNED_RUNS):
        print(json.dumps({"error": "run_cap_required", "planned_runs": PLANNED_RUNS}))
        return 1
    try:
        corpus_settings = CorpusReadSettings.from_environment()
        settings = LiveProbeSettings.from_environment() if live else demo_settings().model_copy(update={
            "max_model_turns": 5, "max_run_tokens": 250_000,
        })
    except ValidationError as error:
        print(json.dumps({"error": "invalid_configuration", "fields": safe_validation_errors(error)}))
        return 1
    limits = LocalAttemptLimits(settings)
    if limits.per_request_tokens > settings.max_run_tokens or limits.per_request_cost > settings.max_estimated_run_cost:
        print(json.dumps({"error": "insufficient_per_run_budget"}))
        return 1

    async def evaluate(corpus: CorpusRetriever):
        return [
            await run_case(case, workflow, corpus, settings, live=live)
            for case in CASES for workflow in WORKFLOWS
        ]

    try:
        corpus = CorpusRetriever(corpus_settings)
        runs = asyncio.run(evaluate(corpus))
    except Exception:
        print(json.dumps({"error": "smoke_setup_or_execution_failed"}))
        return 1
    passed = all(passed_gate(result) for result in runs)
    print(json.dumps({
        "status": "passed" if passed else "failed", "mode": "live" if live else "stub",
        "live_agent_behavior": ("passed" if passed else "failed") if live else "not_run",
        "max_runs": max_runs if max_runs is not None else PLANNED_RUNS,
        "corpus_snapshot_id": corpus.snapshot_id, "runs": runs,
        "per_run_limits": {
            "model_attempts": settings.max_model_turns, "mcp_attempts": settings.max_tool_calls,
            "lab_http_attempts": settings.max_lab_http_requests, "trials": settings.max_trials,
            "tokens": settings.max_run_tokens, "estimated_cost_usd": str(settings.max_estimated_run_cost),
            "active_seconds": settings.max_active_seconds, "transport_attempts_per_decision": 1,
        },
    }))
    return int(not passed)
