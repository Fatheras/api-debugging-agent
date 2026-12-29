"""Private HTTP control API for the durable investigation worker."""

import asyncio
from collections.abc import Awaitable, Callable
import json
import os
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Path as FastAPIPath, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from pydantic_settings import SettingsError

from api_debugger.artifact_storage import ArtifactObjectStore
from api_debugger.config import (
    APIServerSettings, Identifier, InvestigationConnectionSettings, OperatorAuthSettings, safe_validation_errors,
)
from api_debugger.console_requests import submit_once
from api_debugger.console_views import (
    build_run_report_view, decision_model_id, export_summary, find_artifact, proposal_view,
    proposal_view_with_sequences, published_report, recorded_usage, run_status, saved_artifacts,
)
from api_debugger.durable_execution import Decision, OperatorPrincipal, authenticate_operator, record_proposal_decision
from api_debugger.execution_database import ExecutionError, execution_connection
from api_debugger.investigation import INVESTIGATION_TOOLS, MAX_SYMPTOM_CHARS, investigation_binding
from api_debugger.investigation_worker import enqueue_investigation, read_queued_run, submit_clarification
from api_debugger.lab.cases import EventType
from api_debugger.observation_payload import scrub_text
from api_debugger.run_exports import read_run_export_evidence, read_run_export_report
from api_debugger.schema_bridge import discover_tools, open_mcp_session

RequestKey = Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")]
Reference = Annotated[str, FastAPIPath(min_length=1, max_length=300)]
DEFAULT_WEB_DIST_DIR = Path(__file__).resolve().parents[2] / "web" / "dist"


def resolve_web_dist_dir(
    static_dir: Path | None = None, settings: OperatorAuthSettings | None = None,
) -> Path:
    if static_dir is not None:
        return static_dir
    if settings is not None and settings.web_dist_dir is not None:
        return settings.web_dist_dir
    if env := os.environ.get("WEB_DIST_DIR", "").strip():
        return Path(env)
    return DEFAULT_WEB_DIST_DIR
BUDGET_FIELDS = (
    "max_model_turns", "max_tool_calls", "max_trials", "max_lab_http_requests",
    "max_run_tokens", "max_estimated_run_cost", "max_active_seconds",
)
ERROR_STATUSES = {
    "NOT_FOUND": 404,
    "REPORT_NOT_AVAILABLE": 404,
    "EXPORT_NOT_AVAILABLE": 404,
    "EXPORT_NOT_CONFIGURED": 404,
    "EXPORT_NOT_FOUND": 404,
    "NOT_AUTHORIZED": 403,
    "EXPORT_INVALID_REFERENCE": 400,
    "RUN_NOT_COMPLETED": 409,
    "INVALID_SYMPTOM": 422,
    "INVALID_CLARIFICATION": 422,
    "UNSUPPORTED_DEMO_INTEGRATION": 422,
    "EXPORT_INTEGRITY_MISMATCH": 502,
    "EXPORT_ACCESS_DENIED": 502,
    "EXPORT_BUCKET_NOT_FOUND": 502,
    "EXPORT_AUTH_FAILED": 502,
    "EXPORT_STORAGE_UNAVAILABLE": 503,
    "EXPORT_CREDENTIALS_MISSING": 503,
    "DATABASE_UNAVAILABLE": 503,
    "DATABASE_ERROR": 503,
    "INVALID_DATABASE_URL": 503,
    "MIGRATION_REQUIRED": 503,
}


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class StartRun(Submission):
    symptom: str = Field(min_length=1, max_length=MAX_SYMPTOM_CHARS)
    integration_ref: Identifier | None = None
    expected_event: EventType | None = None


class Answer(Submission):
    question_id: Identifier
    event: EventType


class Approval(Submission):
    proposal_ref: Identifier
    proposal_revision: int = Field(ge=1, le=2_147_483_647)
    decision: Decision
    reason: str | None = Field(default=None, max_length=800)


