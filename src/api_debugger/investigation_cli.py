"""CLI setup and nonbillable Gemini script for the seeded event investigation."""

import asyncio
from decimal import Decimal
import json

from google.oauth2.credentials import Credentials
import httpx
from pydantic import ValidationError

from api_debugger.config import (
    ExecutionDatabaseSettings, InvestigationConnectionSettings, LiveProbeSettings, safe_validation_errors,
)
from api_debugger.durable_execution import submit_candidate_for_review
from api_debugger.execution_database import ExecutionError, load_runtime_integration
from api_debugger.investigation import MAX_SYMPTOM_CHARS, AgentBackend, investigate, validate_model_backend
from api_debugger.lab.cases import load_saved_integration
from api_debugger.live_probe import model_client

DEMO_SYMPTOM = "Customer updates are missing from the sync. The integration should consume customer.updated."


class DemoTransport:
    """Script only the model decisions, using results from the preceding request."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        contents = body["contents"]
        previous = self.responses(contents)
        clarified = any(part.get("text") == "Clarification: customer.updated"
                        for content in contents[1:] for part in content["parts"])
        if "context" in previous:
            context = previous["context"]
            delivery_ref = next(ref for ref in context["evidence_refs"] if ":delivery:" in ref)
            parts = [
                self.call("inspect_event_delivery", {"delivery_ref": delivery_ref}, "delivery"),
                self.call("search_docs", {
                    "api_version": "v1", "query": "pollEventDeliveries matching events subscription delivery receipt",
                }, "docs"),
            ]
        elif "delivery" in previous and "docs" in previous:
            delivery = previous["delivery"]
            docs = previous["docs"]
            subscription = delivery["data"]["subscription"]["event_type"]
            hit = next(hit for hit in docs["data"]["results"] if hit["api_version"] == "v1"
                       and "matching the subscription" in hit["excerpt"])
            refs = [delivery["evidence_refs"][0], hit["chunk_id"]]
            parts = [self.call("propose_config_patch", {
                "base_config_revision": self.responses(contents[:-2])["context"]["data"]["baseline_revision"],
                "changes": [{"path": "/event_type", "value": "customer.updated"}],
                "explanation": (
                    f"The observed subscription is for {subscription}. The v1 delivery contract "
                    "returns events matching that subscription, which explains the missing customer.updated events."
                ),
                "evidence_refs": refs,
                "expected_effect": "The subscribed customer update is delivered and applied to the imported record.",
            }, "proposal")]
        elif contents[0]["parts"][0]["text"] == DEMO_SYMPTOM or clarified:
            parts = [self.call("get_integration_context", {"integration_ref": "lab-demo"}, "context")]
            parts[0]["thoughtSignature"] = "AP-A"
        elif "clarify" in previous:
            parts = [self.call("finish_investigation", {
                "outcome_proposal": "insufficient_evidence",
                "explanation": "The seeded demo only investigates missing customer updates.",
                "evidence_refs": [],
            }, "finish")]
        else:
            parts = [self.call("ask_user", {
                "question": "Which customer event should this integration consume?",
                "missing_fact": "Intended customer event topic",
                "allowed_choices": ["customer.created", "customer.updated"],
            }, "clarify")]
        return httpx.Response(200, json={"candidates": [{
            "content": {"role": "model", "parts": parts}, "finishReason": "STOP",
        }]})

    @staticmethod
    def call(name: str, args: dict, call_id: str) -> dict:
        return {"functionCall": {"name": name, "id": call_id, "args": args}}

    @staticmethod
    def responses(contents: list[dict]) -> dict:
        return {
            response["id"]: response["response"].get("observation", {})
            for part in contents[-1]["parts"] if (response := part.get("functionResponse"))
        }


def demo_settings(*, max_model_turns: int = 3) -> LiveProbeSettings:
    return LiveProbeSettings(
        agent_model_id="scripted-gemini", agent_model_api_version="v1",
        google_cloud_project="local-demo", google_cloud_location="global",
        langgraph_strict_msgpack="true",
        max_model_turns=max_model_turns, max_tool_calls=3, max_trials=1, max_lab_http_requests=18,
        max_run_tokens=50_000 * max_model_turns, max_model_output_tokens=1_024, max_attempts_per_request=1,
        max_active_seconds=30, max_estimated_run_cost=Decimal("0.50"),
        probe_request_timeout_seconds=5, probe_input_token_allowance=48_000,
        probe_input_usd_per_million=Decimal("1"), probe_output_usd_per_million=Decimal("5"),
        probe_pricing_revision="nonbillable-demo",
    )


def run_investigation_cli(symptom: str, *, demo: bool, save_review: bool = False) -> int:
    if not 0 < len(symptom.strip()) <= MAX_SYMPTOM_CHARS:
        print(json.dumps({"error": "invalid_symptom"}))
        return 1
    exec_settings: ExecutionDatabaseSettings | None = None
    try:
        connection = InvestigationConnectionSettings.from_environment()
        settings = demo_settings() if demo else LiveProbeSettings.from_environment()
        if save_review:
            exec_settings = ExecutionDatabaseSettings.from_environment()
    except ValidationError as error:
        print(json.dumps({"error": "invalid_configuration", "fields": safe_validation_errors(error)}))
        return 1

    agent_backend: AgentBackend = "stub" if demo else "live"
    try:
        validate_model_backend(agent_backend, settings.agent_model_id)
    except ValueError as error:
        print(json.dumps({"error": str(error)}))
        return 1

    loader = (
        (lambda ref, fixture: load_runtime_integration(
            ref, fixture, connection.database_url, trusted_hosts=connection.postgres_trusted_hosts,
        ))
        if connection.database_url is not None else load_saved_integration
    )

    async def run():
        client = (
            model_client(settings, credentials=Credentials(token="nonbillable-local-demo"),
                         transport=httpx.MockTransport(DemoTransport()))
            if demo else model_client(settings)
        )
        try:
            return await investigate(
                symptom, connection, settings, client,
                agent_backend=agent_backend, load_integration=loader,
            )
        finally:
            await client.aio.aclose()
            client.close()

    try:
        report = asyncio.run(run())
    except Exception:
        print(json.dumps({"error": "investigation_failed"}))
        return 1
    if save_review and report.status == "candidate_ready_for_review":
        assert exec_settings is not None
        try:
            submit_candidate_for_review(report, exec_settings)
        except ExecutionError as error:
            print(json.dumps({"error": error.code}))
            return 1
    print(report.model_dump_json(exclude_none=True))
    return int(report.terminal_reason in {"mcp_setup_failed", "scope_mismatch"})
