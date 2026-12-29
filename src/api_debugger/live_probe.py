"""Bounded manual Phase 0 probe. No durable accounting or restart guarantee."""

import asyncio
from collections.abc import Callable, Mapping, Sequence
import base64
import json
import time
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Literal

import httpx
from google import genai
from google.genai import types
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from mcp.server.fastmcp.tools import Tool
from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from api_debugger.accounting import estimated_token_cost, reported_usage_charge
from api_debugger.config import LiveProbeSettings
from api_debugger.lab.customer_api import CustomerAPI
from api_debugger.mcp_transport import serve_loopback_mcp
from api_debugger.observation_payload import envelope


class ProbeFailure(Exception):
    """No raw provider, tool, credential or transport error may reach the CLI."""


class ModelInputDiagnostic(BaseModel):
    estimate: int
    unit: Literal["serialized_utf8_bytes"] = "serialized_utf8_bytes"
    limit: int
    remaining_model_attempts: int
    remaining_tokens: int
    remaining_cost_usd: Decimal
    remaining_active_seconds: float
    model_attempt: int | None = None
    reserved: bool | None = None
    dispatched: bool | None = None
    response_received: bool | None = None
    refusal_code: str | None = None
    evidence_categories: dict[str, int] | None = None
    evidence_ref_count: int | None = None
    message_count: int | None = None


class InputAllowanceExceeded(ProbeFailure):
    def __init__(self, diagnostic: ModelInputDiagnostic):
        super().__init__("input_allowance_exceeded")
        self.diagnostic = diagnostic


class ModelBudgetRefused(ProbeFailure):
    """Raised when attempt, token, or cost limits block a model dispatch before send."""

    def __init__(self, code: str, diagnostic: ModelInputDiagnostic):
        super().__init__(code)
        self.diagnostic = diagnostic


def model_input_material(
    contents: Sequence[types.Content],
    config: types.GenerateContentConfig,
) -> list[types.Content]:
    """Build the exact content list measured against the input byte allowance."""
    return [*contents, types.Content(parts=[types.Part(text=config.model_dump_json())])]


def serialized_model_input_bytes(contents: Sequence[types.Content]) -> int:
    """Exact UTF-8 serialized byte estimate used for input-allowance enforcement."""
    return len(json.dumps([c.model_dump(mode="json") for c in contents]).encode("utf-8"))


def pack_content(content: types.Content) -> str:
    def pack(value):
        if isinstance(value, bytes):
            return {"$bytes": base64.b64encode(value).decode("ascii")}
        if isinstance(value, dict):
            return {key: pack(item) for key, item in value.items()}
        if isinstance(value, list):
            return [pack(item) for item in value]
        return value

    return json.dumps({"version": 1, "content": pack(content.model_dump(mode="python"))})


def unpack_content(envelope: str) -> types.Content:
    def unpack(value):
        if isinstance(value, dict):
            if set(value) == {"$bytes"}:
                return base64.b64decode(value["$bytes"], validate=True)
            return {key: unpack(item) for key, item in value.items()}
        if isinstance(value, list):
            return [unpack(item) for item in value]
        return value

    data = json.loads(envelope)
    if data["version"] != 1:
        raise ProbeFailure("unsupported_history_version")
    return types.Content.model_validate(unpack(data["content"]))


