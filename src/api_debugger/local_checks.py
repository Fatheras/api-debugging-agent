"""Local preflight checks. Network dependencies require explicit opt-in."""

import hashlib
from tempfile import TemporaryFile
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from api_debugger.config import CommonSettings, LocalDependencySettings

Check = dict[str, Any]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class EmbeddingManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1)
    repository: str = Field(min_length=1)
    revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    files: dict[str, Digest] = Field(min_length=1)

    @field_validator("files")
    @classmethod
    def safe_filenames(cls, files: dict[str, str]) -> dict[str, str]:
        if any(not name or name in (".", "..") or "/" in name or "\\" in name for name in files):
            raise ValueError("manifest requires plain filenames")
        return files


def verify_embedding_artifacts(path: Path, manifest: EmbeddingManifest) -> Path:
    root = path.resolve(strict=True)
    for name, expected in manifest.files.items():
        file = (root / name).resolve(strict=True)
        if file.parent != root:
            raise ValueError("embedding artifact resolves outside cache")
        with file.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != expected:
                raise ValueError("embedding artifact checksum mismatch")
    return root


def local_artifact_checks(settings: CommonSettings, dependencies: bool) -> list[Check]:
    checks: list[Check] = []
    if settings.artifact_backend == "gcs":
        bucket = settings.artifact_bucket
        if bucket is None:
            checks.append({"check": "artifact_presence", "status": "failed", "code": "gcs_bucket_required"})
        elif not dependencies:
            checks.append({
                "check": "artifact_presence",
                "status": "not_run",
                "scope": "gcs_configuration",
                "prerequisite": "Use --check-dependencies with ADC for GCS bucket access verification",
            })
        else:
            from api_debugger.artifact_storage import ArtifactStorageError, GCS_READ_SCOPES, HttpGCSArtifactClient

            try:
                HttpGCSArtifactClient(scopes=GCS_READ_SCOPES).check_bucket_access(bucket)
            except ArtifactStorageError as error:
                checks.append({
                    "check": "artifact_presence",
                    "status": "failed",
                    "code": "gcs_artifact_unavailable",
                    "reason": error.code,
                })
            else:
                checks.append({"check": "artifact_presence", "status": "passed", "scope": "gcs_bucket_read"})
    elif settings.artifact_directory is None:
        checks.append({"check": "artifact_presence", "status": "not_run",
                       "prerequisite": "Configure ARTIFACT_DIRECTORY with an existing local output directory"})
    else:
        try:
            if not settings.artifact_directory.is_dir():
                raise ValueError
            if dependencies:
                # Exercise actual filesystem access; leave no probe artifact behind.
                with TemporaryFile(dir=settings.artifact_directory) as output:
                    output.write(b"preflight")
                    output.seek(0)
                    if output.read() != b"preflight":
                        raise ValueError
        except (OSError, ValueError):
            checks.append({"check": "artifact_presence", "status": "failed", "code": "local_artifact_unavailable"})
        else:
            checks.append({"check": "artifact_presence", "status": "passed",
                           "scope": "read_write" if dependencies else "directory_presence"})
    manifest = None
    if settings.embedding_artifact_manifest is None:
        checks.append({"check": "embedding_manifest", "status": "not_run",
                       "prerequisite": "Configure EMBEDDING_ARTIFACT_MANIFEST with the pinned JSON manifest"})
    else:
        try:
            manifest = EmbeddingManifest.model_validate_json(settings.embedding_artifact_manifest.read_bytes())
        except (OSError, ValueError):
            checks.append({"check": "embedding_manifest", "status": "failed", "code": "invalid_embedding_manifest"})
        else:
            checks.append({"check": "embedding_manifest", "status": "passed"})
    if settings.embedding_model_path is None:
        checks.append({"check": "embedding_artifacts", "status": "not_run",
                       "prerequisite": "Cache pinned model files and configure EMBEDDING_MODEL_PATH; no automatic download"})
    elif manifest is None:
        checks.append({"check": "embedding_artifacts", "status": "failed", "code": "valid_manifest_required"})
    else:
        try:
            verify_embedding_artifacts(settings.embedding_model_path, manifest)
        except (OSError, ValueError):
            checks.append({"check": "embedding_artifacts", "status": "failed", "code": "embedding_artifact_mismatch"})
        else:
            checks.append({"check": "embedding_artifacts", "status": "passed"})
    return checks