def local_database_ready(settings: OperatorAuthSettings, connection: InvestigationConnectionSettings) -> None:
    with execution_connection(
        settings.database_url, read_only=True, trusted_hosts=settings.postgres_trusted_hosts,
    ) as conn:
        conn.execute("""
            SELECT r.agent_backend, r.report_version, e.report_object_key,
                   t.reservations, j.recovery_error, o.verification_requests
            FROM app.runs r, app.run_exports e, app.investigation_threads t, app.jobs j, app.operations o,
                 app.proposals, app.approvals, app.verification_results, app.console_requests,
                 app.job_recoveries, app.integration_revisions
            LIMIT 0
        """)
        seed = conn.execute(
            "SELECT fixture, required_api_version FROM app.integrations WHERE integration_ref = %s",
            (connection.investigation_integration_ref,),
        ).fetchone()
        if (connection.investigation_integration_ref != "lab-demo" or seed is None
                or seed["fixture"] != "events"
                or connection.investigation_required_api_version not in (None, seed["required_api_version"])):
            raise ExecutionError("SEED_UNAVAILABLE")


def local_mcp_ready(connection: InvestigationConnectionSettings) -> None:
    async def check() -> None:
        async with asyncio.timeout(3), open_mcp_session(
            connection.mcp_server_url, 3, connection.mcp_service_credential,
        ) as session:
            binding = investigation_binding(await discover_tools(session, INVESTIGATION_TOOLS))
            if (
                binding.integration_ref != connection.investigation_integration_ref
                or binding.fixture != "events"
                or binding.corpus_snapshot_id != connection.corpus_snapshot_id
            ):
                raise ExecutionError("SCOPE_MISMATCH")

    asyncio.run(check())


