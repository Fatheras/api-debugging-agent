"""Paired investigation evaluation against the authorized synthetic lab."""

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
from api_debugger.evaluation_suite import (
    EvaluationCase, EvaluationFixture, Split, build_fixture, load_suite,
)
from api_debugger.investigation import (
    FIXED_EVIDENCE_PREFIX, AgentBackend, FixedEvidencePlan, InvestigationReport, investigate, validate_model_backend,
)
from api_debugger.investigation_cli import demo_settings
from api_debugger.lab.cases import EventType, FixtureName, load_saved_integration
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
    intended_event: EventType | None = None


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

    def __init__(self, public: PublicCase, integration_ref: str = INTEGRATION):
        self.public = public
        self.integration_ref = integration_ref

    def decide(self, observations: dict) -> tuple[str, dict]:
        public = self.public
        if public.evidence_plan.observation == "delivery" and public.intended_event is None:
            return "ask_user", {
                "question": "Which customer event must the sync consume: customer.created or customer.updated?",
                "missing_fact": "Intended customer event topic",
                "allowed_choices": ["customer.created", "customer.updated"],
            }
        if public.evidence_plan.allow_followup:
            return self.decide_suite(observations)
        context = observations.get("get_integration_context")
        if context is None:
            return "get_integration_context", {"integration_ref": self.integration_ref}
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

    def decide_suite(self, observations: dict) -> tuple[str, dict]:
        """Use the public intent and observed wire data for the expanded fixture families."""
        public = self.public
        context = observations.get("get_integration_context")
        if not context:
            return "get_integration_context", {"integration_ref": self.integration_ref}
        refs = context["evidence_refs"]
        request_refs = [ref for ref in refs if ":request:" in ref]
        delivery_refs = [ref for ref in refs if ":delivery:" in ref]
        event_case = public.evidence_plan.observation == "delivery"
        if event_case and delivery_refs:
            observation = observations.get("inspect_event_delivery")
            if observation is None:
                return "inspect_event_delivery", {"delivery_ref": delivery_refs[0]}
        elif request_refs:
            observation = observations.get("get_request_details")
            if observation is None:
                return "get_request_details", {"request_ref": request_refs[-1] if event_case else request_refs[0]}
        else:
            return self.finish("No HTTP observations are available for the affected run.", [], supported=False)

        data = observation["data"]
        evidence = observation["evidence_refs"]
        status = data.get("http_status", 200)
        if status in (403, 429, 503):
            return self.finish(f"The observed endpoint {data['route']} returned HTTP {status}.", evidence)
        if event_case:
            if "consumption" not in data:
                return self.finish("The request history does not establish delivery and consumption.", evidence, supported=False)
            topic = data["subscription"]["event_type"]
            if topic == public.intended_event and data["consumption"]["consumed"]:
                return self.finish(f"The recorded {topic} event was delivered and consumed.", evidence)
            path, value, term = "/event_type", public.intended_event, "matching the subscription"
            explanation = f"The saved subscription is for {topic}. It filters out the required {value} events."
        else:
            config = context["data"]["configuration"]["pagination"]
            version = public.api_version
            selector = "data.customers" if version == "v2" else "customers"
            if config["records_path"] != selector:
                path, value, term = "/pagination/records_path", selector, selector
                explanation = f"The saved selector {config['records_path']} does not match the {version} array at {selector}."
            elif not data["continuation_present"]:
                return self.finish("The first response contains customer records and advertises no additional page.", evidence)
            elif config["continuation_token_field"] != "next_cursor":
                path, value, term = "/pagination/continuation_token_field", "next_cursor", "next_cursor"
                explanation = f"The first page advertises next_cursor but the saved field {config['continuation_token_field']} ignores it."
            elif config["cursor_parameter"] != "cursor":
                path, value, term = "/pagination/cursor_parameter", "cursor", "`cursor` query parameter"
                explanation = f"The saved query key {config['cursor_parameter']} differs from the documented cursor parameter."
            elif config["max_requests"] < 3:
                path, value, term = "/pagination/max_requests", 3, "next_cursor"
                explanation = "The first page advertises continuation, but the client has a low request ceiling."
            else:
                path, value, term = None, None, "next_cursor"
                explanation = "The successful customer response and the saved selector and cursor settings match the API contract."

        docs = observations.get("search_docs")
        if docs is None:
            return "search_docs", {
                "api_version": public.api_version, "query": public.evidence_plan.documentation_query,
            }
        chunk = next((hit["chunk_id"] for hit in docs["data"]["results"]
                      if hit["api_version"] == public.api_version and term in hit["excerpt"]), None)
        if chunk is None:
            return self.finish("The retrieved docs did not establish the applicable contract.", evidence, supported=False)
        if path is None:
            return self.finish(explanation, [*evidence, chunk])
        return "propose_config_patch", {
            "base_config_revision": context["data"]["baseline_revision"],
            "changes": [{"path": path, "value": value}], "evidence_refs": [*evidence, chunk],
            "explanation": explanation, "expected_effect": "Restore the requested integration behavior.",
        }

    @staticmethod
    def finish(explanation: str, refs: list[str], *, supported: bool = True) -> tuple[str, dict]:
        return "finish_investigation", {
            "outcome_proposal": "diagnosis" if supported else "insufficient_evidence",
            "explanation": explanation, "evidence_refs": refs,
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


def suite_public(case: EvaluationCase, saved: EvaluationFixture) -> PublicCase:
    fixture, version = saved.fixture, saved.config.pagination.api_version
    queries: dict[FixtureName, str] = {
        "events": "pollEventDeliveries matching events subscription delivery receipt",
        "pagination": "pagination response continuation cursor query parameter",
        "version": f"GET {version} customers list response records array",
    }
    return PublicCase(
        case.symptom, version,
        FixedEvidencePlan(
            observation="delivery" if fixture == "events" else "request",
            documentation_query=queries[fixture], allow_followup=True,
        ),
        case.intended_event,
    )


def grade_suite(case: EvaluationCase, report: InvestigationReport) -> dict:
    expected = case.expected
    passing = next((trial for trial in reversed(report.trials) if trial.outcome == "passed"), None)
    proposal = next((item for item in report.proposals if passing and passing.proposal_ref == item.proposal_ref), None)
    actual_patch = {item.path: item.after for item in proposal.diff} if proposal else {}
    receipt_kinds = {
        kind for receipt in report.evidence_received or () if receipt.first_model_attempt is not None
        for tool, kind in (("get_request_details", "request"), ("inspect_event_delivery", "delivery"),
                           ("search_docs", "document")) if receipt.tool == tool
    }
    return {
        "expected_outcome": expected.outcome,
        "outcome_matches": report.status == expected.outcome,
        "patch_matches": actual_patch == {change.path: change.value for change in expected.patch}
        if expected.patch else not report.proposals and not report.trials
        and all(row.action != "propose_config_patch" for row in report.action_trace),
        "observations_present": set(expected.observed) <= receipt_kinds,
    }


async def run_case(
    case: SmokeCase | EvaluationCase, workflow: Workflow, corpus: CorpusRetriever,
    settings: LiveProbeSettings, *, live: bool, fixture: EvaluationFixture | None = None,
):
    if isinstance(case, EvaluationCase):
        assert fixture is not None
        saved = fixture
        snapshot, setup_requests = await asyncio.to_thread(saved.capture)
        public, name = suite_public(case, saved), case.id
    else:
        saved = load_saved_integration(INTEGRATION, case.fixture)
        snapshot = await asyncio.to_thread(saved.observe)
        setup_requests = len(snapshot.requests)
        public, name = case.public, case.name
    agent_backend: AgentBackend = "live" if live else "stub"
    validate_model_backend(agent_backend, settings.agent_model_id)
    token = uuid4().hex
    scope = IntegrationScope(snapshot, saved.seed, fixture=saved.fixture, saved_override=saved)
    app = observation_app({token: scope}, corpus)
    async with serve_loopback_mcp(app) as url:
        connection = InvestigationConnectionSettings(
            mcp_server_url=url, mcp_service_credential=SecretStr(token),
            investigation_integration_ref=saved.integration_ref, corpus_snapshot_id=corpus.snapshot_id,
            investigation_required_api_version=public.api_version, investigation_expected_event=public.intended_event,
        )
        client = model_client(settings) if live else model_client(
            settings, credentials=Credentials(token="nonbillable-smoke"),
            transport=httpx.MockTransport(SmokeTransport(public, saved.integration_ref)),
        )
        try:
            start = time.monotonic()
            report = await investigate(
                public.symptom, connection, settings, client,
                agent_backend=agent_backend, record_evidence=True,
                fixed_evidence=public.evidence_plan if workflow == "fixed" else None,
                load_integration=lambda _ref, _fixture: saved,
            )
            elapsed = time.monotonic() - start
        finally:
            await client.aio.aclose()
            client.close()
    result = {
        "case": name, "workflow": workflow, "symptom": public.symptom,
        "elapsed_seconds": round(elapsed, 4), "fixture_setup_http_requests": setup_requests,
        "investigation": report.model_dump(mode="json", exclude_none=True),
    }
    if isinstance(case, EvaluationCase):
        return result | {
            "split": case.split, "fixture": case.fixture, "outcome": report.status,
            "outcome_stage": "isolated_trial" if report.status == "candidate_ready_for_review" else "investigation",
            "evidence_refs": [item.evidence_ref for item in report.citations],
            "trial_refs": [trial.trial_ref for trial in report.trials],
            "grade": grade_suite(case, report),
        }
    return result | {"grade": grade(case, report)}


def validate_suite_cli() -> int:
    try:
        summary = load_suite().summary()
    except (OSError, ValueError):
        print(json.dumps({"error": "invalid_evaluation_suite"}))
        return 1
    print(json.dumps({"status": "passed", **summary}, sort_keys=True))
    return 0


def smoke_settings(*, live: bool, suite: bool) -> LiveProbeSettings:
    if live:
        return LiveProbeSettings.from_environment()
    return demo_settings(max_model_turns=8 if suite else 5).model_copy(
        update={"max_tool_calls": 6} if suite else {},
    )


def run_smoke_cli(
    *, live: bool, max_runs: int | None, case_ids: list[str] | None = None, split: Split | None = None,
) -> int:
    suite = None
    selected: tuple[SmokeCase | EvaluationCase, ...] = CASES
    if case_ids is not None or split is not None:
        try:
            suite = load_suite()
            selected = suite.select(ids=case_ids, split=split)
        except (OSError, ValueError):
            print(json.dumps({"error": "invalid_evaluation_selection_or_suite"}))
            return 1
    planned_runs = len(selected) * len(WORKFLOWS)
    if (live and max_runs is None) or (max_runs is not None and max_runs < planned_runs):
        print(json.dumps({"error": "run_cap_required", "planned_runs": planned_runs}))
        return 1
    try:
        corpus_settings = CorpusReadSettings.from_environment()
        settings = smoke_settings(live=live, suite=suite is not None)
    except ValidationError as error:
        print(json.dumps({"error": "invalid_configuration", "fields": safe_validation_errors(error)}))
        return 1
    try:
        validate_model_backend("live" if live else "stub", settings.agent_model_id)
    except ValueError as error:
        print(json.dumps({"error": str(error)}))
        return 1
    limits = LocalAttemptLimits(settings)
    if limits.per_request_tokens > settings.max_run_tokens or limits.per_request_cost > settings.max_estimated_run_cost:
        print(json.dumps({"error": "insufficient_per_run_budget"}))
        return 1

    async def evaluate(corpus: CorpusRetriever):
        return [
            await run_case(
                case, workflow, corpus, settings, live=live,
                fixture=build_fixture(suite.fixtures[case.fixture], INTEGRATION)
                if suite is not None and isinstance(case, EvaluationCase) else None,
            )
            for case in selected for workflow in WORKFLOWS
        ]

    try:
        corpus = CorpusRetriever(corpus_settings)
        runs = asyncio.run(evaluate(corpus))
    except Exception:
        print(json.dumps({"error": "smoke_setup_or_execution_failed"}))
        return 1
    passed = suite is not None or all(passed_gate(result) for result in runs)
    status = "completed" if suite is not None else ("passed" if passed else "failed")
    print(json.dumps({
        "status": status, "mode": "live" if live else "stub",
        "live_agent_behavior": status if live else "not_run",
        **({"suite_version": suite.suite_version} if suite is not None else {}),
        "max_runs": max_runs if max_runs is not None else planned_runs,
        "corpus_snapshot_id": corpus.snapshot_id, "runs": runs,
        "per_run_limits": {
            "model_attempts": settings.max_model_turns, "mcp_attempts": settings.max_tool_calls,
            "lab_http_attempts": settings.max_lab_http_requests, "trials": settings.max_trials,
            "tokens": settings.max_run_tokens, "estimated_cost_usd": str(settings.max_estimated_run_cost),
            "active_seconds": settings.max_active_seconds, "transport_attempts_per_decision": 1,
        },
    }))
    return int(not passed)
