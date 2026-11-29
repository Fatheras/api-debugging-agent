"""Shared startup/preflight settings. No implicit dotenv or network access."""

from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from api_debugger.lab.cases import EventType, FixtureName

Identifier = Annotated[str, Field(min_length=1, max_length=256)]
Count = Annotated[int, Field(gt=0, le=1_000_000)]


class CommonSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=None,
        extra="ignore",
        hide_input_in_errors=True,
        str_strip_whitespace=True,
        allow_inf_nan=False,
    )

    app_exposure_mode: Literal["private"] = "private"
    artifact_backend: Literal["local", "gcs"] = "local"
    artifact_bucket: Identifier | None = None
    artifact_directory: Path | None = None
    embedding_artifact_manifest: Path | None = None
    embedding_model_path: Path | None = None
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["json", "text"] = "json"
    otel_service_name: Identifier = "api-debugger"

    @classmethod
    def from_environment(cls) -> Self:
        """Load required values from environment rather than constructor args."""
        return cls()

    @model_validator(mode="after")
    def check_artifact_backend(self) -> "CommonSettings":
        if self.artifact_backend == "gcs" and self.artifact_bucket is None:
            raise ValueError("artifact bucket required")
        return self


class LabSettings(CommonSettings):
    """The deterministic bootstrap does not consume Google settings."""


CorpusScope = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
SnapshotID = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class CorpusReadSettings(CommonSettings):
    """Trusted read-side options shared by the local server and evaluator."""

    corpus_read_database_url: SecretStr | None = None
    corpus_snapshot_id: SnapshotID | None = None


class LocalMCPSettings(CorpusReadSettings):
    mcp_local_token: SecretStr
    mcp_secondary_token: SecretStr | None = None
    mcp_port: Annotated[int, Field(ge=1, le=65535)] = 8765
    mcp_primary_corpus_scopes: tuple[CorpusScope, ...] = ("public",)
    mcp_secondary_corpus_scopes: tuple[CorpusScope, ...] = ("public",)
    mcp_primary_fixture: FixtureName = "events"
    mcp_secondary_fixture: FixtureName = "events"
    database_url: SecretStr | None = None

    @field_validator("mcp_local_token", "mcp_secondary_token")
    @classmethod
    def local_bearer_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            import re

            if not re.fullmatch(r"[A-Za-z0-9_-]{24,256}", value.get_secret_value()):
                raise ValueError("invalid local MCP credential")
        return value

    @model_validator(mode="after")
    def distinct_tokens(self) -> Self:
        if self.mcp_local_token == self.mcp_secondary_token:
            raise ValueError("duplicate local MCP credential")
        if self.corpus_snapshot_id is not None and self.corpus_read_database_url is None:
            raise ValueError("corpus snapshot requires a read database")
        return self


class LocalDependencySettings(CommonSettings):
    """Credentials and endpoints loaded only for opt-in local dependency checks."""

    checkpoint_database_url: SecretStr | None = None
    checkpoint_database_role: Identifier | None = None
    mcp_server_url: Identifier | None = None
    mcp_service_credential: SecretStr | None = None

    @field_validator("mcp_server_url")
    @classmethod
    def loopback_mcp_url(cls, value: str | None) -> str | None:
        from urllib.parse import urlsplit

        if value is not None:
            url = urlsplit(value)
            if (url.scheme != "http" or url.hostname not in ("127.0.0.1", "localhost", "::1")
                    or not url.port or url.path != "/mcp" or url.username is not None
                    or url.query or url.fragment):
                raise ValueError("loopback MCP endpoint required")
        return value

    @field_validator("mcp_service_credential")
    @classmethod
    def local_mcp_bearer(cls, value: SecretStr | None) -> SecretStr | None:
        return LocalMCPSettings.local_bearer_token(value)


class CorpusIndexSettings(CommonSettings):
    """Local corpus writer configuration loaded only by docs-index."""

    corpus_database_url: SecretStr


class OperatorDatabaseSettings(CommonSettings):
    """Owner/operator database configuration for schema migration and seeding."""

    operator_database_url: SecretStr


class ExecutionDatabaseSettings(CommonSettings):
    """Application database configuration for durable review and execution."""

    database_url: SecretStr