def create_app(
    settings: OperatorAuthSettings,
    connection: InvestigationConnectionSettings,
    *,
    static_dir: Path | None = None,
    artifact_storage: ArtifactObjectStore | None = None,
) -> FastAPI:
    credential = connection.mcp_service_credential
    operators = (settings.app_operator_credential, settings.app_secondary_operator_credential)
    if credential in operators:
        raise ExecutionError("OPERATOR_MCP_CREDENTIAL_CONFLICT")
    secrets = tuple(secret.get_secret_value() for secret in (
        *operators, credential, settings.app_operator_bearer_token, settings.mcp_local_token, settings.mcp_secondary_token,
    ) if secret is not None and secret.get_secret_value())

    app = FastAPI(title="Local investigation console", docs_url=None, redoc_url=None)
    bearer = HTTPBearer(auto_error=False)

    def operator_credential(
        supplied: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> SecretStr:
        if supplied is not None and supplied.credentials.isascii():
            return SecretStr(supplied.credentials)
        raise HTTPException(401, "NOT_AUTHORIZED", headers={"WWW-Authenticate": "Bearer"})

    def operator(token: Annotated[SecretStr, Depends(operator_credential)]) -> OperatorPrincipal:
        try:
            return authenticate_operator(token, settings)
        except ExecutionError:
            raise HTTPException(401, "NOT_AUTHORIZED", headers={"WWW-Authenticate": "Bearer"}) from None

    @app.middleware("http")
    async def prevent_caching(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, _error: RequestValidationError) -> JSONResponse:
        return JSONResponse({"detail": "INVALID_REQUEST"}, status_code=422)

    @app.exception_handler(ExecutionError)
    async def service_error(_request: Request, error: ExecutionError) -> JSONResponse:
        return JSONResponse({"detail": error.code}, status_code=ERROR_STATUSES.get(error.code, 409))

    @app.get("/health/live")
    def live() -> dict[str, str]:
        return {"status": "alive"}

    @app.get("/health/ready")
    def ready() -> JSONResponse:
        checks = {}
        try:
            local_database_ready(settings, connection)
        except ExecutionError:
            checks["database"] = "failed"
        else:
            checks["database"] = "passed"
        try:
            local_mcp_ready(connection)
        except Exception:
            checks["mcp"] = "failed"
        else:
            checks["mcp"] = "passed"
        ready_now = all(check == "passed" for check in checks.values())
        return JSONResponse(
            {"status": "ready" if ready_now else "unready", "checks": checks},
            status_code=200 if ready_now else 503,
        )

    @app.post("/api/runs", status_code=202)
    def start(
        body: StartRun, key: RequestKey, response: Response, principal: Annotated[OperatorPrincipal, Depends(operator)],
    ) -> dict[str, Any]:
        integration_ref = body.integration_ref or connection.investigation_integration_ref
        if integration_ref != connection.investigation_integration_ref:
            raise ExecutionError("UNSUPPORTED_DEMO_INTEGRATION")
        expected_event = (
            body.expected_event if "expected_event" in body.model_fields_set else connection.investigation_expected_event
        )
        requested = connection.model_copy(update={"investigation_expected_event": expected_event})

        def enqueue(conn):
            run_ref = enqueue_investigation(body.symptom, requested, settings, principal, request_connection=conn)
            return {"run_ref": run_ref, "thread_id": run_ref, "status": "queued", "reused": False}

        result = submit_once(settings, principal, key, "start", {
            "symptom": body.symptom, "integration_ref": integration_ref, "expected_event": expected_event,
        }, enqueue)
        response.headers["Location"] = f"/api/runs/{result['run_ref']}"
        return result

    @app.get("/api/runs/{run_ref}")
    def status(run_ref: Reference, principal: Annotated[OperatorPrincipal, Depends(operator)]) -> dict[str, Any]:
        with read_queued_run(run_ref, settings, principal) as (conn, run):
            report = published_report(run)
            review, sequences = proposal_view_with_sequences(conn, run, report, principal)
            current = run_status(conn, run)
            question = report.clarification if report is not None and current == "clarification_required" else None
            return {
                "run_ref": run_ref, "status": current, "integration_ref": run["integration_ref"],
                "agent_backend": run.get("agent_backend"), "model_id": decision_model_id(run),
                "symptom": run["goal"],
                "terminal_reason": run["terminal_reason"], "summary": run["summary"],
                "budget": {name: run["budget"][name] for name in BUDGET_FIELDS},
                "usage": recorded_usage(run, report), "remaining_active_seconds": run["remaining_active_seconds"],
                "clarification": {"question_id": run["question_id"], **question.model_dump()} if question else None,
                "proposal": review,
                "operation_sequences": sequences,
                "artifacts": [artifact for artifact, _ in saved_artifacts(report, review).values()],
                "export": export_summary(conn, run),
            }

    @app.get("/api/runs/{run_ref}/events")
    def events(
        run_ref: Reference, principal: Annotated[OperatorPrincipal, Depends(operator)],
        after: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=100)] = 25,
    ) -> dict[str, Any]:
        with read_queued_run(run_ref, settings, principal) as (conn, run):
            report = published_report(run)
            trace = report.action_trace if report is not None else []
            page = trace[after:after + limit]
            return {
                "status": run_status(conn, run),
                "events": [{"sequence": index, **entry.model_dump(exclude_none=True)}
                           for index, entry in enumerate(page, after + 1)],
                "next_after": after + len(page),
                "has_more": after + len(page) < len(trace),
            }

    @app.post("/api/runs/{run_ref}/answers", status_code=202)
    def answer(
        run_ref: Reference, body: Answer, key: RequestKey, principal: Annotated[OperatorPrincipal, Depends(operator)],
    ) -> dict[str, Any]:
        def submit(conn):
            result = submit_clarification(run_ref, body.question_id, body.event, settings, principal,
                                          request_connection=conn)
            return result | {"job_id": str(result["job_id"])}

        return submit_once(settings, principal, key, "answer", body.model_dump(), submit, run_ref=run_ref)

    @app.post("/api/runs/{run_ref}/approvals", status_code=202)
    def approval(
        run_ref: Reference, body: Approval, key: RequestKey, principal: Annotated[OperatorPrincipal, Depends(operator)],
        token: Annotated[SecretStr, Depends(operator_credential)],
    ) -> dict[str, Any]:
        def submit(conn):
            result = record_proposal_decision(
                body.proposal_ref, body.decision, proposal_revision=body.proposal_revision, credential=token,
                settings=settings, reason=scrub_text(body.reason, secrets) if body.reason else None,
                expected_run_ref=run_ref, request_connection=conn,
            )
            return {"run_ref": run_ref, **result.model_dump(mode="json", exclude_none=True)}

        return submit_once(settings, principal, key, "approval", body.model_dump(), submit, run_ref=run_ref)

    @app.get("/api/runs/{run_ref}/report")
    def report(run_ref: Reference, principal: Annotated[OperatorPrincipal, Depends(operator)]) -> dict[str, Any]:
        with read_queued_run(run_ref, settings, principal) as (conn, run):
            report_payload, _ = build_run_report_view(conn, run, principal)
            return report_payload

    @app.get("/api/runs/{run_ref}/export")
    def run_export(run_ref: Reference, principal: Annotated[OperatorPrincipal, Depends(operator)]) -> dict[str, Any]:
        return read_run_export_report(settings, run_ref, principal, store=artifact_storage)

    @app.get("/api/runs/{run_ref}/export/evidence/{reference}")
    def run_export_evidence(
        run_ref: Reference,
        reference: Reference,
        principal: Annotated[OperatorPrincipal, Depends(operator)],
    ) -> dict[str, Any]:
        return read_run_export_evidence(settings, run_ref, reference, principal, store=artifact_storage)

    @app.get("/api/evidence/{artifact_id}")
    def evidence(artifact_id: Reference, principal: Annotated[OperatorPrincipal, Depends(operator)]) -> dict[str, Any]:
        run_ref, _, reference = artifact_id.partition(":")
        if not run_ref or not reference:
            raise ExecutionError("NOT_FOUND")
        with read_queued_run(run_ref, settings, principal) as (conn, run):
            stored = published_report(run)
            review = proposal_view(conn, run, stored, principal)
            artifact, data = find_artifact(stored, review, reference)
            return {"artifact": artifact, "data": data}

    web_root = resolve_web_dist_dir(static_dir, settings).resolve()
    index_html = web_root / "index.html"
    if web_root.is_dir() and index_html.is_file():
        @app.get("/", include_in_schema=False)
        def ui_index() -> FileResponse:
            return FileResponse(index_html)

        @app.get("/{asset_path:path}", include_in_schema=False)
        def ui_static(asset_path: str) -> FileResponse:
            parts = Path(asset_path).parts
            if (
                asset_path == "api" or asset_path.startswith("api/")
                or asset_path == "health" or asset_path.startswith("health/")
                or any(part in (".", "..") or part.startswith(".") for part in parts)
            ):
                raise HTTPException(404, "NOT_FOUND")
            candidate = (web_root / asset_path).resolve()
            if not candidate.is_relative_to(web_root):
                raise HTTPException(404, "NOT_FOUND")
            if candidate.is_file():
                return FileResponse(candidate)
            if asset_path == "assets" or asset_path.startswith("assets/"):
                raise HTTPException(404, "NOT_FOUND")
            return FileResponse(index_html)

    return app


def serve_local_api(port: int | None = None) -> int:
    from uvicorn import Server

    from api_debugger.mcp_transport import server_config

    try:
        settings = APIServerSettings.from_environment()
        connection = InvestigationConnectionSettings.from_environment()
        app = create_app(settings, connection)
    except ValidationError as error:
        print(json.dumps({"status": "failed", "error": "invalid_configuration", "fields": safe_validation_errors(error)}))
        return 1
    except SettingsError:
        print(json.dumps({
            "status": "failed",
            "error": "invalid_configuration",
            "fields": [{"field": "$", "type": "settings_error"}],
        }))
        return 1
    except ExecutionError as error:
        print(json.dumps({"status": "failed", "error": error.code}))
        return 1
    target_port = settings.api_port if port is None else port
    Server(server_config(app, host=settings.api_bind_host, port=target_port, standalone=True)).run()
    return 0