class LocalAttemptLimits:
    """Conservative local reservations: unknown outcomes never refund allowance."""

    def __init__(self, settings: LiveProbeSettings, *, persist: Callable[["LocalAttemptLimits"], None] | None = None):
        self.persist = persist
        self.settings = settings
        self.model_request_limit = settings.max_model_turns
        self.tool_call_limit = settings.max_tool_calls
        self.lab_request_limit = settings.max_lab_http_requests
        self.deadline = time.monotonic() + settings.max_active_seconds
        self.model_requests = self.tool_calls = self.lab_requests = 0
        self.trials = self.trial_http_attempts = 0
        self.server_invocations = 0
        self.tokens = 0
        self.cost = Decimal(0)
        self.tokens_charged = 0
        self.cost_charged = Decimal(0)
        self._unsettled_model_attempts: set[int] = set()
        self.per_request_tokens = (
            settings.probe_input_token_allowance + settings.max_model_output_tokens
        )
        self.per_request_cost = estimated_token_cost(
            settings.probe_input_token_allowance, settings.max_model_output_tokens,
            settings.probe_input_usd_per_million, settings.probe_output_usd_per_million,
        )

    def remaining_timeout(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ProbeFailure("deadline_exhausted")
        return min(remaining, self.settings.probe_request_timeout_seconds)

    def build_input_diagnostic(
        self,
        size: int,
        *,
        model_attempt: int | None = None,
        reserved: bool | None = None,
        dispatched: bool | None = None,
        response_received: bool | None = None,
        refusal_code: str | None = None,
    ) -> ModelInputDiagnostic:
        return ModelInputDiagnostic(
            estimate=size,
            limit=self.settings.probe_input_token_allowance,
            remaining_model_attempts=self.model_request_limit - self.model_requests,
            remaining_tokens=self.settings.max_run_tokens - self.tokens_charged,
            remaining_cost_usd=self.settings.max_estimated_run_cost - self.cost_charged,
            remaining_active_seconds=max(0.0, self.deadline - time.monotonic()),
            model_attempt=self.model_requests + 1 if model_attempt is None else model_attempt,
            reserved=reserved,
            dispatched=dispatched,
            response_received=response_received,
            refusal_code=refusal_code,
        )

    def reserve_model(self, contents, *, input_bytes: int | None = None) -> int:
        self.remaining_timeout()
        # UTF-8 serialized bytes conservatively bound text/signature input tokens.
        size = serialized_model_input_bytes(contents) if input_bytes is None else input_bytes
        if size > self.settings.probe_input_token_allowance:
            raise InputAllowanceExceeded(self.build_input_diagnostic(
                size, reserved=False, dispatched=False, response_received=False,
                refusal_code="input_allowance_exceeded",
            ))
        if (self.model_requests >= self.model_request_limit
                or self.tokens_charged + self.per_request_tokens > self.settings.max_run_tokens
                or self.cost_charged + self.per_request_cost > self.settings.max_estimated_run_cost):
            raise ModelBudgetRefused("probe_budget_exhausted", self.build_input_diagnostic(
                size, reserved=False, dispatched=False, response_received=False,
                refusal_code="probe_budget_exhausted",
            ))
        self.model_requests += 1
        self.tokens += self.per_request_tokens
        self.cost += self.per_request_cost
        self.tokens_charged += self.per_request_tokens
        self.cost_charged += self.per_request_cost
        self._unsettled_model_attempts.add(self.model_requests)
        if self.persist is not None:
            self.persist(self)
        return self.model_requests

    def settle_model(self, attempt: int, usage: Mapping[str, object] | None) -> None:
        if attempt not in self._unsettled_model_attempts:
            return
        charge = reported_usage_charge(
            usage, input_allowance=self.settings.probe_input_token_allowance,
            reserved_tokens=self.per_request_tokens, reserved_cost=self.per_request_cost,
            input_rate=self.settings.probe_input_usd_per_million, output_rate=self.settings.probe_output_usd_per_million,
        )
        if charge is None:
            return
        self._unsettled_model_attempts.remove(attempt)
        self.tokens_charged -= self.per_request_tokens - charge.tokens
        self.cost_charged -= self.per_request_cost - charge.cost
        if self.persist is not None:
            self.persist(self)

    def reserve_tool(self, *, includes_lab_request: bool = False):
        self.remaining_timeout()
        if self.tool_calls >= self.tool_call_limit:
            raise ProbeFailure("tool_budget_exhausted")
        if includes_lab_request:
            self.reserve_lab()
        self.tool_calls += 1
        if self.persist is not None:
            self.persist(self)

    def reserve_lab(self, *, trial: bool = False):
        self.remaining_timeout()
        if self.lab_requests >= self.lab_request_limit:
            raise ProbeFailure("lab_budget_exhausted")
        self.lab_requests += 1
        self.trial_http_attempts += int(trial)
        if self.persist is not None:
            self.persist(self)

    def reserve_trial(self) -> None:
        self.remaining_timeout()
        if self.trials >= self.settings.max_trials or self.lab_requests >= self.lab_request_limit:
            raise ProbeFailure("trial_budget_exhausted")
        self.trials += 1
        if self.persist is not None:
            self.persist(self)

    def before_trial_request(self, timeout: float) -> float:
        bounded_timeout = min(timeout, self.remaining_timeout())
        self.reserve_lab(trial=True)
        return bounded_timeout


class ProbeLimits(LocalAttemptLimits):
    """Phase 0 probes require enough allowance for the entire experiment."""

    def __init__(self, settings: LiveProbeSettings, *, model_request_limit: int = 2):
        if model_request_limit not in (1, 2):
            raise ValueError("unsupported model request limit")
        super().__init__(settings)
        self.model_request_limit = model_request_limit
        self.tool_call_limit = self.lab_request_limit = 1
        if (settings.max_model_turns < model_request_limit
                or model_request_limit * self.per_request_tokens > settings.max_run_tokens
                or model_request_limit * self.per_request_cost > settings.max_estimated_run_cost):
            raise ProbeFailure("insufficient_probe_budget")
        self.check_time()

    def check_time(self):
        if self.deadline - time.monotonic() < self.settings.probe_request_timeout_seconds:
            raise ProbeFailure("insufficient_probe_time")

    def remaining_timeout(self) -> float:
        self.check_time()
        return self.settings.probe_request_timeout_seconds


def model_client(settings: LiveProbeSettings, *, credentials=None, transport=None):
    """Production uses ADC. Injection is for nonbillable HTTP-transport tests."""
    return genai.Client(
        vertexai=True,
        project=settings.google_cloud_project,
        location=settings.google_cloud_location,
        credentials=credentials,
        http_options=types.HttpOptions(
            api_version=settings.agent_model_api_version,
            timeout=int(settings.probe_request_timeout_seconds * 1000),
            retry_options=types.HttpRetryOptions(attempts=1),
            async_client_args={"transport": transport} if transport else {},
        ),
    )


@asynccontextmanager
async def diagnostic_server(lab_url: str, limits: ProbeLimits, *, schema_probe: bool = False, accounting=None):
    async def observe_page(include_continuation=True, page="first") -> dict[str, object]:
        if accounting is not None:
            await accounting.reserve_action("tool")
        limits.server_invocations += 1
        if limits.server_invocations > 1:
            raise ProbeFailure("tool_budget_exhausted")
        if accounting is not None:
            await accounting.reserve_action("lab")
        limits.reserve_lab()
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
            response = await client.get(
                lab_url + "/v1/customers" + ("?cursor=page-2" if page == "next" else ""),
                timeout=min(10, limits.settings.probe_request_timeout_seconds),
            )
            response.raise_for_status()
            page = response.json()
        return envelope({
            "http_status": response.status_code,
            "observed_record_count": len(page["customers"]),
            "first_customer_id": page["customers"][0]["id"],
            "continuation_present": include_continuation and page.get("next_cursor") is not None,
        }, evidence_refs=["phase0-first-page"])

    annotations = ToolAnnotations(readOnlyHint=True, destructiveHint=False)
    if schema_probe:
        async def inspect_customer_page(options: PaginationOptions) -> dict[str, object]:
            """Read one authorized synthetic pagination page with bounded options."""
            return await observe_page(options.include_continuation, options.page)

        registered = Tool.from_function(inspect_customer_page, annotations=annotations,
                                        structured_output=True)
        # Public SDK metadata supports an explicit strict argument model. This
        # makes the discovered contract and server revalidation identical.
        registered.fn_metadata.arg_model = PaginationArguments
        registered.parameters = PaginationArguments.model_json_schema()
    else:
        async def inspect_customer_page() -> dict[str, object]:
            """Observe the first page of the authorized synthetic customer API."""
            return await observe_page()

        registered = Tool.from_function(inspect_customer_page, annotations=annotations,
                                        structured_output=True)
    mcp = FastMCP("synthetic-pagination", tools=[registered], stateless_http=True,
                  json_response=True, log_level="CRITICAL")

    async with serve_loopback_mcp(mcp.streamable_http_app()) as url:
        yield url


async def run_probe(settings: LiveProbeSettings, lab_url: str, client=None) -> dict:
    from api_debugger.schema_bridge import discover_tools, open_mcp_session, validate_and_dispatch

    limits = ProbeLimits(settings)
    owned = client is None
    client = client or model_client(settings)
    try:
        async with asyncio.timeout(limits.deadline - time.monotonic()):
            async with diagnostic_server(lab_url, limits) as mcp_url:
                async with open_mcp_session(mcp_url, settings.probe_request_timeout_seconds) as session:
                    catalog = await discover_tools(session, frozenset({"inspect_customer_page"}))
                    tool = catalog.tools["inspect_customer_page"]
                    if tool.inputSchema.get("properties") != {}:
                        raise ProbeFailure("unsupported_tool_schema")
                    contents = [types.Content(role="user", parts=[types.Part(text=(
                        "Call inspect_customer_page once with no arguments. Then report "
                        "the first_customer_id exactly as observed in the tool result."
                    ))])]

                    async def generate(mode):
                        config = types.GenerateContentConfig(
                            tools=[types.Tool(function_declarations=list(catalog.declarations))],
                            tool_config=types.ToolConfig(function_calling_config=
                                types.FunctionCallingConfig(mode=mode)),
                            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                            automatic_continuation=False,
                            max_output_tokens=settings.max_model_output_tokens,
                            candidate_count=1,
                        )
                        return await generate_once(client, settings, limits, contents, config)

                    first = await generate("ANY")
                    if not first.candidates or first.candidates[0].content is None:
                        raise ProbeFailure("missing_model_content")
                    original = first.candidates[0].content
                    restored = unpack_content(pack_content(original))
                    if restored != original:
                        raise ProbeFailure("history_roundtrip_failed")
                    calls = [p.function_call for p in restored.parts or [] if p.function_call]
                    if len(calls) != 1 or calls[0].name != tool.name:
                        raise ProbeFailure("invalid_tool_name_or_count")
                    call = calls[0]
                    if call.args not in ({}, None):
                        raise ProbeFailure("invalid_tool_arguments")
                    result = await validate_and_dispatch(session, tool, call, limits)
                    if result["status"] != "passed":
                        raise ProbeFailure("tool_failed")
                    observation = result["observation"]
                    contents.extend([restored, types.Content(role="user", parts=[
                        types.Part(function_response=types.FunctionResponse(
                            name=call.name, id=call.id, response=observation))])])
                    second = await generate("NONE")
                    if not second.candidates or not second.candidates[0].content:
                        raise ProbeFailure("missing_final_content")
                    final_parts = second.candidates[0].content.parts or []
                    if any(part.function_call for part in final_parts):
                        raise ProbeFailure("unexpected_final_tool_call")
                    answer = " ".join(p.text for p in final_parts if p.text and not p.thought)
                    observed = observation["data"]["first_customer_id"]
                    if observed not in answer:
                        raise ProbeFailure("final_answer_not_grounded")
                    return {"model_requests": limits.model_requests,
                            "tool_invocations": limits.server_invocations,
                            "lab_requests": limits.lab_requests,
                            "history_roundtrip": "passed", "grounding": "passed",
                            "accounting": "process_local"}
    finally:
        if owned:
            await client.aio.aclose()
            client.close()


def manual_probe(settings: LiveProbeSettings) -> dict:
    # Executable synthetic fixture only; no evaluator expected IDs or fault labels.
    lab = CustomerAPI({
        None: {"customers": [{"id": "synthetic-101"}, {"id": "synthetic-205"}], "next_cursor": "page-2"},
        "page-2": {"customers": [{"id": "synthetic-309"}], "next_cursor": "page-3"},
        "page-3": {"customers": [{"id": "synthetic-412"}], "next_cursor": None},
    })
    # Validate reservations before starting any local service or constructing ADC.
    ProbeLimits(settings)
    with lab.serve() as lab_url:
        return asyncio.run(run_probe(settings, lab_url))


async def generate_once(
    client, settings, limits, contents, config,
    *, accounting=None, attempt_id=None,
    material: Sequence[types.Content] | None = None,
    input_bytes: int | None = None,
    on_dispatch: Callable[[int | None], None] | None = None,
    on_response: Callable[[], None] | None = None,
):
    """Shared pre-send reservation, timeout and usage checks for one SDK request."""
    measured = list(material) if material is not None else model_input_material(contents, config)
    timeout = settings.probe_request_timeout_seconds
    saved = None
    local_attempt = None
    if accounting is None:
        local_attempt = limits.reserve_model(measured, input_bytes=input_bytes)
        timeout = limits.remaining_timeout()
    else:
        if config.automatic_continuation is not False or not config.automatic_function_calling.disable:
            raise ProbeFailure("automatic_execution_must_be_disabled")
        size = serialized_model_input_bytes(measured) if input_bytes is None else input_bytes
        saved = await accounting.reserve(attempt_id, size, config.max_output_tokens)
        from datetime import datetime, timezone
        timeout = min(saved["call_timeout"], (saved["deadline"] - datetime.now(timezone.utc)).total_seconds())
        if timeout <= 0:
            raise ProbeFailure("deadline_exhausted")
    # Signal the actual SDK dispatch boundary only after reservation and deadline checks succeed.
    if on_dispatch is not None:
        on_dispatch(local_attempt)
    try:
        async with asyncio.timeout(timeout):
            response = await client.aio.models.generate_content(
                model=settings.agent_model_id, contents=contents, config=config)
    except Exception as error:
        from google.genai.errors import APIError
        if accounting is not None and isinstance(error, APIError):
            await accounting.complete(attempt_id, "failed")
        # Timeouts/transport errors/cancellation retain their unknown outcome.
        raise
    # Record response receipt before usage validation, accounting completion, or settlement.
    if on_response is not None:
        on_response()
    usage = response.usage_metadata
    metadata = usage.model_dump(mode="json") if usage is not None else None
    if accounting is not None:
        await accounting.complete(attempt_id, "succeeded", metadata)
    if usage and (
        (usage.prompt_token_count or 0) > (saved["input_allowance"] if saved else settings.probe_input_token_allowance)
        or (usage.total_token_count or 0) > (saved["input_allowance"] + saved["output_allowance"] if saved else limits.per_request_tokens)
    ):
        raise ProbeFailure("reported_usage_exceeded_reservation")
    if local_attempt is not None:
        limits.settle_model(local_attempt, metadata)
    return response


class PaginationReport(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    summary: str = Field(min_length=1, max_length=1000)
    observed_record_count: int = Field(ge=0)


async def run_structured_probe(settings: LiveProbeSettings, client=None) -> dict:
    limits = ProbeLimits(settings, model_request_limit=1)
    owned = client is None
    client = client or model_client(settings)
    try:
        async with asyncio.timeout(limits.deadline - time.monotonic()):
            observation = {"http_status": 200, "observed_record_count": 2,
                           "continuation_present": True}
            contents = [types.Content(role="user", parts=[types.Part(text=(
                "Report this synthetic pagination observation. Return a summary and "
                "observed_record_count exactly as observed: " + json.dumps(observation)
            ))])]
            config = types.GenerateContentConfig(
                response_mime_type="application/json",
                response_json_schema=PaginationReport.model_json_schema(),
                max_output_tokens=settings.max_model_output_tokens,
                candidate_count=1,
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                automatic_continuation=False,
            )
            response = await generate_once(client, settings, limits, contents, config)
            if not response.candidates or not response.candidates[0].content:
                raise ProbeFailure("invalid_structured_output")
            parts = response.candidates[0].content.parts or []
            if any(part.function_call for part in parts):
                raise ProbeFailure("invalid_structured_output")
            text = "".join(part.text for part in parts if part.text and not part.thought)
            try:
                report = PaginationReport.model_validate_json(text, strict=True)
            except ValidationError:
                raise ProbeFailure("invalid_structured_output") from None
            if report.observed_record_count != observation["observed_record_count"]:
                raise ProbeFailure("structured_count_mismatch")
            return {"model_requests": limits.model_requests, "tool_invocations": 0,
                    "lab_requests": 0, "structured_output": "passed",
                    "grounding": "passed", "accounting": "process_local"}
    finally:
        if owned:
            await client.aio.aclose()
            client.close()


def manual_structured_probe(settings: LiveProbeSettings) -> dict:
    return asyncio.run(run_structured_probe(settings))


class PaginationOptions(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    page: Literal["first", "next"]
    include_continuation: bool = True


class PaginationArguments(ArgModelBase):
    model_config = ConfigDict(strict=True, extra="forbid")
    options: PaginationOptions


async def run_schema_bridge_probe(settings, mcp_url, client):
    """Nonbillable harness when given the existing stub Gemini HTTP client."""
    from api_debugger.schema_bridge import (
        UnsupportedSchema, discover_tools, open_mcp_session, schema_fingerprint, validate_and_dispatch,
    )

    limits = ProbeLimits(settings, model_request_limit=1)
    async with asyncio.timeout(limits.deadline - time.monotonic()):
        async with open_mcp_session(mcp_url, settings.probe_request_timeout_seconds) as session:
            try:
                catalog = await discover_tools(session, frozenset({"inspect_customer_page"}))
            except UnsupportedSchema:
                return {"status": "failed", "error": {"type": "UNSUPPORTED_SCHEMA"}}
            tool = catalog.tools["inspect_customer_page"]
            config = types.GenerateContentConfig(
                tools=[types.Tool(function_declarations=list(catalog.declarations))],
                tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(mode="ANY")),
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                automatic_continuation=False, max_output_tokens=settings.max_model_output_tokens,
            )
            response = await generate_once(client, settings, limits, [types.Content(
                role="user", parts=[types.Part(text="Inspect the first synthetic customer page.")])], config)
            content = response.candidates[0].content if response.candidates else None
            calls = [part.function_call for part in content.parts or [] if part.function_call] if content else []
            if len(calls) != 1:
                return {"status": "failed", "error": {"type": "INVALID_CALL_COUNT"}}
            outcome = await validate_and_dispatch(session, tool, calls[0], limits)
            return outcome | {"model_requests": limits.model_requests,
                              "tool_dispatches": limits.tool_calls,
                              "schema_fingerprint": schema_fingerprint(tool)}


async def generate_with_durable_retry(client, settings, accounting, contents, config, *, first_attempt_id=None):
    """Dispatcher owns physical attempts; every retry requires a new DB commit."""
    from uuid import uuid4
    from google.genai.errors import ServerError
    from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_random_exponential

    run = await accounting.get_run()

    async def before_sleep(state):
        await accounting.check_retry(state.next_action.sleep)

    async for attempt in AsyncRetrying(
        retry=retry_if_exception(lambda exc: isinstance(exc, ServerError) and exc.code == 503),
        stop=stop_after_attempt(run["transport_attempt_ceiling"]),
        wait=wait_random_exponential(multiplier=0.01, max=0.05),
        before_sleep=before_sleep, reraise=True,
    ):
        with attempt:
            attempt_id = first_attempt_id if attempt.retry_state.attempt_number == 1 and first_attempt_id else uuid4()
            return await generate_once(client, settings, None, contents, config,
                                       accounting=accounting, attempt_id=attempt_id)