class OperatorAuthSettings(ExecutionDatabaseSettings):
    """Operator authentication and verification ceilings for review/apply commands."""

    app_operator_credential: SecretStr
    app_operator_bearer_token: SecretStr | None = None
    app_operator_id: Identifier = "local-operator"
    app_operator_scopes: tuple[CorpusScope, ...] = ("primary",)
    app_secondary_operator_credential: SecretStr | None = None
    app_secondary_operator_id: Identifier = "secondary-operator"
    app_secondary_operator_scopes: tuple[CorpusScope, ...] = ("secondary",)
    mcp_local_token: SecretStr | None = None
    mcp_secondary_token: SecretStr | None = None
    mcp_service_credential: SecretStr | None = None
    max_lab_http_requests: Count = 100
    max_active_seconds: Annotated[float, Field(gt=0, le=86_400)] = 300.0
    probe_request_timeout_seconds: Annotated[float, Field(gt=0, le=60)] = 10.0

    @field_validator("app_operator_credential", "app_secondary_operator_credential")
    @classmethod
    def operator_bearer_token(cls, value: SecretStr | None) -> SecretStr | None:
        return LocalMCPSettings.local_bearer_token(value)

    @model_validator(mode="after")
    def distinct_operator_credentials(self) -> Self:
        if (self.app_secondary_operator_credential is not None
                and self.app_operator_credential == self.app_secondary_operator_credential):
            raise ValueError("duplicate operator credential")
        if self.app_operator_id == self.app_secondary_operator_id:
            raise ValueError("duplicate operator identity")
        mcp_tokens = {
            token.get_secret_value()
            for token in (self.mcp_local_token, self.mcp_secondary_token, self.mcp_service_credential)
            if token is not None
        }
        for credential in (self.app_operator_credential, self.app_secondary_operator_credential):
            if credential is not None and credential.get_secret_value() in mcp_tokens:
                raise ValueError("operator credential must be distinct from MCP credential")
        return self


class InvestigationMCPSettings(LocalDependencySettings):
    """Authenticated MCP connection shared by manual and durable investigations."""

    mcp_server_url: Identifier = Field()
    mcp_service_credential: SecretStr = Field()


class InvestigationConnectionSettings(InvestigationMCPSettings):
    """Explicit run scope matched against authenticated MCP discovery."""

    investigation_integration_ref: Identifier
    corpus_snapshot_id: SnapshotID
    investigation_expected_event: EventType | None = None
    investigation_required_api_version: Literal["v1", "v2"] | None = None
    database_url: SecretStr | None = None


class LiveWorkerSettings(CommonSettings):
    """Explicit ceilings; no production budget defaults or provider fallback."""

    agent_model_id: Identifier
    agent_model_api_version: Identifier
    google_cloud_project: Identifier
    google_cloud_location: Identifier
    langgraph_strict_msgpack: Literal["true"]
    max_model_turns: Count
    max_tool_calls: Count
    max_trials: Count
    max_lab_http_requests: Count
    max_run_tokens: Annotated[int, Field(gt=0, le=1_000_000_000)]
    max_model_output_tokens: Annotated[int, Field(gt=0, le=1_000_000)]
    max_attempts_per_request: Annotated[int, Field(gt=0, le=3)]
    max_active_seconds: Annotated[float, Field(gt=0, le=86_400)]
    max_estimated_run_cost: Annotated[Decimal, Field(gt=0, le=Decimal("1000"))]

    @model_validator(mode="after")
    def check_budget_relationships(self) -> "LiveWorkerSettings":
        if self.max_model_output_tokens > self.max_run_tokens:
            raise ValueError("output allowance exceeds run allowance")
        if self.max_attempts_per_request > self.max_model_turns:
            raise ValueError("transport allowance exceeds model allowance")
        return self


def load_settings(
    component: Literal["lab", "worker"], mode: Literal["deterministic", "live"]
) -> CommonSettings:
    """Instantiate the same classes future component startup will use."""
    if component == "lab" and mode == "deterministic":
        return LabSettings.from_environment()
    if component == "worker" and mode == "live":
        return LiveWorkerSettings.from_environment()
    raise ValueError("unsupported component/mode")


def safe_validation_errors(error: ValidationError) -> list[dict[str, str]]:
    """Never include input, messages, context, URLs, or raw exception strings."""
    return [
        {"field": ".".join(str(part) for part in item["loc"]) or "$", "type": item["type"]}
        for item in error.errors(include_input=False, include_context=False, include_url=False)
    ]


class LiveProbeSettings(LiveWorkerSettings):
    """Manual probe allowances and operator-supplied versioned pricing estimate."""

    probe_request_timeout_seconds: Annotated[float, Field(gt=0, le=60)]
    probe_input_token_allowance: Annotated[int, Field(gt=0, le=100_000)]
    probe_input_usd_per_million: Annotated[Decimal, Field(gt=0, le=Decimal("1000"))]
    probe_output_usd_per_million: Annotated[Decimal, Field(gt=0, le=Decimal("1000"))]
    probe_pricing_revision: Identifier


class CheckpointRestartSettings(LiveProbeSettings):
    checkpoint_database_url: SecretStr

    @field_validator("checkpoint_database_url")
    @classmethod
    def local_postgres(cls, value: SecretStr) -> SecretStr:
        from urllib.parse import urlsplit
        url = urlsplit(value.get_secret_value())
        if url.scheme not in ("postgres", "postgresql") or url.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("local PostgreSQL URL required")
        return value
