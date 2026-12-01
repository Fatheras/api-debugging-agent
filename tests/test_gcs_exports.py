"""Offline tests for ARTIFACT_BACKEND=gcs export, retry, integrity, and API readback."""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
import json
import os
import socket
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from google.oauth2.credentials import Credentials
import httpx
import pytest
from pydantic import SecretStr

from api_debugger import artifact_storage, cli, console_api, investigation_worker, run_exports
from api_debugger.artifact_storage import (
    ArtifactAlreadyExistsError,
    ArtifactNotFoundError,
    ArtifactStorageError,
    HttpGCSArtifactClient,
    canonical_json_bytes,
    evidence_object_key,
    report_object_key,
)
from api_debugger.config import CommonSettings, InvestigationConnectionSettings, OperatorAuthSettings
from api_debugger.console_api import create_app
from api_debugger.durable_execution import ApplyOutcome, OperatorPrincipal
from api_debugger.investigation import (
    Counters,
    DocumentCitation,
    Evidence,
    EvidenceReceipt,
    InvestigationReport,
    RunContext,
    TraceEntry,
)
from api_debugger.investigation_trial import (
    AppliedChange,
    Proposal,
    RunChecks,
    TrialResult,
)
from api_debugger.lab.cases import compute_revision, config_fingerprint, load_saved_integration
from api_debugger.preflight import run_preflight
from api_debugger.run_exports import publish_run_export, retry_failed_exports

pytestmark = pytest.mark.offline

PRIMARY_OP_TOKEN = "primary-operator-token-24chars"
CANARY_SECRET = "CANARY_EXPORT_SECRET_TOKEN"
SECONDARY_OP_TOKEN = CANARY_SECRET
MCP_TOKEN = "local-mcp-service-token-24chars"
DB_URL = "postgresql://checkpoint:DB_CANARY_PASSWORD@127.0.0.1:55432/checkpoint_probe"
SNAPSHOT = "a" * 64
BUCKET = "phase8-artifacts-bucket"


@pytest.fixture(autouse=True)
def isolated_offline_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith((
            "APP_", "ARTIFACT_", "DATABASE_", "OPERATOR_", "MCP_",
            "POSTGRES_", "LANGGRAPH_", "AGENT_", "GOOGLE_", "MAX_", "PROBE_",
            "CHECKPOINT_", "CORPUS_", "INVESTIGATION_",
        )):
            monkeypatch.delenv(key, raising=False)

    orig_socket = socket.socket

    def guarded_socket(family=-1, *args, **kwargs):
        if family not in (socket.AF_UNIX, getattr(socket, "AF_UNSPEC", 0)):
            raise AssertionError("offline test attempted INET socket")
        return orig_socket(family, *args, **kwargs)

    def forbidden(*args, **kwargs):
        raise AssertionError("offline test attempted networking")

    monkeypatch.setattr(socket, "socket", guarded_socket)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)


