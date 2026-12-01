"""Sanitized GCS report/evidence export, idempotent retry, and authorized readback."""

from dataclasses import dataclass
import json
from typing import Any

from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from api_debugger.artifact_storage import (
    GCS_READ_SCOPES,
    GCS_WRITE_SCOPES,
    TERMINAL_RUN_STATUSES,
    ArtifactObjectStore,
    HttpGCSArtifactClient,
    canonical_json_bytes,
    configured_secrets,
    evidence_object_key,
    report_object_key,
    scrub_export_payload,
    sha256_hex,
    upload_idempotent_object,
)
from api_debugger.config import OperatorAuthSettings
from api_debugger.console_views import (
    authorized_run_row,
    build_run_report_view,
    serialize_artifact_payload,
)
from api_debugger.durable_execution import OperatorPrincipal
from api_debugger.execution_database import ExecutionError, execution_connection


@dataclass(frozen=True)
class ExportObject:
    reference: str
    kind: str
    object_key: str
    data: bytes
    sha256: str


@dataclass(frozen=True)
class ExportBundle:
    run_ref: str
    report_version: int
    bucket: str
    report_key: str
    report_bytes: bytes
    report_sha256: str
    evidence: tuple[ExportObject, ...]
    evidence_manifest: dict[str, dict[str, str]]


def build_sanitized_export_bundle(
    conn: Connection[DictRow],
    run_ref: str,
    settings: OperatorAuthSettings,
    principal: OperatorPrincipal,
) -> ExportBundle:
    """Build deterministic, secret-scrubbed report and referenced evidence JSON payloads."""
    if settings.artifact_backend != "gcs" or settings.artifact_bucket is None:
        raise ExecutionError("EXPORT_NOT_CONFIGURED")
    run = authorized_run_row(conn, run_ref, principal)
    if run["status"] not in TERMINAL_RUN_STATUSES:
        raise ExecutionError("RUN_NOT_COMPLETED")
    report_version = int(run.get("report_version") or 1)
    report_payload, artifacts = build_run_report_view(conn, run, principal)
    secrets = configured_secrets(settings)

    clean_report = scrub_export_payload(report_payload, secrets)
    report_bytes = canonical_json_bytes(clean_report)
    report_sha = sha256_hex(report_bytes)
    r_key = report_object_key(run_ref, report_version)

    evidence_items: list[ExportObject] = []
    manifest: dict[str, dict[str, str]] = {}
    for reference, (artifact, data) in artifacts.items():
        clean_evidence = scrub_export_payload(serialize_artifact_payload(artifact, data), secrets)
        ev_bytes = canonical_json_bytes(clean_evidence)
        ev_sha = sha256_hex(ev_bytes)
        ev_key = evidence_object_key(run_ref, report_version, reference)
        evidence_items.append(
            ExportObject(
                reference=reference,
                kind=artifact.kind,
                object_key=ev_key,
                data=ev_bytes,
                sha256=ev_sha,
            )
        )
        manifest[reference] = {
            "artifact_id": artifact.id,
            "kind": artifact.kind,
            "object_key": ev_key,
            "sha256": ev_sha,
        }

    return ExportBundle(
        run_ref=run_ref,
        report_version=report_version,
        bucket=settings.artifact_bucket,
        report_key=r_key,
        report_bytes=report_bytes,
        report_sha256=report_sha,
        evidence=tuple(evidence_items),
        evidence_manifest=manifest,
    )


def _record_export_attempt(conn: Connection[DictRow], bundle: ExportBundle) -> None:
    existing = conn.execute(
        "SELECT bucket, report_object_key, report_sha256 FROM app.run_exports "
        "WHERE run_ref = %s AND report_version = %s FOR UPDATE",
        (bundle.run_ref, bundle.report_version),
    ).fetchone()
    if existing is not None and (
        existing["bucket"] != bundle.bucket
        or existing["report_object_key"] != bundle.report_key
        or existing["report_sha256"] != bundle.report_sha256
    ):
        raise ExecutionError("EXPORT_CONFLICT")
    conn.execute(
        """
        INSERT INTO app.run_exports (
            run_ref, report_version, backend, bucket, report_object_key,
            report_sha256, evidence_objects, status, last_error, attempts, completed_at
        ) VALUES (%s, %s, 'gcs', %s, %s, %s, %s, 'pending', NULL, 1, NULL)
        ON CONFLICT (run_ref, report_version) DO UPDATE SET
            status = 'pending',
            last_error = NULL,
            attempts = app.run_exports.attempts + 1,
            updated_at = clock_timestamp(),
            completed_at = NULL
        """,
        (
            bundle.run_ref,
            bundle.report_version,
            bundle.bucket,
            bundle.report_key,
            bundle.report_sha256,
            Jsonb(bundle.evidence_manifest),
        ),
    )


