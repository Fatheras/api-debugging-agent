"""Shared startup/preflight settings. No implicit dotenv or network access."""

from collections.abc import Sequence
from decimal import Decimal
import ipaddress
import json
import os
from pathlib import Path
import re
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationError, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from api_debugger.lab.cases import EventType, FixtureName

Identifier = Annotated[str, Field(min_length=1, max_length=256)]
Count = Annotated[int, Field(gt=0, le=1_000_000)]
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
DEFAULT_MCP_ALLOWED_HOSTS = ("127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*")
DEFAULT_MCP_ALLOWED_ORIGINS = ("http://127.0.0.1:*", "http://localhost:*")
_HOSTNAME_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_GCS_BUCKET_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$")


def _parse_str_sequence(value: object) -> object:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ()
        if text.startswith("["):
            return json.loads(text)
        return tuple(item.strip() for item in text.split(",") if item.strip())
    return value


def _parse_ip(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(raw)
    except ValueError:
        return None


def _is_private_or_loopback_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_unspecified: bool,
) -> bool:
    if ip.is_multicast or ip.is_link_local or ip.is_global:
        return False
    if not allow_unspecified and ip.is_unspecified:
        return False
    return ip.is_loopback or ip.is_private or (allow_unspecified and ip.is_unspecified)


def _validate_trusted_host(value: str) -> str:
    cleaned = value.strip().lower()
    if not cleaned or len(cleaned) > 253:
        raise ValueError("invalid trusted host")
    ip = _parse_ip(cleaned)
    if ip is not None:
        if not _is_private_or_loopback_ip(ip, allow_unspecified=False):
            raise ValueError("private or loopback host required")
        return str(ip)
    labels = cleaned.split(".")
    if not all(_HOSTNAME_LABEL.fullmatch(label) for label in labels) or labels[-1].isdigit():
        raise ValueError("invalid trusted hostname")
    return cleaned


def _validate_bind_host(value: str) -> str:
    cleaned = value.strip().lower()
    if cleaned == "localhost":
        return "localhost"
    ip = _parse_ip(cleaned)
    if ip is None or not _is_private_or_loopback_ip(ip, allow_unspecified=True):
        raise ValueError("private or loopback bind address required")
    return str(ip)


def _validate_port_suffix(port_part: str) -> str:
    if port_part == "*":
        return "*"
    if not port_part.isascii() or not port_part.isdigit() or not 1 <= int(port_part) <= 65535:
        raise ValueError("invalid port in allowed host")
    return port_part


def _validate_allowed_host(value: str) -> str:
    cleaned = value.strip().lower()
    if not cleaned or any(ch.isspace() for ch in cleaned) or any(ch in cleaned for ch in ("://", "/", "@", "?", "#")):
        raise ValueError("invalid allowed host")
    if cleaned.startswith("["):
        end = cleaned.find("]")
        if end <= 1:
            raise ValueError("invalid IPv6 allowed host")
        ip = _parse_ip(cleaned[1:end])
        if ip is None or not isinstance(ip, ipaddress.IPv6Address) or not _is_private_or_loopback_ip(
            ip, allow_unspecified=False,
        ):
            raise ValueError("private or loopback IPv6 host required")
        rest = cleaned[end + 1:]
        if not rest:
            return f"[{ip}]"
        if not rest.startswith(":"):
            raise ValueError("invalid allowed host port")
        return f"[{ip}]:{_validate_port_suffix(rest[1:])}"
    if ":" in cleaned:
        host_part, _, port_part = cleaned.partition(":")
        if ":" in port_part:
            raise ValueError("invalid allowed host")
        return f"{_validate_trusted_host(host_part)}:{_validate_port_suffix(port_part)}"
    return _validate_trusted_host(cleaned)


def _validate_allowed_origin(value: str) -> str:
    cleaned = value.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned) or any(ch in cleaned for ch in ("?", "#", "@")):
        raise ValueError("invalid allowed origin")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or parsed.path != "" or parsed.query or parsed.fragment:
        raise ValueError("invalid allowed origin")
    return f"{parsed.scheme.lower()}://{_validate_allowed_host(parsed.netloc)}"


