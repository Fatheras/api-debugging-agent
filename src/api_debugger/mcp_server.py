"""Scope-bound lab diagnostics over the pinned MCP Streamable HTTP transport."""

import json
import re
from asyncio import Lock
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hmac import compare_digest, digest
from secrets import token_bytes
from typing import TYPE_CHECKING, Annotated, Literal
from urllib.error import HTTPError, URLError
from uuid import uuid4

import uvicorn
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from pydantic_settings import SettingsError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.applications import Starlette
from starlette.types import Message, Receive, Scope, Send

from api_debugger.config import DEFAULT_MCP_ALLOWED_HOSTS, DEFAULT_MCP_ALLOWED_ORIGINS, LocalMCPSettings
from api_debugger.corpus_sources import CorpusError
from api_debugger.execution_database import load_runtime_integration
from api_debugger.lab.cases import FixtureName, SavedIntegration
from api_debugger.lab.customer_api import ObservedRoute, RequestObservation
from api_debugger.lab.customer_client import EventSyncResult
from api_debugger.lab.observations import (
    DeliveryObservation, IntegrationObservation, capture_sync, run_local_probe, run_seeded_client,
)
from api_debugger.lab.version_scenario import VERSION_FIXTURE_VERSION
from api_debugger.mcp_transport import server_config
from api_debugger.observation_payload import INVESTIGATION_SCOPE_META, envelope, scrub_payload, scrub_text

if TYPE_CHECKING:
    from api_debugger.corpus_retrieval import CorpusRetriever

MAX_PAGE = 50
MAX_EXCERPT_BYTES = 8192
MAX_EVIDENCE = 256
Reference = Annotated[str, Field(strict=True, min_length=1, max_length=96)]


class ToolFailure(Exception):
    """A fixed public tool error code."""


class ToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class ContextArguments(ToolArguments):
    integration_ref: Reference


class DetailsArguments(ToolArguments):
    request_ref: Reference


class DeliveryArguments(ToolArguments):
    delivery_ref: Reference


class ProbeArguments(ToolArguments):
    operation: Literal["list_customers"]
    cursor: Annotated[str, Field(strict=True, min_length=1, max_length=128)] | None = None

    @field_validator("operation", mode="before")
    @classmethod
    def supported_operation(cls, value: object) -> object:
        if isinstance(value, str) and value != "list_customers":
            raise ToolFailure("UNSUPPORTED_OPERATION")
        return value


class TrialArguments(ToolArguments):
    mode: Literal["baseline"]


class EvidenceArguments(ToolArguments):
    evidence_ref: Reference
    offset: Annotated[int, Field(strict=True, ge=0)] = 0
    max_bytes: Annotated[int, Field(strict=True, ge=1, le=MAX_EXCERPT_BYTES)] = MAX_EXCERPT_BYTES