def publish_run_export(
    run_ref: str,
    settings: OperatorAuthSettings,
    principal: OperatorPrincipal,
    *,
    store: ArtifactObjectStore | None = None,
) -> dict[str, Any]:
    """Export a completed run's sanitized report and saved evidence using create-only uploads."""
    with (
        execution_connection(
            settings.database_url, read_only=True, trusted_hosts=settings.postgres_trusted_hosts,
        ) as conn,
        conn.transaction(),
    ):
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        bundle = build_sanitized_export_bundle(conn, run_ref, settings, principal)

    with (
        execution_connection(settings.database_url, trusted_hosts=settings.postgres_trusted_hosts) as conn,
        conn.transaction(),
    ):
        _record_export_attempt(conn, bundle)

    target_store = store or HttpGCSArtifactClient(scopes=GCS_WRITE_SCOPES)
    created_objects = 0
    verified_existing = 0

    try:
        # Publish evidence objects before report.json so the report never references missing objects.
        for item in bundle.evidence:
            if upload_idempotent_object(target_store, bundle.bucket, item.object_key, item.data):
                created_objects += 1
            else:
                verified_existing += 1
        if upload_idempotent_object(target_store, bundle.bucket, bundle.report_key, bundle.report_bytes):
            created_objects += 1
        else:
            verified_existing += 1
    except Exception as error:
        error_code = error.code if isinstance(error, ExecutionError) else "EXPORT_STORAGE_UNAVAILABLE"
        with (
            execution_connection(settings.database_url, trusted_hosts=settings.postgres_trusted_hosts) as conn,
            conn.transaction(),
        ):
            conn.execute(
                """
                UPDATE app.run_exports
                SET status = 'failed', last_error = %s, updated_at = clock_timestamp(), completed_at = NULL
                WHERE run_ref = %s AND report_version = %s
                """,
                (error_code, bundle.run_ref, bundle.report_version),
            )
        return {
            "status": "failed",
            "error": error_code,
            "run_ref": bundle.run_ref,
            "report_version": bundle.report_version,
            "backend": "gcs",
            "bucket": bundle.bucket,
            "report_object_key": bundle.report_key,
            "report_sha256": bundle.report_sha256,
            "evidence_count": len(bundle.evidence),
            "created_objects": created_objects,
            "verified_existing_objects": verified_existing,
        }

    with (
        execution_connection(settings.database_url, trusted_hosts=settings.postgres_trusted_hosts) as conn,
        conn.transaction(),
    ):
        updated = conn.execute(
            """
            UPDATE app.run_exports
            SET status = 'completed', last_error = NULL,
                updated_at = clock_timestamp(), completed_at = clock_timestamp()
            WHERE run_ref = %s AND report_version = %s
            RETURNING attempts, completed_at
            """,
            (bundle.run_ref, bundle.report_version),
        ).fetchone()
    assert updated is not None
    return {
        "status": "completed",
        "run_ref": bundle.run_ref,
        "report_version": bundle.report_version,
        "backend": "gcs",
        "bucket": bundle.bucket,
        "report_object_key": bundle.report_key,
        "report_sha256": bundle.report_sha256,
        "evidence_count": len(bundle.evidence),
        "created_objects": created_objects,
        "verified_existing_objects": verified_existing,
        "attempts": int(updated["attempts"]),
        "completed_at": updated["completed_at"].isoformat(),
    }


def retry_failed_exports(
    settings: OperatorAuthSettings,
    principal: OperatorPrincipal,
    *,
    limit: int = 10,
    store: ArtifactObjectStore | None = None,
) -> list[dict[str, Any]]:
    """Retry any completed run whose current report version lacks a completed GCS export."""
    if settings.artifact_backend != "gcs" or settings.artifact_bucket is None:
        return []
    bounded_limit = max(1, min(limit, 50))
    with execution_connection(
        settings.database_url, read_only=True, trusted_hosts=settings.postgres_trusted_hosts,
    ) as conn:
        rows = conn.execute(
            """
            SELECT r.run_ref
            FROM app.runs r
            LEFT JOIN app.run_exports e
              ON e.run_ref = r.run_ref AND e.report_version = r.report_version
            WHERE r.status = ANY(%s)
              AND r.authorized_scope = ANY(%s)
              AND (e.status IS NULL OR e.status IN ('pending', 'failed'))
            ORDER BY r.updated_at ASC, r.run_ref ASC
            LIMIT %s
            """,
            (list(TERMINAL_RUN_STATUSES), list(principal.allowed_scopes), bounded_limit),
        ).fetchall()
    return [publish_run_export(row["run_ref"], settings, principal, store=store) for row in rows]