def _mcp_url_key(value: str) -> tuple[str, str, int, str]:
    parsed = urlsplit(value)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, port, parsed.path)


def _validate_trusted_mcp_url(value: str) -> str:
    cleaned = value.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise ValueError("invalid trusted MCP URL")
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme.lower() not in ("http", "https")
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or parsed.path != "/mcp"
        or parsed.query
        or parsed.fragment
        or parsed.hostname is None
    ):
        raise ValueError("invalid trusted MCP URL")
    host = _validate_trusted_host(parsed.hostname)
    port = parsed.port
    netloc = f"[{host}]" if ":" in host else host
    return f"{parsed.scheme.lower()}://{netloc}{f':{port}' if port is not None else ''}/mcp"


def validate_mcp_server_url(value: str, trusted_urls: Sequence[str] = ()) -> str:
    if any(ch.isspace() for ch in value):
        raise ValueError("invalid MCP endpoint")
    parsed = urlsplit(value)
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or parsed.path != "/mcp"
        or parsed.query
        or parsed.fragment
        or parsed.hostname is None
    ):
        raise ValueError("invalid MCP endpoint")
    _ = parsed.port
    is_loopback = (
        parsed.scheme == "http"
        and parsed.hostname.lower() in LOOPBACK_HOSTS
        and parsed.port is not None
    )
    if is_loopback:
        return value
    if _mcp_url_key(value) not in {_mcp_url_key(item) for item in trusted_urls}:
        raise ValueError("trusted MCP endpoint required")
    return value


def validate_postgres_url(value: SecretStr, trusted_hosts: Sequence[str] = ()) -> SecretStr:
    from psycopg import Error as PsycopgError
    from psycopg.conninfo import conninfo_to_dict

    dsn = value.get_secret_value()
    try:
        options = conninfo_to_dict(dsn)
    except PsycopgError:
        raise ValueError("invalid PostgreSQL URL") from None
    host = options.get("host")
    allowed = set(LOOPBACK_HOSTS) | {item.lower() for item in trusted_hosts}
    if (
        not isinstance(host, str)
        or not host
        or host.lower() not in allowed
        or "hostaddr" in options
        or "service" in options
        or not options.get("user")
        or not options.get("dbname")
    ):
        raise ValueError("trusted PostgreSQL target required")
    return value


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
    corpus_manifest_path: Path | None = None
    embedding_artifact_manifest: Path | None = None
    embedding_model_path: Path | None = None
    postgres_migrations_dir: Path | None = None
    web_dist_dir: Path | None = None
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["json", "text"] = "json"
    otel_service_name: Identifier = "api-debugger"
    postgres_trusted_hosts: Annotated[tuple[str, ...], NoDecode] = ()
    mcp_trusted_urls: Annotated[tuple[str, ...], NoDecode] = ()

    @field_validator("artifact_bucket")
    @classmethod
    def valid_artifact_bucket(cls, value: str | None) -> str | None:
        if value is not None:
            if ".." in value or not _GCS_BUCKET_NAME.fullmatch(value):
                raise ValueError("invalid GCS bucket name")
        return value

    @field_validator("postgres_trusted_hosts", mode="before")
    @classmethod
    def parse_postgres_trusted_hosts(cls, value: object) -> object:
        return _parse_str_sequence(value)

    @field_validator("postgres_trusted_hosts")
    @classmethod
    def validate_postgres_trusted_hosts(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_validate_trusted_host(item) for item in value)

    @field_validator("mcp_trusted_urls", mode="before")
    @classmethod
    def parse_mcp_trusted_urls(cls, value: object) -> object:
        return _parse_str_sequence(value)

    @field_validator("mcp_trusted_urls")
    @classmethod
    def validate_mcp_trusted_urls(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_validate_trusted_mcp_url(item) for item in value)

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

    @field_validator("corpus_read_database_url")
    @classmethod
    def trusted_corpus_read_db(cls, value: SecretStr | None, info: ValidationInfo) -> SecretStr | None:
        if value is not None:
            return validate_postgres_url(value, info.data.get("postgres_trusted_hosts", ()))
        return None