def database_checks(settings: LocalDependencySettings | None, enabled: bool) -> list[Check]:
    names = ("database", "database_identity", "database_grants")
    if not enabled or settings is None or settings.checkpoint_database_url is None:
        prerequisite = (
            "Use --check-dependencies with CHECKPOINT_DATABASE_URL for local PostgreSQL"
        )
        return [{"check": name, "status": "not_run", "prerequisite": prerequisite} for name in names]
    # Never import a DB driver, parse credentials or connect during default preflight.
    import psycopg
    from psycopg.conninfo import conninfo_to_dict

    try:
        dsn = settings.checkpoint_database_url.get_secret_value()
        parameters = conninfo_to_dict(dsn)
        if parameters.get("host") not in ("127.0.0.1", "localhost", "::1") or "hostaddr" in parameters:
            raise ValueError
        expected_role = settings.checkpoint_database_role or parameters.get("user")
        if not expected_role:
            raise ValueError
        # Explicit overrides bound connection and each SQL statement, even if
        # the DSN supplies other timeout values. No DDL or role/grant mutation.
        with psycopg.connect(dsn, connect_timeout=3, autocommit=True) as connection:
            connection.execute("SET statement_timeout = '3000ms'")
            row = connection.execute("""
                SELECT current_user, session_user,
                       has_database_privilege(current_user, current_database(), 'CONNECT'),
                       has_database_privilege(current_user, current_database(), 'CREATE'),
                       (SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname = current_user)
            """).fetchone()
            if row is None:
                raise ValueError
    except Exception:
        # Driver errors may contain DSNs, passwords, server text or SQL.
        return [
            {"check": "database", "status": "failed", "code": "local_database_check_failed"},
            *[{"check": name, "status": "not_run", "prerequisite": "Successful local database connection/query"}
              for name in names[1:]],
        ]
    return [
        {"check": "database", "status": "passed"},
        {"check": "database_identity", "status": "passed" if row[0] == row[1] == expected_role else "failed",
         "scope": "configured_checkpoint_role"},
        {"check": "database_grants", "status": "passed" if all(row[2:]) else "failed",
         "scope": "checkpoint_probe_connect_create_schema_createdb"},
    ]


def mcp_discovery_check(settings: LocalDependencySettings | None) -> Check:
    if settings is None or (settings.mcp_server_url is None and settings.mcp_service_credential is None):
        return {"check": "mcp", "status": "not_run", "prerequisite":
                "Phase 2 discovery uses --check-dependencies with MCP_SERVER_URL and MCP_SERVICE_CREDENTIAL"}
    url, credential = settings.mcp_server_url, settings.mcp_service_credential
    if url is None or credential is None:
        return {"check": "mcp", "status": "failed", "code": "mcp_configuration_incomplete"}

    import asyncio

    from api_debugger.schema_bridge import LAB_TOOLS, OPTIONAL_LAB_TOOLS, discover_tools, open_mcp_session

    async def discover() -> tuple[int, str]:
        async with asyncio.timeout(3), open_mcp_session(url, 3, credential) as session:
            catalog = await discover_tools(session, LAB_TOOLS, optional=OPTIONAL_LAB_TOOLS)
            return len(catalog.tools), catalog.schema_fingerprint

    try:
        tool_count, schema_fingerprint = asyncio.run(discover())
    except Exception:
        return {"check": "mcp", "status": "failed", "code": "mcp_discovery_failed"}
    return {"check": "mcp", "status": "passed", "tool_count": tool_count,
            "schema_fingerprint": schema_fingerprint}