def resolve_run_export_target(
    conn: Connection[DictRow],
    run_ref: str,
    principal: OperatorPrincipal,
    settings: OperatorAuthSettings,
    *,
    reference: str | None = None,
) -> tuple[str, str, str, int, DictRow]:
    """Authorize operator scope first, then resolve GCS bucket/key from server-side run data."""
    run = authorized_run_row(conn, run_ref, principal)
    if settings.artifact_backend != "gcs" or settings.artifact_bucket is None:
        raise ExecutionError("EXPORT_NOT_AVAILABLE")
    report_version = int(run.get("report_version") or 1)
    export_row = conn.execute(
        """
        SELECT * FROM app.run_exports
        WHERE run_ref = %s AND report_version = %s
        """,
        (run["run_ref"], report_version),
    ).fetchone()
    if (
        export_row is None
        or export_row["status"] != "completed"
        or export_row["bucket"] != settings.artifact_bucket
    ):
        raise ExecutionError("EXPORT_NOT_AVAILABLE")
    expected_report_key = report_object_key(run["run_ref"], report_version)
    if export_row["report_object_key"] != expected_report_key:
        raise ExecutionError("EXPORT_INTEGRITY_MISMATCH")

    if reference is None:
        return (
            export_row["bucket"],
            export_row["report_object_key"],
            export_row["report_sha256"],
            report_version,
            export_row,
        )

    evidence_objects = export_row["evidence_objects"] or {}
    entry = evidence_objects.get(reference) if isinstance(evidence_objects, dict) else None
    if not isinstance(entry, dict):
        raise ExecutionError("NOT_FOUND")
    expected_ev_key = evidence_object_key(run["run_ref"], report_version, reference)
    object_key = entry.get("object_key")
    sha = entry.get("sha256")
    if not isinstance(object_key, str) or object_key != expected_ev_key or not isinstance(sha, str) or len(sha) != 64:
        raise ExecutionError("EXPORT_INTEGRITY_MISMATCH")
    return export_row["bucket"], object_key, sha, report_version, export_row


def _decode_verified_json(raw: bytes, expected_sha256: str) -> dict[str, Any]:
    if sha256_hex(raw) != expected_sha256:
        raise ExecutionError("EXPORT_INTEGRITY_MISMATCH")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ExecutionError("EXPORT_INTEGRITY_MISMATCH") from None
    if not isinstance(parsed, dict):
        raise ExecutionError("EXPORT_INTEGRITY_MISMATCH")
    return parsed


def read_run_export_report(
    settings: OperatorAuthSettings,
    run_ref: str,
    principal: OperatorPrincipal,
    *,
    store: ArtifactObjectStore | None = None,
) -> dict[str, Any]:
    with (
        execution_connection(
            settings.database_url, read_only=True, trusted_hosts=settings.postgres_trusted_hosts,
        ) as conn,
        conn.transaction(),
    ):
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        bucket, object_key, expected_sha, report_version, export_row = resolve_run_export_target(
            conn, run_ref, principal, settings,
        )
    target_store = store or HttpGCSArtifactClient(scopes=GCS_READ_SCOPES)
    raw = target_store.download_object(bucket, object_key)
    report_payload = _decode_verified_json(raw, expected_sha)
    return {
        "run_ref": run_ref,
        "report_version": report_version,
        "backend": "gcs",
        "bucket": bucket,
        "object_key": object_key,
        "sha256": expected_sha,
        "completed_at": (
            export_row["completed_at"].isoformat() if export_row["completed_at"] is not None else None
        ),
        "evidence_objects": export_row["evidence_objects"],
        "report": report_payload,
    }


def read_run_export_evidence(
    settings: OperatorAuthSettings,
    run_ref: str,
    reference: str,
    principal: OperatorPrincipal,
    *,
    store: ArtifactObjectStore | None = None,
) -> dict[str, Any]:
    with (
        execution_connection(
            settings.database_url, read_only=True, trusted_hosts=settings.postgres_trusted_hosts,
        ) as conn,
        conn.transaction(),
    ):
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        bucket, object_key, expected_sha, report_version, _ = resolve_run_export_target(
            conn, run_ref, principal, settings, reference=reference,
        )
    target_store = store or HttpGCSArtifactClient(scopes=GCS_READ_SCOPES)
    raw = target_store.download_object(bucket, object_key)
    evidence_payload = _decode_verified_json(raw, expected_sha)
    return {
        "run_ref": run_ref,
        "report_version": report_version,
        "backend": "gcs",
        "bucket": bucket,
        "object_key": object_key,
        "sha256": expected_sha,
        **evidence_payload,
    }