class InMemoryGCSStore:
    """In-memory GCS object store implementing create-only ifGenerationMatch=0 semantics."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.create_calls: list[tuple[str, str, int]] = []
        self.download_calls: list[tuple[str, str]] = []
        self.fail_on_key_substring: str | None = None
        self.drop_response_once_for_key: str | None = None

    def create_object(
        self,
        bucket: str,
        object_key: str,
        data: bytes,
        *,
        content_type: str = "application/json",
    ) -> None:
        assert content_type == "application/json"
        self.create_calls.append((bucket, object_key, len(data)))
        if self.fail_on_key_substring and self.fail_on_key_substring in object_key:
            raise ArtifactStorageError("EXPORT_STORAGE_UNAVAILABLE")
        key = (bucket, object_key)
        if key in self.objects:
            raise ArtifactAlreadyExistsError()
        if self.drop_response_once_for_key == object_key:
            self.objects[key] = data
            self.drop_response_once_for_key = None
            raise ArtifactStorageError("EXPORT_STORAGE_UNAVAILABLE")
        self.objects[key] = data

    def download_object(self, bucket: str, object_key: str) -> bytes:
        self.download_calls.append((bucket, object_key))
        key = (bucket, object_key)
        if key not in self.objects:
            raise ArtifactNotFoundError()
        return self.objects[key]


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]] | None = None, rowcount: int = 1) -> None:
        self._rows = rows or []
        self.rowcount = rowcount

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)


class InMemoryExecutionDB:
    """Minimal PostgreSQL cursor/connection simulator for offline export & API tests."""

    def __init__(self) -> None:
        saved = load_saved_integration("lab-demo", "events")
        self.integration: dict[str, Any] = {
            "integration_ref": "lab-demo",
            "authorized_scope": "primary",
            "fixture": "events",
            "fixture_version": saved.fixture_version,
            "seed": saved.seed,
            "required_api_version": "v1",
            "expected_event": "customer.updated",
            "config": saved.config.model_copy(update={"event_type": "customer.updated"}).model_dump(mode="json"),
            "config_seq": 2,
            "config_revision": compute_revision(
                "lab-demo", saved.fixture_version, saved.seed,
                saved.config.model_copy(update={"event_type": "customer.updated"}), seq=2,
            ),
        }
        self.runs: dict[str, dict[str, Any]] = {}
        self.threads: dict[str, dict[str, Any]] = {}
        self.proposals: dict[tuple[str, int], dict[str, Any]] = {}
        self.approvals: dict[tuple[str, int], dict[str, Any]] = {}
        self.operations: dict[str, dict[str, Any]] = {}
        self.verifications: dict[str, dict[str, Any]] = {}
        self.jobs: list[dict[str, Any]] = []
        self.exports: dict[tuple[str, int], dict[str, Any]] = {}

    @contextmanager
    def connection(self) -> Iterator["_FakeConn"]:
        yield _FakeConn(self)

    def seed_completed_run(self, run_ref: str = "run-gcs-1", *, scope: str = "primary") -> ApplyOutcome:
        saved = load_saved_integration("lab-demo", "events")
        baseline_rev = saved.revision
        candidate_cfg = saved.config.model_copy(update={"event_type": "customer.updated"})
        candidate_fp = config_fingerprint(candidate_cfg.model_dump(mode="json"))
        resolved_rev = compute_revision("lab-demo", saved.fixture_version, saved.seed, candidate_cfg, seq=2)
        op_id = "op-gcs-1"
        prop_ref = "prop-gcs-1"
        verify_ref = "verify-gcs-1"
        trial_ref = "trial-gcs-1"

        checks_ok = RunChecks(
            completed=True, customer_count=1, expected_customers=1, complete=True, unique=True,
            record_values=True, response_shape=True, request_sequence=True,
            event_delivered=True, event_consumed=True, received_topics=("customer.updated",),
            http_responses=6,
        )
        trial = TrialResult(
            trial_ref=trial_ref,
            proposal_ref=prop_ref,
            candidate_fingerprint=candidate_fp,
            outcome="passed",
            baseline=checks_ok.model_copy(update={"event_consumed": False}),
            candidate=checks_ok,
            healthy_regression=checks_ok,
            repeat_baseline=None,
            reproduced=True,
            http_attempts=18,
            baseline_reused=False,
        )
        proposal = Proposal(
            proposal_ref=prop_ref,
            proposal_revision=1,
            run_ref=run_ref,
            integration_ref="lab-demo",
            corpus_snapshot_id=SNAPSHOT,
            baseline_revision=baseline_rev,
            fixture_version=saved.fixture_version,
            candidate_fingerprint=candidate_fp,
            diff=(AppliedChange(path="/event_type", before="customer.created", after="customer.updated"),),
            explanation=f"Change event_type to customer.updated ({CANARY_SECRET})",
            evidence_refs=("lab-demo:delivery:1",),
            expected_effect="Deliveries trigger customer.updated import",
        )
        receipt = EvidenceReceipt(
            tool="inspect_event_delivery",
            trace_index=0,
            observation={
                "status": "ok",
                "evidence_refs": ["lab-demo:delivery:1"],
                "data": {"subscription": {"event_type": "customer.created"}, "note": PRIMARY_OP_TOKEN},
            },
            first_model_attempt=2,
        )
        citation = DocumentCitation(
            chunk_id=SNAPSHOT,
            snapshot_id=SNAPSHOT,
            api_version="v1",
            source_path="docs/events.md",
            source_revision="v1",
            section_anchor="delivery",
        )
        delivery_evidence = Evidence(
            evidence_ref="lab-demo:delivery:1",
            observed_via="inspect_event_delivery",
        )
        doc_evidence = Evidence(
            evidence_ref=SNAPSHOT,
            observed_via="search_docs",
            document=citation,
        )
        report = InvestigationReport(
            context=RunContext(
                integration_ref="lab-demo",
                corpus_snapshot_id=SNAPSHOT,
                model_id="gemini-3.8-flash",
                agent_backend="live",
                run_ref=run_ref,
                fixture="events",
                baseline_revision=baseline_rev,
                required_api_version="v1",
                expected_event="customer.updated",
            ),
            status="candidate_ready_for_review",
            terminal_reason="candidate_ready",
            summary=f"Resolved with token {MCP_TOKEN} and {CANARY_SECRET}",
            citations=[delivery_evidence, doc_evidence],
            proposals=[proposal],
            trials=[trial],
            action_trace=[TraceEntry(action="inspect_event_delivery", outcome="passed")],
            evidence_received=[receipt],
            counters=Counters(model_attempts=4, mcp_attempts=3, tokens_charged=1200),
        )
        now = datetime.now(UTC)
        self.runs[run_ref] = {
            "run_ref": run_ref,
            "integration_ref": "lab-demo",
            "authorized_scope": scope,
            "corpus_snapshot_id": SNAPSHOT,
            "model_id": "gemini-3.8-flash",
            "agent_backend": "live",
            "fixture": "events",
            "baseline_revision": baseline_rev,
            "required_api_version": "v1",
            "expected_event": "customer.updated",
            "status": "resolved_verified",
            "terminal_reason": "resolved_verified",
            "summary": f"Verified fix (scrub {CANARY_SECRET})",
            "diagnosis_explanation": "Subscription updated",
            "report": report.model_dump(mode="json"),
            "resolved_revision": resolved_rev,
            "report_version": 2,
            "updated_at": now,
        }
        self.threads[run_ref] = {
            "run_ref": run_ref,
            "goal": "Investigate webhook sync",
            "budget": {
                "agent_model_id": "gemini-3.8-flash",
                "agent_model_api_version": "v1",
                "google_cloud_project": "demo-project",
                "google_cloud_location": "global",
                "langgraph_strict_msgpack": "true",
                "max_model_turns": 15,
                "max_tool_calls": 25,
                "max_trials": 3,
                "max_lab_http_requests": 100,
                "max_run_tokens": 300000,
                "max_model_output_tokens": 4096,
                "max_attempts_per_request": 3,
                "max_active_seconds": 300.0,
                "max_estimated_run_cost": "0.30",
                "probe_request_timeout_seconds": 30.0,
                "probe_input_token_allowance": 45000,
                "probe_input_usd_per_million": "0.75",
                "probe_output_usd_per_million": "3.75",
                "probe_pricing_revision": "vertex-gemini-3.8-flash-global-2026-11-29",
            },
            "remaining_active_seconds": 250.0,
            "question_id": None,
            "reservations": None,
        }
        self.proposals[(prop_ref, 1)] = {
            "proposal_ref": prop_ref,
            "proposal_revision": 1,
            "run_ref": run_ref,
            "integration_ref": "lab-demo",
            "authorized_scope": scope,
            "corpus_snapshot_id": SNAPSHOT,
            "baseline_revision": baseline_rev,
            "fixture_version": saved.fixture_version,
            "candidate_fingerprint": candidate_fp,
            "candidate_config": candidate_cfg.model_dump(mode="json"),
            "diff": [{"path": "/event_type", "before": "customer.created", "after": "customer.updated"}],
            "evidence_refs": ["lab-demo:delivery:1"],
            "citations": [delivery_evidence.model_dump(mode="json"), doc_evidence.model_dump(mode="json")],
            "trial_ref": trial_ref,
            "trial_result": trial.model_dump(mode="json"),
            "explanation": f"Change event_type ({CANARY_SECRET})",
            "expected_effect": "Deliveries trigger customer.updated",
            "proposal_fingerprint": "f" * 64,
            "status": "verified",
            "created_at": now,
            "updated_at": now,
        }
        self.approvals[(prop_ref, 1)] = {
            "approval_ref": "approval-gcs-1",
            "proposal_ref": prop_ref,
            "proposal_revision": 1,
            "proposal_fingerprint": "f" * 64,
            "candidate_fingerprint": candidate_fp,
            "baseline_revision": baseline_rev,
            "integration_ref": "lab-demo",
            "authorized_scope": scope,
            "decision": "approved",
            "operator_id": "op-alice",
            "reason": None,
            "decided_at": now,
        }
        outcome = ApplyOutcome(
            status="resolved_verified",
            operation_id=op_id,
            operation_status="verified_resolved",
            proposal_ref=prop_ref,
            proposal_revision=1,
            proposal_fingerprint="f" * 64,
            run_ref=run_ref,
            integration_ref="lab-demo",
            authorized_scope=scope,
            baseline_revision=baseline_rev,
            candidate_fingerprint=candidate_fp,
            replayed=False,
            applied_now=True,
            verified_now=True,
            verified_revision=resolved_rev,
            restore_outcome="not_needed",
            verification_ref=verify_ref,
            http_attempts=12,
            checks={"saved": checks_ok.model_dump(mode="json"), "healthy_regression": checks_ok.model_dump(mode="json")},
        )
        self.operations[op_id] = {
            "operation_id": op_id,
            "run_ref": run_ref,
            "proposal_ref": prop_ref,
            "proposal_revision": 1,
            "status": "verified_resolved",
            "error_code": None,
            "previous_revision": baseline_rev,
            "applied_revision": resolved_rev,
            "restored_revision": None,
            "restore_status": "not_needed",
            "applied_at": now,
            "completed_at": now,
            "verification_deadline": now,
            "verification_http_limit": 100,
            "verification_requests": 12,
            "final_result": outcome.model_dump(mode="json"),
            "created_at": now,
        }
        self.verifications[verify_ref] = {
            "verification_ref": verify_ref,
            "operation_id": op_id,
            "run_ref": run_ref,
            "proposal_ref": prop_ref,
            "proposal_revision": 1,
            "verified_revision": resolved_rev,
            "fixture_version": saved.fixture_version,
            "passed": True,
            "checks": outcome.checks,
            "http_attempts": 12,
            "restore_outcome": "not_needed",
            "restored_revision": None,
            "verified_at": now,
        }
        self.jobs = [{
            "job_id": uuid4(),
            "run_ref": run_ref,
            "kind": "review",
            "status": "completed",
            "approval_ref": "approval-gcs-1",
            "worker_id": uuid4(),
            "worker_pid": 1,
            "claim_id": uuid4(),
            "claimed_at": now,
            "operation_id": op_id,
            "recovery_error": None,
            "queued_at": now,
        }]
        return outcome


class _FakeConn:
    def __init__(self, db: InMemoryExecutionDB) -> None:
        self._db = db

    @contextmanager
    def transaction(self) -> Iterator[None]:
        yield

    def execute(self, sql_text: str, params: Any = ()) -> _FakeResult:
        q = " ".join(sql_text.split())
        if q.startswith(("SET TRANSACTION", "SET default_transaction", "SET statement_timeout")):
            return _FakeResult()
        if "FROM app.runs r JOIN app.investigation_threads t USING (run_ref)" in q:
            run_ref = params[0]
            if run_ref not in self._db.runs:
                return _FakeResult([])
            return _FakeResult([self._db.runs[run_ref] | self._db.threads[run_ref]])
        if q.startswith("SELECT * FROM app.proposals WHERE proposal_ref"):
            row = self._db.proposals.get((params[0], params[1]))
            return _FakeResult([row] if row else [])
        if q.startswith("SELECT * FROM app.integrations WHERE integration_ref"):
            return _FakeResult([self._db.integration] if params[0] == "lab-demo" else [])
        if q.startswith("SELECT * FROM app.approvals WHERE proposal_ref"):
            row = self._db.approvals.get((params[0], params[1]))
            return _FakeResult([row] if row else [])
        if "FROM app.approvals a JOIN app.proposals p" in q:
            for appr in self._db.approvals.values():
                if appr["approval_ref"] == params[0]:
                    return _FakeResult([appr])
            return _FakeResult([])
        if q.startswith("SELECT * FROM app.operations WHERE proposal_ref"):
            rows = [
                op for op in self._db.operations.values()
                if op["proposal_ref"] == params[0] and op["proposal_revision"] == params[1]
            ]
            return _FakeResult(rows)
        if q.startswith("SELECT * FROM app.verification_results WHERE operation_id"):
            rows = [v for v in self._db.verifications.values() if v["operation_id"] == params[0]]
            return _FakeResult(rows)
        if q.startswith("SELECT 1 FROM app.jobs WHERE run_ref"):
            return _FakeResult([])
        if "FROM app.jobs WHERE run_ref" in q:
            rows = [j for j in self._db.jobs if j["run_ref"] == params[0]]
            return _FakeResult(rows)
        if "FROM app.operations o JOIN app.jobs j" in q:
            rows = [
                {"final_result": self._db.operations[j["operation_id"]]["final_result"]}
                for j in self._db.jobs
                if j["run_ref"] == params[0] and j.get("operation_id") in self._db.operations
            ]
            return _FakeResult(rows)
        if "FROM app.job_recoveries" in q:
            return _FakeResult([])
        if q.startswith("UPDATE app.runs SET status = %s, resolved_revision = %s"):
            run_ref = params[2]
            self._db.runs[run_ref]["status"] = params[0]
            self._db.runs[run_ref]["resolved_revision"] = params[1]
            return _FakeResult(rowcount=1)
        if q.startswith("SELECT bucket, report_object_key, report_sha256 FROM app.run_exports"):
            row = self._db.exports.get((params[0], int(params[1])))
            return _FakeResult([row] if row else [])
        if "FROM app.run_exports" in q and q.startswith("SELECT"):
            row = self._db.exports.get((params[0], int(params[1])))
            return _FakeResult([row] if row else [])
        if q.startswith("INSERT INTO app.run_exports"):
            run_ref, version, bucket, report_key, report_sha, evidence_json = params
            ev_obj = evidence_json.obj if hasattr(evidence_json, "obj") else evidence_json
            key = (run_ref, int(version))
            now = datetime.now(UTC)
            existing = self._db.exports.get(key)
            attempts = (existing["attempts"] + 1) if existing else 1
            self._db.exports[key] = {
                "run_ref": run_ref,
                "report_version": int(version),
                "backend": "gcs",
                "bucket": bucket,
                "report_object_key": report_key,
                "report_sha256": report_sha,
                "evidence_objects": ev_obj,
                "status": "pending",
                "last_error": None,
                "attempts": attempts,
                "created_at": existing["created_at"] if existing else now,
                "updated_at": now,
                "completed_at": None,
            }
            return _FakeResult(rowcount=1)
        if q.startswith("UPDATE app.run_exports SET status = 'failed'"):
            err_code, run_ref, version = params
            row = self._db.exports[(run_ref, int(version))]
            row["status"] = "failed"
            row["last_error"] = err_code
            row["completed_at"] = None
            row["updated_at"] = datetime.now(UTC)
            return _FakeResult(rowcount=1)
        if q.startswith("UPDATE app.run_exports SET status = 'completed'"):
            run_ref, version = params
            row = self._db.exports[(run_ref, int(version))]
            now = datetime.now(UTC)
            row["status"] = "completed"
            row["last_error"] = None
            row["completed_at"] = now
            row["updated_at"] = now
            return _FakeResult([{"attempts": row["attempts"], "completed_at": now}], rowcount=1)
        if "FROM app.runs r LEFT JOIN app.run_exports e" in q:
            terminal_statuses, scopes, limit = params
            matched = []
            for run in self._db.runs.values():
                if run["status"] in terminal_statuses and run["authorized_scope"] in scopes:
                    exp = self._db.exports.get((run["run_ref"], run["report_version"]))
                    if exp is None or exp["status"] in ("pending", "failed"):
                        matched.append({"run_ref": run["run_ref"]})
            return _FakeResult(matched[: int(limit)])
        raise AssertionError(f"Unhandled SQL in offline fake DB: {q}")


def _settings(*, bucket: str = BUCKET) -> OperatorAuthSettings:
    return OperatorAuthSettings(
        database_url=SecretStr(DB_URL),
        app_operator_credential=SecretStr(PRIMARY_OP_TOKEN),
        app_operator_id="op-alice",
        app_operator_scopes=("primary",),
        app_secondary_operator_credential=SecretStr(SECONDARY_OP_TOKEN),
        app_secondary_operator_id="op-bob",
        app_secondary_operator_scopes=("secondary",),
        mcp_service_credential=SecretStr(MCP_TOKEN),
        artifact_backend="gcs",
        artifact_bucket=bucket,
    )


def _patch_fake_db(monkeypatch, db: InMemoryExecutionDB) -> None:
    @contextmanager
    def fake_exec_conn(*_args, **_kwargs):
        with db.connection() as conn:
            yield conn

    monkeypatch.setattr(run_exports, "execution_connection", fake_exec_conn)
    monkeypatch.setattr(investigation_worker, "execution_connection", fake_exec_conn)
    monkeypatch.setattr(console_api, "execution_connection", fake_exec_conn)


def _wire_worker_for_review_job(monkeypatch, db: InMemoryExecutionDB, outcome: ApplyOutcome) -> list[str]:
    run_ref = next(iter(db.runs))
    job = db.jobs[0] | {"status": "claimed"}
    apply_calls: list[str] = []

    monkeypatch.setattr(
        investigation_worker,
        "validate_worker_runtime",
        lambda settings, _cred: (
            OperatorPrincipal(operator_id="op-alice", allowed_scopes=("primary",)),
            SimpleNamespace(
                database_url=settings.database_url,
                postgres_trusted_hosts=settings.postgres_trusted_hosts,
                app_operator_credential=settings.app_operator_credential,
                app_operator_bearer_token=settings.app_operator_bearer_token,
                app_secondary_operator_credential=settings.app_secondary_operator_credential,
                mcp_service_credential=settings.mcp_service_credential,
                mcp_local_token=settings.mcp_local_token,
                mcp_secondary_token=settings.mcp_secondary_token,
                artifact_backend=settings.artifact_backend,
                artifact_bucket=settings.artifact_bucket,
                agent_mode="live",
                live_settings=SimpleNamespace(
                    agent_model_id="gemini-3.8-flash",
                    agent_model_api_version="v1",
                    google_cloud_project="demo-project",
                    google_cloud_location="global",
                ),
            ),
        ),
    )

    @contextmanager
    def fake_slot(_conn):
        yield True

    monkeypatch.setattr(investigation_worker, "local_worker_slot", fake_slot)
    monkeypatch.setattr(investigation_worker, "claim_job", lambda *_args, **_kwargs: job)
    monkeypatch.setattr(investigation_worker, "complete_job", lambda *_args, **_kwargs: None)

    def fake_apply(*_args, **_kwargs):
        apply_calls.append(run_ref)
        return outcome

    async def fake_invoke(*_args, execute=None, **_kwargs):
        assert execute is not None
        res = execute()
        report = InvestigationReport.model_validate(db.runs[run_ref]["report"])
        return report, None, res

    monkeypatch.setattr(investigation_worker, "apply_approved_proposal", fake_apply)
    monkeypatch.setattr(investigation_worker, "_invoke_investigation", fake_invoke)
    return apply_calls


def test_gcs_settings_preflight_and_http_protocol_semantics(monkeypatch, capsys):
    assert CommonSettings(artifact_backend="gcs", artifact_bucket=BUCKET).artifact_bucket == BUCKET
    for bad_bucket in ("", "UPPERCASE", "bad/slash", "has..dots", "gs://my-bucket", "ab"):
        with pytest.raises(ValueError):
            CommonSettings(artifact_backend="gcs", artifact_bucket=bad_bucket)

    monkeypatch.setenv("ARTIFACT_BACKEND", "gcs")
    monkeypatch.setenv("ARTIFACT_BUCKET", BUCKET)
    report, code = run_preflight("lab", "deterministic", check_dependencies=False)
    assert code == 0
    checks = {c["check"]: c for c in report["checks"]}
    assert checks["artifact_presence"]["status"] == "not_run"
    assert checks["artifact_presence"]["scope"] == "gcs_configuration"

    # Exercise real HttpGCSArtifactClient create-only (ifGenerationMatch=0) and 412/403 mapping without sockets.
    seen_requests: list[tuple[str, str, dict[str, str]]] = []
    objects: dict[str, bytes] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((request.method, str(request.url), dict(request.headers)))
        if request.method == "POST":
            name = request.url.params["name"]
            assert request.url.params["uploadType"] == "media"
            assert request.url.params["ifGenerationMatch"] == "0"
            if name in objects:
                return httpx.Response(412, json={"error": {"code": 412, "message": "Precondition Failed"}})
            objects[name] = request.content
            return httpx.Response(200, json={"name": name, "generation": "1"})
        if request.method == "GET":
            assert request.url.params.get("alt") == "media"
            return httpx.Response(200, content=objects["runs/run-1/v1/report.json"])
        return httpx.Response(403, text="SECRET_TOKEN_LEAK")

    client = HttpGCSArtifactClient(
        credentials=Credentials(token="adc-mock-token"),
        transport=httpx.MockTransport(handler),
    )
    payload = canonical_json_bytes({"status": "resolved_verified"})
    client.create_object(BUCKET, "runs/run-1/v1/report.json", payload)
    with pytest.raises(artifact_storage.ArtifactAlreadyExistsError):
        client.create_object(BUCKET, "runs/run-1/v1/report.json", payload)
    assert client.download_object(BUCKET, "runs/run-1/v1/report.json") == payload

    denied_client = HttpGCSArtifactClient(
        credentials=Credentials(token="adc-mock-token"),
        transport=httpx.MockTransport(lambda req: httpx.Response(403, text="SECRET_URL_TOKEN_LEAK")),
    )
    with pytest.raises(ArtifactStorageError) as err:
        denied_client.download_object(BUCKET, "runs/run-1/v1/report.json")
    assert err.value.code == "EXPORT_ACCESS_DENIED"
    assert "SECRET_URL_TOKEN_LEAK" not in str(err.value)


def test_successful_export_sanitization_and_authorized_api_readback(monkeypatch):
    db = InMemoryExecutionDB()
    outcome = db.seed_completed_run("run-gcs-success", scope="primary")
    _patch_fake_db(monkeypatch, db)
    apply_calls = _wire_worker_for_review_job(monkeypatch, db, outcome)

    store = InMemoryGCSStore()
    settings = _settings()
    result = investigation_worker.run_one_job(settings, SecretStr(PRIMARY_OP_TOKEN), artifact_storage=store)

    assert len(apply_calls) == 1
    assert result["status"] == "resolved_verified"
    assert result["export"]["status"] == "completed"
    report_key = report_object_key("run-gcs-success", 2)
    assert result["export"]["report_object_key"] == report_key

    # Evidence objects upload before report.json; every object uses create-only semantics and scrubs secrets.
    assert store.create_calls[-1][1] == report_key
    assert (BUCKET, report_key) in store.objects
    for (_b, key), raw_bytes in store.objects.items():
        text = raw_bytes.decode("utf-8")
        assert CANARY_SECRET not in text, key
        assert PRIMARY_OP_TOKEN not in text, key
        assert MCP_TOKEN not in text, key
        assert "DB_CANARY_PASSWORD" not in text, key
    exported_report = json.loads(store.objects[(BUCKET, report_key)])
    assert "evidence_received" not in exported_report["investigation"]
    assert len(exported_report["artifacts"]) >= 4

    # Authorized API readback reads from GCS using server-resolved keys and checks scope before GCS access.
    conn_settings = InvestigationConnectionSettings(
        mcp_server_url="http://127.0.0.1:8765/mcp",
        mcp_service_credential=SecretStr(MCP_TOKEN),
        investigation_integration_ref="lab-demo",
        corpus_snapshot_id=SNAPSHOT,
        artifact_backend="gcs",
        artifact_bucket=BUCKET,
    )
    app = create_app(settings, conn_settings, artifact_storage=store)
    primary_headers = {"Authorization": f"Bearer {PRIMARY_OP_TOKEN}"}

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            status_resp = await client.get("/api/runs/run-gcs-success", headers=primary_headers)
            assert status_resp.status_code == 200
            assert status_resp.json()["export"]["status"] == "completed"

            downloads_before = len(store.download_calls)
            export_resp = await client.get("/api/runs/run-gcs-success/export", headers=primary_headers)
            assert export_resp.status_code == 200, export_resp.text
            assert len(store.download_calls) == downloads_before + 1
            body = export_resp.json()
            assert body["bucket"] == BUCKET
            assert body["object_key"] == report_key
            assert body["report"]["status"] == "resolved_verified"
            assert body["report"]["proposal"]["verification"]["verification_ref"] == "verify-gcs-1"

            for artifact in body["report"]["artifacts"]:
                ref = artifact["reference"]
                ev_resp = await client.get(
                    f"/api/runs/run-gcs-success/export/evidence/{ref}",
                    headers=primary_headers,
                )
                assert ev_resp.status_code == 200, (ref, ev_resp.text)
                assert ev_resp.json()["object_key"] == evidence_object_key("run-gcs-success", 2, ref)
                assert ev_resp.json()["artifact"]["reference"] == ref
                assert CANARY_SECRET not in ev_resp.text

            # Corrupted GCS payload fails integrity check.
            store.objects[(BUCKET, report_key)] = b'{"status":"tampered"}'
            tampered = await client.get("/api/runs/run-gcs-success/export", headers=primary_headers)
            assert tampered.status_code == 502
            assert tampered.json()["detail"] == "EXPORT_INTEGRITY_MISMATCH"

    asyncio.run(exercise())


def test_duplicate_upload_and_lost_response_verify_existing_content(monkeypatch):
    db = InMemoryExecutionDB()
    db.seed_completed_run("run-gcs-lost-response", scope="primary")
    _patch_fake_db(monkeypatch, db)

    settings = _settings()
    principal = OperatorPrincipal(operator_id="op-alice", allowed_scopes=("primary",))
    report_key = report_object_key("run-gcs-lost-response", 2)

    store = InMemoryGCSStore()
    store.drop_response_once_for_key = report_key

    first = publish_run_export("run-gcs-lost-response", settings, principal, store=store)
    assert first["status"] == "failed"
    assert first["error"] == "EXPORT_STORAGE_UNAVAILABLE"
    assert db.exports[("run-gcs-lost-response", 2)]["status"] == "failed"
    assert (BUCKET, report_key) in store.objects

    # Retry hits 412 Precondition Failed, downloads existing object, verifies exact byte equality, and completes.
    downloads_before = len(store.download_calls)
    second = publish_run_export("run-gcs-lost-response", settings, principal, store=store)
    assert second["status"] == "completed"
    assert second["verified_existing_objects"] == second["evidence_count"] + 1
    assert second["created_objects"] == 0
    assert len(store.download_calls) == downloads_before + second["evidence_count"] + 1

    # If the existing object content disagrees, retry must refuse to mark export complete.
    store.objects[(BUCKET, report_key)] = b'{"wrong":"payload"}'
    third = publish_run_export("run-gcs-lost-response", settings, principal, store=store)
    assert third["status"] == "failed"
    assert third["error"] == "EXPORT_CONTENT_MISMATCH"
    assert db.exports[("run-gcs-lost-response", 2)]["status"] == "failed"


def test_upload_failure_after_commit_is_retryable_without_reapply(monkeypatch, capsys):
    db = InMemoryExecutionDB()
    outcome = db.seed_completed_run("run-gcs-retry", scope="primary")
    _patch_fake_db(monkeypatch, db)
    apply_calls = _wire_worker_for_review_job(monkeypatch, db, outcome)

    store = InMemoryGCSStore()
    store.fail_on_key_substring = "report.json"
    settings = _settings()

    # Worker commits terminal apply/verification in PostgreSQL, then GCS upload fails cleanly.
    worker_result = investigation_worker.run_one_job(settings, SecretStr(PRIMARY_OP_TOKEN), artifact_storage=store)
    assert len(apply_calls) == 1
    assert worker_result["status"] == "resolved_verified"
    assert worker_result["export"]["status"] == "failed"
    assert db.runs["run-gcs-retry"]["status"] == "resolved_verified"
    assert db.exports[("run-gcs-retry", 2)]["status"] == "failed"

    # Heal GCS and retry directly from saved report via CLI without touching apply/verification.
    store.fail_on_key_substring = None
    monkeypatch.setenv("DATABASE_URL", DB_URL)
    monkeypatch.setenv("APP_OPERATOR_CREDENTIAL", PRIMARY_OP_TOKEN)
    monkeypatch.setenv("APP_SECONDARY_OPERATOR_CREDENTIAL", SECONDARY_OP_TOKEN)
    monkeypatch.setenv("MCP_SERVICE_CREDENTIAL", MCP_TOKEN)
    monkeypatch.setenv("ARTIFACT_BACKEND", "gcs")
    monkeypatch.setenv("ARTIFACT_BUCKET", BUCKET)
    monkeypatch.setattr(run_exports, "HttpGCSArtifactClient", lambda **_kwargs: store)

    assert cli.main(["runs", "export", "--run-ref", "run-gcs-retry"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "completed"
    assert len(apply_calls) == 1
    assert db.exports[("run-gcs-retry", 2)]["status"] == "completed"

    # Verify retry_failed_exports handles newly failed runs too without touching apply_approved_proposal.
    db.exports[("run-gcs-retry", 2)]["status"] = "failed"
    db.exports[("run-gcs-retry", 2)]["completed_at"] = None
    retried = retry_failed_exports(
        settings,
        OperatorPrincipal(operator_id="op-alice", allowed_scopes=("primary",)),
        store=store,
    )
    assert len(retried) == 1 and retried[0]["status"] == "completed"
    assert len(apply_calls) == 1


def test_export_readback_denies_other_scope_before_gcs_access(monkeypatch):
    db = InMemoryExecutionDB()
    db.seed_completed_run("run-primary-only", scope="primary")
    _patch_fake_db(monkeypatch, db)
    store = InMemoryGCSStore()
    settings = _settings()
    principal = OperatorPrincipal(operator_id="op-alice", allowed_scopes=("primary",))
    published = publish_run_export("run-primary-only", settings, principal, store=store)
    assert published["status"] == "completed"

    conn_settings = InvestigationConnectionSettings(
        mcp_server_url="http://127.0.0.1:8765/mcp",
        mcp_service_credential=SecretStr(MCP_TOKEN),
        investigation_integration_ref="lab-demo",
        corpus_snapshot_id=SNAPSHOT,
        artifact_backend="gcs",
        artifact_bucket=BUCKET,
    )
    app = create_app(settings, conn_settings, artifact_storage=store)
    store.download_calls.clear()

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            secondary_headers = {"Authorization": f"Bearer {SECONDARY_OP_TOKEN}"}
            primary_headers = {"Authorization": f"Bearer {PRIMARY_OP_TOKEN}"}

            denied_report = await client.get("/api/runs/run-primary-only/export", headers=secondary_headers)
            assert denied_report.status_code == 403
            assert denied_report.json()["detail"] == "NOT_AUTHORIZED"

            denied_evidence = await client.get(
                "/api/runs/run-primary-only/export/evidence/verify-gcs-1",
                headers=secondary_headers,
            )
            assert denied_evidence.status_code == 403
            assert denied_evidence.json()["detail"] == "NOT_AUTHORIZED"

            assert (await client.get("/api/runs/run-primary-only/export")).status_code == 401
            assert (await client.get(
                "/api/runs/run-primary-only/export",
                headers={"Authorization": f"Bearer {MCP_TOKEN}"},
            )).status_code == 401
            assert (await client.get("/api/runs/missing-run/export", headers=primary_headers)).status_code == 404
            assert (await client.get(
                "/api/runs/run-primary-only/export/evidence/unknown-ref",
                headers=primary_headers,
            )).status_code == 404

            # Crucially, zero GCS download requests occurred across all denied and unknown lookups.
            assert store.download_calls == []

    asyncio.run(exercise())