class SearchArguments(ToolArguments):
    query: Annotated[str, Field(strict=True, min_length=1, max_length=512)]
    api_version: Literal["v1", "v2"] | None = None

    @field_validator("query")
    @classmethod
    def normalize_query(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("invalid search query")
        return value.strip()


class QueryArguments(ToolArguments):
    start: AwareDatetime = Field(description="Inclusive ISO 8601 start with timezone")
    end: AwareDatetime = Field(description="Exclusive ISO 8601 end with timezone")
    route: ObservedRoute | None = None
    status_family: Literal["2xx", "3xx", "4xx", "5xx"] | None = None
    limit: Annotated[int, Field(strict=True, ge=1, le=MAX_PAGE)] = 20
    cursor: Annotated[str, Field(strict=True, max_length=96)] | None = None

    @field_validator("start", "end", mode="before")
    @classmethod
    def parse_timestamp(cls, value: object) -> datetime:
        if not isinstance(value, str) or len(value) > 40:
            raise ValueError("ISO 8601 timestamp required")
        return datetime.fromisoformat(value)

    @model_validator(mode="after")
    def bounded_range(self):
        if not timedelta(0) < self.end - self.start <= timedelta(days=31):
            raise ValueError("invalid time range")
        return self


TOOLS: dict[str, tuple[type[ToolArguments], str]] = {
    "get_integration_context": (ContextArguments, "Read the saved integration configuration and evidence references."),
    "query_requests": (QueryArguments, "Read one page of observed requests in a time range of up to 31 days."),
    "get_request_details": (DetailsArguments, "Read bounded request and response metadata for one observed request."),
    "inspect_event_delivery": (DeliveryArguments, "Read the observed subscription, delivery receipt and consumption."),
    "probe_api": (ProbeArguments, "Send one read-only customer list request with an optional documented cursor."),
    "run_client_trial": (TrialArguments, "Run the saved configuration in a fresh isolated baseline fixture."),
    "read_evidence": (EvidenceArguments, "Read a bounded excerpt of authorized diagnostic evidence."),
}


@dataclass
class IntegrationScope:
    snapshot: IntegrationObservation
    seed: int
    evidence: dict[str, str] = field(default_factory=dict)
    diagnostic_lock: Lock = field(default_factory=Lock)
    corpus_scopes: tuple[str, ...] = ("public",)
    fixture: FixtureName = "events"
    revision_override: str | None = None
    saved_override: SavedIntegration | None = None
    refresh_saved: Callable[[], SavedIntegration] | None = field(default=None, repr=False, compare=False)

    @property
    def saved(self) -> SavedIntegration:
        return self.saved_override or SavedIntegration(
            self.snapshot.integration_ref, self.fixture, self.seed, self.snapshot.config,
            revision_override=self.revision_override,
        )


def populate_observation_evidence(scope: IntegrationScope, credentials: tuple[str, ...]) -> None:
    """Populate deterministic request/delivery evidence excerpts for the active snapshot."""
    snapshot = scope.snapshot
    for index, row in enumerate(snapshot.requests):
        ref = snapshot.request_ref(index)
        scope.evidence[ref] = evidence_text({"request_ref": ref} | request_details(row), credentials)
    for index, row in enumerate(snapshot.deliveries):
        ref = snapshot.delivery_ref(index)
        scope.evidence[ref] = evidence_text({"delivery_ref": ref} | delivery_details(row), credentials)


async def refresh_scope(scope: IntegrationScope, credentials: tuple[str, ...]) -> None:
    """Reload DB-backed integration state when the saved revision changes."""
    if scope.refresh_saved is None:
        return
    async with scope.diagnostic_lock:
        try:
            loaded = await run_in_threadpool(scope.refresh_saved)
        except Exception:
            raise ToolFailure("SCOPE_UNAVAILABLE") from None
        current = scope.saved
        if (
            loaded.revision == current.revision
            and loaded.seed == scope.seed
            and loaded.fixture == scope.fixture
            and loaded.config == current.config
        ):
            return
        scope.snapshot = loaded.observe()
        scope.seed = loaded.seed
        scope.fixture = loaded.fixture
        scope.revision_override = loaded.revision
        scope.saved_override = None
        scope.evidence.clear()
        populate_observation_evidence(scope, credentials)


def request_metadata(row: RequestObservation) -> dict[str, object]:
    return {
        "observed_at": row.observed_at.isoformat(),
        "method": row.method, "route": row.route, "http_status": row.status,
    }


def request_details(row: RequestObservation) -> dict[str, object]:
    return request_metadata(row) | {
        "cursor_present": row.cursor_present, "observed_record_count": row.record_count,
        "continuation_present": row.continuation_present,
    }


def delivery_details(delivery: DeliveryObservation) -> dict[str, object]:
    return {
        "subscription": {"id": delivery.subscription_id, "event_type": delivery.event_type},
        "receipt": {
            "id": delivery.receipt_id, "event_id": delivery.event_id,
            "status": "delivered" if delivery.delivered else "unknown",
        },
        "consumption": {"event_id": delivery.event_id, "consumed": delivery.consumed},
    }


def evidence_text(data: dict[str, object], credentials: tuple[str, ...]) -> str:
    # ASCII encoding makes byte offsets safe even for excerpts inside escaped text.
    serialized = json.dumps(scrub_payload(data, credentials), ensure_ascii=True)
    return scrub_text(serialized, credentials)


def read_evidence(
    scope: IntegrationScope, args: EvidenceArguments, corpus: "CorpusRetriever | None",
    credentials: tuple[str, ...],
) -> dict[str, object]:
    text = scope.evidence.get(args.evidence_ref)
    if text is None and corpus is not None and re.fullmatch(r"[a-f0-9]{64}", args.evidence_ref):
        try:
            chunk = corpus.get_chunk(args.evidence_ref, scope.corpus_scopes)
        except Exception:
            raise ToolFailure("CORPUS_UNAVAILABLE") from None
        if chunk is not None:
            text = evidence_text({**chunk.citation(), "content": chunk.content}, credentials)
    if text is None:
        raise ToolFailure("NOT_FOUND")
    if args.offset > len(text):
        raise ToolFailure("INVALID_ARGUMENT")
    end = min(args.offset + args.max_bytes, len(text))
    has_more = end < len(text)
    return envelope({
        "excerpt": text[args.offset:end], "offset": args.offset, "total_bytes": len(text),
        "next_offset": end if has_more else None,
    }, evidence_refs=[args.evidence_ref], truncated=has_more)


def search_docs(corpus: "CorpusRetriever", scope: IntegrationScope, args: SearchArguments) -> dict[str, object]:
    try:
        chunks = corpus.search(args.query, scope.corpus_scopes, args.api_version)
    except CorpusError as error:
        code = "INVALID_ARGUMENT" if str(error) == "corpus_query_too_long" else "CORPUS_UNAVAILABLE"
        raise ToolFailure(code) from None
    except Exception:
        raise ToolFailure("CORPUS_UNAVAILABLE") from None
    results = [chunk.excerpt() for chunk in chunks]
    return envelope(
        {"snapshot_id": corpus.snapshot_id, "results": results},
        evidence_refs=[chunk.chunk_id for chunk in chunks],
        truncated=any(result["excerpt_truncated"] for result in results),
    )


def diagnostic_data(scope: IntegrationScope, args: ProbeArguments | TrialArguments) -> dict[str, object]:
    snapshot = scope.snapshot
    try:
        if isinstance(args, ProbeArguments):
            request = run_local_probe(
                scope.seed, snapshot.config.pagination, args.cursor, api=scope.saved.new_scenario().api,
            )
            return {"operation": args.operation} | request_details(request)

        if scope.fixture != "events":
            scenario = scope.saved.new_scenario()
            records = run_seeded_client(scenario.api, snapshot.config, event_sync=False)
            assert isinstance(records, list)
            return {"mode": args.mode, "outcome": "completed", "request_count": len(scenario.api.request_observations),
                    "customer_count": len(records), "delivery_count": 0, "deliveries": []}
        scenario = scope.saved.new_scenario()
        result = run_seeded_client(scenario.api, snapshot.config, event_sync=True)
        assert isinstance(result, EventSyncResult)
        trial = capture_sync(snapshot.integration_ref, scenario.api, snapshot.config, result)
        return {
            "mode": args.mode, "outcome": "completed", "request_count": len(trial.requests),
            "customer_count": len(result.customers), "delivery_count": len(trial.deliveries),
            "deliveries": [delivery_details(row) for row in trial.deliveries],
        }
    except TimeoutError:
        raise ToolFailure("TIMEOUT") from None
    except HTTPError:
        raise ToolFailure("TRIAL_FAILED") from None
    except URLError as exc:
        code = "TIMEOUT" if isinstance(exc.reason, TimeoutError) else "LAB_UNAVAILABLE"
        raise ToolFailure(code) from None
    except (RuntimeError, ValueError):
        raise ToolFailure("TRIAL_FAILED" if isinstance(args, TrialArguments) else "PROBE_FAILED") from None


async def run_diagnostic(
    scope: IntegrationScope, args: ProbeArguments | TrialArguments, credentials: tuple[str, ...],
) -> dict[str, object]:
    async with scope.diagnostic_lock:
        if len(scope.evidence) >= MAX_EVIDENCE:
            raise ToolFailure("RATE_LIMITED")
        data = await run_in_threadpool(diagnostic_data, scope, args)
        ref = f"ev-{uuid4().hex}"
        scope.evidence[ref] = evidence_text(data, credentials)
    return envelope(data, evidence_refs=[ref])


def read_observation(
    observation: IntegrationObservation, args: ToolArguments, cursor_key: bytes, tool_names: list[str],
) -> dict[str, object]:
    if isinstance(args, ContextArguments):
        if args.integration_ref != observation.integration_ref:
            raise ToolFailure("NOT_FOUND")
        config = observation.config
        pagination = config.pagination
        refs = [observation.request_ref(i) for i in range(min(MAX_PAGE, len(observation.requests)))]
        refs.extend(observation.delivery_ref(i) for i in range(
            min(MAX_PAGE - len(refs), len(observation.deliveries))
        ))
        return envelope({
            "integration_ref": observation.integration_ref,
            "contract_version": VERSION_FIXTURE_VERSION,
            "configuration": {
                "event_type": config.event_type,
                "pagination": {
                    "api_version": pagination.api_version,
                    "records_path": pagination.records_path,
                    "continuation_token_field": pagination.continuation_token_field,
                    "cursor_parameter": pagination.cursor_parameter,
                    "max_requests": pagination.max_requests,
                    "timeout_seconds": pagination.timeout_seconds,
                },
            },
            "allowed_operations": tool_names,
        }, evidence_refs=refs, truncated=len(observation.requests) + len(observation.deliveries) > len(refs))

    if isinstance(args, QueryArguments):
        return query_requests(observation, args, cursor_key)

    if isinstance(args, DetailsArguments):
        for index, request in enumerate(observation.requests):
            if args.request_ref == observation.request_ref(index):
                return envelope({"request_ref": args.request_ref} | request_details(request),
                                evidence_refs=[args.request_ref])

    if isinstance(args, DeliveryArguments):
        for index, delivery in enumerate(observation.deliveries):
            if args.delivery_ref == observation.delivery_ref(index):
                return envelope({"delivery_ref": args.delivery_ref} | delivery_details(delivery),
                                evidence_refs=[args.delivery_ref])

    raise ToolFailure("NOT_FOUND")


def query_requests(
    observation: IntegrationObservation, args: QueryArguments, cursor_key: bytes,
) -> dict[str, object]:
    start, end = args.start.astimezone(UTC), args.end.astimezone(UTC)
    query = json.dumps([
        observation.integration_ref, start.isoformat(), end.isoformat(),
        args.route, args.status_family, args.limit,
    ])

    def cursor_at(offset: int) -> str:
        signature = digest(cursor_key, f"{query}:{offset}".encode(), "sha256").hex()
        return f"{offset}.{signature}"

    offset = 0
    if args.cursor is not None:
        offset_text, _, _ = args.cursor.partition(".")
        if not offset_text.isascii() or not offset_text.isdecimal():
            raise ToolFailure("INVALID_ARGUMENT")
        offset = int(offset_text)
        if not args.cursor.isascii() or not compare_digest(args.cursor, cursor_at(offset)):
            raise ToolFailure("INVALID_ARGUMENT")

    page = []
    refs = []
    matches = 0
    has_more = False
    for index, request in enumerate(observation.requests):
        if (
            not start <= request.observed_at < end
            or (args.route is not None and args.route != request.route)
            or (args.status_family is not None and args.status_family != f"{request.status // 100}xx")
        ):
            continue
        matches += 1
        if matches <= offset:
            continue
        if len(page) == args.limit:
            has_more = True
            break
        ref = observation.request_ref(index)
        page.append({"request_ref": ref} | request_metadata(request))
        refs.append(ref)

    next_cursor = cursor_at(offset + len(page)) if has_more else None
    return envelope({"requests": page}, evidence_refs=refs, next_cursor=next_cursor, truncated=has_more)


def observation_app(
    scopes: Mapping[str, IntegrationScope],
    corpus: "CorpusRetriever | None" = None,
    *,
    allowed_hosts: Sequence[str] = DEFAULT_MCP_ALLOWED_HOSTS,
    allowed_origins: Sequence[str] = DEFAULT_MCP_ALLOWED_ORIGINS,
) -> Starlette:
    server: Server = Server("local-lab-observations")
    tools = dict(TOOLS)
    if corpus is not None:
        tools["search_docs"] = (SearchArguments, "Search authorized API documentation for versioned excerpts.")
    tool_names = list(tools)
    cursor_key = token_bytes(32)
    credentials = tuple(scopes)
    for scope in scopes.values():
        populate_observation_evidence(scope, credentials)
    # Hash before comparing so an untrusted header has a fixed comparison length.
    token_key = token_bytes(32)
    authorized = [(digest(token_key, token.encode(), "sha256"), scope) for token, scope in scopes.items()]

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        request = server.request_context.request
        if not isinstance(request, Request):
            raise ToolFailure("NOT_AUTHORIZED")
        scope: IntegrationScope = request.state.integration_scope
        await refresh_scope(scope, credentials)
        async with scope.diagnostic_lock:
            binding = {INVESTIGATION_SCOPE_META: {
                "integration_ref": scope.snapshot.integration_ref,
                "corpus_snapshot_id": corpus.snapshot_id if corpus is not None else None,
                "fixture": scope.fixture,
                "baseline_revision": scope.saved.revision,
            }}
        return [
            types.Tool(name=name, description=description, inputSchema=model.model_json_schema(),
                       _meta=binding if name == "get_integration_context" else None,
                       annotations=types.ToolAnnotations(
                           readOnlyHint=name != "run_client_trial", destructiveHint=False,
                       ))
            for name, (model, description) in tools.items()
        ]

    # SDK validation messages may echo rejected arguments. Validate against the
    # same Pydantic model used for discovery and construct a fixed error result.
    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict) -> types.CallToolResult:
        try:
            request = server.request_context.request
            if not isinstance(request, Request):
                raise ToolFailure("NOT_AUTHORIZED")
            scope: IntegrationScope = request.state.integration_scope
            if name not in tools:
                raise ToolFailure("UNSUPPORTED_OPERATION")
            args = tools[name][0].model_validate(arguments)
            await refresh_scope(scope, credentials)
            if isinstance(args, (ProbeArguments, TrialArguments)):
                payload = await run_diagnostic(scope, args, credentials)
            elif isinstance(args, EvidenceArguments):
                async with scope.diagnostic_lock:
                    payload = await run_in_threadpool(read_evidence, scope, args, corpus, credentials)
            elif isinstance(args, SearchArguments) and corpus is not None:
                payload = await run_in_threadpool(search_docs, corpus, scope, args)
            else:
                async with scope.diagnostic_lock:
                    payload = read_observation(scope.snapshot, args, cursor_key, tool_names)
                    if isinstance(args, ContextArguments):
                        data = payload["data"]
                        assert isinstance(data, dict)
                        data.update(fixture=scope.fixture, baseline_revision=scope.saved.revision)
            payload = scrub_payload(payload, credentials)
        except (ValidationError, OverflowError):
            payload = envelope({"code": "INVALID_ARGUMENT"}, status="error")
        except ToolFailure as exc:
            payload = envelope({"code": exc.args[0]}, status="error")
        except Exception:
            payload = envelope({"code": "INTERNAL_ERROR"}, status="error")
        return types.CallToolResult(
            structuredContent=payload, isError=payload["status"] == "error",
            content=[types.TextContent(type="text", text=json.dumps(payload))],
        )

    manager = StreamableHTTPSessionManager(
        app=server, stateless=True, json_response=True, max_request_body_size=8192,
        security_settings=TransportSecuritySettings(
            allowed_hosts=list(allowed_hosts),
            allowed_origins=list(allowed_origins),
        ),
    )

    async def endpoint(scope: Scope, receive: Receive, send: Send) -> None:
        headers = Headers(scope=scope).getlist("authorization")
        scheme, _, token = headers[0].partition(" ") if len(headers) == 1 else ("", "", "")
        supplied = digest(token_key, token.encode(), "sha256")
        integration_scope = None
        if scheme.lower() == "bearer":
            for fingerprint, candidate in authorized:
                if compare_digest(supplied, fingerprint):
                    integration_scope = candidate
        if integration_scope is None:
            await JSONResponse({"code": "NOT_AUTHORIZED"}, status_code=401,
                               headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
            return
        scope.setdefault("state", {})["integration_scope"] = integration_scope

        rejected = False

        async def send_safe(message: Message) -> None:
            nonlocal rejected
            if message["type"] == "http.response.start" and message["status"] == 400:
                # The SDK may include raw protocol version or validation inputs.
                rejected = True
                error = types.JSONRPCError(
                    jsonrpc="2.0", id="server-error",
                    error=types.ErrorData(code=types.INVALID_REQUEST, message="INVALID_REQUEST"),
                )
                await JSONResponse(error.model_dump(mode="json"), status_code=400)(scope, receive, send)
            if not rejected:
                await send(message)

        await manager.handle_request(scope, receive, send_safe)

    class MCPEndpoint:
        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            await endpoint(scope, receive, send)

    app = Starlette(routes=[Route("/mcp", MCPEndpoint())], lifespan=lambda _: manager.run())
    app.router.redirect_slashes = False
    return app


def serve_local_mcp() -> int:
    try:
        settings = LocalMCPSettings.from_environment()
    except (ValueError, TypeError, SettingsError):
        print("mcp_invalid_configuration")
        return 1
    try:
        corpus = None
        if settings.corpus_read_database_url is not None:
            from api_debugger.corpus_retrieval import CorpusRetriever

            corpus = CorpusRetriever(settings)
        def load_scope(integration_ref: str, fixture: FixtureName) -> SavedIntegration:
            return load_runtime_integration(
                integration_ref, fixture, settings.database_url,
                trusted_hosts=settings.postgres_trusted_hosts,
            )

        primary = load_scope("lab-demo", settings.mcp_primary_fixture)
        scopes = {settings.mcp_local_token.get_secret_value(): IntegrationScope(
            primary.observe(), primary.seed, corpus_scopes=settings.mcp_primary_corpus_scopes,
            fixture=primary.fixture, revision_override=primary.revision,
            refresh_saved=(
                (lambda: load_scope("lab-demo", settings.mcp_primary_fixture))
                if settings.database_url is not None
                else None
            ),
        )}
        if settings.mcp_secondary_token is not None:
            secondary = load_scope("lab-secondary", settings.mcp_secondary_fixture)
            scopes[settings.mcp_secondary_token.get_secret_value()] = IntegrationScope(
                secondary.observe(), secondary.seed, corpus_scopes=settings.mcp_secondary_corpus_scopes,
                fixture=secondary.fixture, revision_override=secondary.revision,
                refresh_saved=(
                    (lambda: load_scope("lab-secondary", settings.mcp_secondary_fixture))
                    if settings.database_url is not None
                    else None
                ),
            )
        app = observation_app(
            scopes, corpus,
            allowed_hosts=settings.mcp_allowed_hosts, allowed_origins=settings.mcp_allowed_origins,
        )
        config = server_config(app, host=settings.mcp_bind_host, port=settings.mcp_port, standalone=True)
        uvicorn.Server(config).run()
    except (Exception, SystemExit):
        print("mcp_start_failed")
        return 1
    return 0