class LocalMCPSettings(CorpusReadSettings):
    mcp_local_token: SecretStr
    mcp_secondary_token: SecretStr | None = None
    mcp_bind_host: str = "127.0.0.1"
    mcp_port: Annotated[int, Field(ge=1, le=65535)] = 8765
    mcp_allowed_hosts: Annotated[tuple[str, ...], NoDecode] = DEFAULT_MCP_ALLOWED_HOSTS
    mcp_allowed_origins: Annotated[tuple[str, ...], NoDecode] = DEFAULT_MCP_ALLOWED_ORIGINS
    mcp_primary_corpus_scopes: tuple[CorpusScope, ...] = ("public",)
    mcp_secondary_corpus_scopes: tuple[CorpusScope, ...] = ("public",)
    mcp_primary_fixture: FixtureName = "events"
    mcp_secondary_fixture: FixtureName = "events"
    database_url: SecretStr | None = None

    @field_validator("mcp_bind_host")
    @classmethod
    def valid_mcp_bind_host(cls, value: str) -> str:
        return _validate_bind_host(value)

    @field_validator("mcp_allowed_hosts", "mcp_allowed_origins", mode="before")
    @classmethod
    def parse_mcp_security_lists(cls, value: object) -> object:
        return _parse_str_sequence(value)

    @field_validator("mcp_allowed_hosts")
    @classmethod
    def valid_mcp_allowed_hosts(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("at least one allowed host required")
        return tuple(_validate_allowed_host(item) for item in value)

    @field_validator("mcp_allowed_origins")
    @classmethod
    def valid_mcp_allowed_origins(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("at least one allowed origin required")
        return tuple(_validate_allowed_origin(item) for item in value)

    @field_validator("database_url")
    @classmethod
    def trusted_database_url(cls, value: SecretStr | None, info: ValidationInfo) -> SecretStr | None:
        if value is not None:
            return validate_postgres_url(value, info.data.get("postgres_trusted_hosts", ()))
        return None

    @field_validator("mcp_local_token", "mcp_secondary_token")
    @classmethod
    def local_bearer_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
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
    def loopback_mcp_url(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None:
            return validate_mcp_server_url(value, info.data.get("mcp_trusted_urls", ()))
        return value

    @field_validator("mcp_service_credential")
    @classmethod
    def local_mcp_bearer(cls, value: SecretStr | None) -> SecretStr | None:
        return LocalMCPSettings.local_bearer_token(value)


class CorpusIndexSettings(CommonSettings):
    """Local corpus writer configuration loaded only by docs-index."""

    corpus_database_url: SecretStr

    @field_validator("corpus_database_url")
    @classmethod
    def trusted_corpus_db(cls, value: SecretStr, info: ValidationInfo) -> SecretStr:
        return validate_postgres_url(value, info.data.get("postgres_trusted_hosts", ()))


class OperatorDatabaseSettings(CommonSettings):
    """Owner/operator database configuration for schema migration and seeding."""

    operator_database_url: SecretStr

    @field_validator("operator_database_url")
    @classmethod
    def trusted_operator_db(cls, value: SecretStr, info: ValidationInfo) -> SecretStr:
        return validate_postgres_url(value, info.data.get("postgres_trusted_hosts", ()))


class ExecutionDatabaseSettings(CommonSettings):
    """Application database configuration for durable review and execution."""

    database_url: SecretStr

    @field_validator("database_url")
    @classmethod
    def trusted_execution_db(cls, value: SecretStr, info: ValidationInfo) -> SecretStr:
        return validate_postgres_url(value, info.data.get("postgres_trusted_hosts", ()))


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


class APIServerSettings(OperatorAuthSettings):
    """Bind settings for the private control API server."""

    api_bind_host: str = "127.0.0.1"
    api_port: Annotated[int, Field(ge=1, le=65535)] = 8000

    @field_validator("api_bind_host")
    @classmethod
    def valid_api_bind_host(cls, value: str) -> str:
        return _validate_bind_host(value)


class InvestigationMCPSettings(LocalDependencySettings):
    """Authenticated MCP connection shared by manual and durable investigations."""

    mcp_server_url: Identifier = Field()
    mcp_service_credential: SecretStr = Field()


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


class WorkerEnvironmentSettings(InvestigationMCPSettings):
    """Worker-specific MCP, serialization, and backend mode requirements."""

    langgraph_strict_msgpack: Literal["true"]
    agent_mode: Literal["stub", "live"] = "stub"


def _validate_live_worker_budget(live: LiveProbeSettings) -> None:
    per_request_tokens = live.probe_input_token_allowance + live.max_model_output_tokens
    per_request_cost = (
        Decimal(live.probe_input_token_allowance) * live.probe_input_usd_per_million
        + Decimal(live.max_model_output_tokens) * live.probe_output_usd_per_million
    ) / Decimal(1_000_000)
    if per_request_tokens > live.max_run_tokens:
        raise ValueError("per-request token allowance exceeds max_run_tokens")
    if per_request_cost > live.max_estimated_run_cost:
        raise ValueError("per-request cost allowance exceeds max_estimated_run_cost")


class WorkerRuntimeSettings(WorkerEnvironmentSettings, OperatorAuthSettings):
    """Complete settings validated before a worker process may claim a job."""

    mcp_service_credential: SecretStr = Field()
    live_settings: LiveProbeSettings | None = None

    @field_validator("mcp_service_credential")
    @classmethod
    def valid_worker_mcp_bearer(cls, value: SecretStr) -> SecretStr:
        checked = LocalMCPSettings.local_bearer_token(value)
        assert checked is not None
        return checked

    @model_validator(mode="after")
    def validate_live_backend_settings(self) -> Self:
        if self.agent_mode == "live":
            if self.live_settings is None:
                raise ValueError("live worker settings required")
            _validate_live_worker_budget(self.live_settings)
        elif self.live_settings is not None:
            raise ValueError("unexpected live worker settings in stub mode")
        return self

    @classmethod
    def from_environment(cls) -> Self:
        env_worker = WorkerEnvironmentSettings.from_environment()
        live = LiveProbeSettings.from_environment() if env_worker.agent_mode == "live" else None
        operator = OperatorAuthSettings.from_environment()
        return cls(
            database_url=operator.database_url,
            app_operator_credential=operator.app_operator_credential,
            mcp_server_url=env_worker.mcp_server_url,
            mcp_service_credential=env_worker.mcp_service_credential,
            langgraph_strict_msgpack=env_worker.langgraph_strict_msgpack,
            agent_mode=env_worker.agent_mode,
            live_settings=live,
        )

    @classmethod
    def from_operator_settings(cls, settings: OperatorAuthSettings) -> Self:
        env_kwargs: dict[str, Any] = {}
        if (
            settings.mcp_trusted_urls
            and "MCP_TRUSTED_URLS" not in os.environ
            and "mcp_trusted_urls" not in os.environ
        ):
            env_kwargs["mcp_trusted_urls"] = settings.mcp_trusted_urls
        env_worker = WorkerEnvironmentSettings(**env_kwargs)
        live = LiveProbeSettings.from_environment() if env_worker.agent_mode == "live" else None
        merged = {name: getattr(settings, name) for name in OperatorAuthSettings.model_fields}
        merged.update({
            "mcp_server_url": env_worker.mcp_server_url,
            "mcp_service_credential": env_worker.mcp_service_credential,
            "langgraph_strict_msgpack": env_worker.langgraph_strict_msgpack,
            "agent_mode": env_worker.agent_mode,
            "mcp_trusted_urls": env_worker.mcp_trusted_urls,
            "live_settings": live,
        })
        return cls.model_validate(merged)


class InvestigationConnectionSettings(InvestigationMCPSettings):
    """Explicit run scope matched against authenticated MCP discovery."""

    investigation_integration_ref: Identifier
    corpus_snapshot_id: SnapshotID
    investigation_expected_event: EventType | None = None
    investigation_required_api_version: Literal["v1", "v2"] | None = None
    database_url: SecretStr | None = None

    @field_validator("database_url")
    @classmethod
    def trusted_investigation_db(cls, value: SecretStr | None, info: ValidationInfo) -> SecretStr | None:
        if value is not None:
            return validate_postgres_url(value, info.data.get("postgres_trusted_hosts", ()))
        return None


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
