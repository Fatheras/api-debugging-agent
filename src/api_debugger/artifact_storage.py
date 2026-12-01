"""GCS JSON API artifact storage client, deterministic keys, and secret scrubbing."""

from collections.abc import Sequence
import hashlib
import json
import os
import re
import threading
from typing import Any, Protocol, runtime_checkable
from urllib.parse import quote

import httpx
from psycopg.conninfo import conninfo_to_dict
from pydantic import SecretStr

from api_debugger.config import CommonSettings
from api_debugger.execution_database import ExecutionError
from api_debugger.observation_payload import scrub_payload

TERMINAL_RUN_STATUSES = ("diagnosed", "partial", "resolved_verified", "unresolved")
GCS_WRITE_SCOPES = ("https://www.googleapis.com/auth/devstorage.read_write",)
GCS_READ_SCOPES = ("https://www.googleapis.com/auth/devstorage.read_only",)
_SAFE_RUN_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,299}$")
_SECRET_ATTRS = (
    "app_operator_credential",
    "app_secondary_operator_credential",
    "app_operator_bearer_token",
    "mcp_service_credential",
    "mcp_local_token",
    "mcp_secondary_token",
    "database_url",
    "operator_database_url",
    "corpus_database_url",
    "corpus_read_database_url",
    "checkpoint_database_url",
)
_SECRET_ENV_VARS = ("OPERATOR_DATABASE_URL", "CORPUS_DATABASE_URL", "DATABASE_URL", "MCP_SERVICE_CREDENTIAL")


class ArtifactStorageError(ExecutionError):
    """Fixed error classification for GCS export and readback without leaking secrets or URLs."""


class ArtifactAlreadyExistsError(ArtifactStorageError):
    def __init__(self) -> None:
        super().__init__("EXPORT_ALREADY_EXISTS")


class ArtifactNotFoundError(ArtifactStorageError):
    def __init__(self) -> None:
        super().__init__("EXPORT_NOT_FOUND")


@runtime_checkable
class ArtifactObjectStore(Protocol):
    def create_object(
        self,
        bucket: str,
        object_key: str,
        data: bytes,
        *,
        content_type: str = "application/json",
    ) -> None: ...

    def download_object(self, bucket: str, object_key: str) -> bytes: ...


def validate_object_key_part(value: str, *, allow_colon: bool = True) -> str:
    if (
        not value
        or value in (".", "..")
        or ".." in value
        or "/" in value
        or "\\" in value
        or any(ch.isspace() for ch in value)
        or (not allow_colon and ":" in value)
    ):
        raise ArtifactStorageError("EXPORT_INVALID_REFERENCE")
    return value


def report_object_key(run_ref: str, report_version: int) -> str:
    if not _SAFE_RUN_REF.fullmatch(run_ref) or ".." in run_ref or "/" in run_ref:
        raise ArtifactStorageError("EXPORT_INVALID_REFERENCE")
    if report_version < 1:
        raise ArtifactStorageError("EXPORT_INVALID_REFERENCE")
    return f"runs/{run_ref}/v{report_version}/report.json"


def evidence_object_key(run_ref: str, report_version: int, reference: str) -> str:
    if not _SAFE_RUN_REF.fullmatch(run_ref) or ".." in run_ref or "/" in run_ref:
        raise ArtifactStorageError("EXPORT_INVALID_REFERENCE")
    if report_version < 1:
        raise ArtifactStorageError("EXPORT_INVALID_REFERENCE")
    safe_ref = quote(validate_object_key_part(reference), safe=":-_.")
    return f"runs/{run_ref}/v{report_version}/evidence/{safe_ref}.json"


def canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _extract_dsn_secrets(raw: str, collector: set[str]) -> None:
    if not raw:
        return
    collector.add(raw)
    try:
        parsed = conninfo_to_dict(raw)
    except Exception:
        return
    password = parsed.get("password")
    if isinstance(password, str) and password:
        collector.add(password)


def configured_secrets(settings: CommonSettings | None = None) -> tuple[str, ...]:
    """Gather configured credentials and DSN passwords, longest first for scrubbing."""
    collected: set[str] = set()
    if settings is not None:
        for attr in _SECRET_ATTRS:
            val = getattr(settings, attr, None)
            if isinstance(val, SecretStr):
                secret = val.get_secret_value()
                if "url" in attr:
                    _extract_dsn_secrets(secret, collected)
                elif secret:
                    collected.add(secret)
    for env_name in _SECRET_ENV_VARS:
        raw = os.environ.get(env_name, "")
        if "URL" in env_name:
            _extract_dsn_secrets(raw, collected)
        elif raw:
            collected.add(raw)
    return tuple(sorted((item for item in collected if len(item) >= 4), key=len, reverse=True))


def scrub_export_payload(payload: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(payload, dict):
        return scrub_payload(payload, secrets)
    return payload


def upload_idempotent_object(
    store: ArtifactObjectStore,
    bucket: str,
    object_key: str,
    data: bytes,
) -> bool:
    """Create-only upload that verifies exact content when an object already exists."""
    try:
        store.create_object(bucket, object_key, data, content_type="application/json")
        return True
    except ArtifactAlreadyExistsError:
        try:
            existing = store.download_object(bucket, object_key)
        except ArtifactNotFoundError:
            raise ArtifactStorageError("EXPORT_CONTENT_MISMATCH") from None
        if existing != data:
            raise ArtifactStorageError("EXPORT_CONTENT_MISMATCH")
        return False


class HttpGCSArtifactClient:
    """Minimal ADC-authenticated GCS JSON API client with create-only precondition support."""

    def __init__(
        self,
        *,
        scopes: Sequence[str] = GCS_READ_SCOPES,
        credentials: Any = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 15.0,
    ) -> None:
        self._scopes = tuple(scopes)
        self._credentials = credentials
        self._transport = transport
        self._timeout = timeout
        self._lock = threading.Lock()

    def _auth_headers(self) -> dict[str, str]:
        from google.auth import default as google_auth_default
        from google.auth.exceptions import DefaultCredentialsError, GoogleAuthError
        from google.auth.transport.requests import Request as GoogleAuthRequest

        with self._lock:
            if self._credentials is None:
                try:
                    self._credentials, _ = google_auth_default(scopes=self._scopes)
                except DefaultCredentialsError:
                    raise ArtifactStorageError("EXPORT_CREDENTIALS_MISSING") from None
                except GoogleAuthError:
                    raise ArtifactStorageError("EXPORT_AUTH_FAILED") from None
            if not getattr(self._credentials, "valid", False) or not getattr(self._credentials, "token", None):
                try:
                    self._credentials.refresh(GoogleAuthRequest())
                except GoogleAuthError:
                    raise ArtifactStorageError("EXPORT_AUTH_FAILED") from None
            token = getattr(self._credentials, "token", None)
            if not isinstance(token, str) or not token:
                raise ArtifactStorageError("EXPORT_AUTH_FAILED")
            return {"Authorization": f"Bearer {token}"}

    def _http_client(self) -> httpx.Client:
        return httpx.Client(
            trust_env=False,
            follow_redirects=False,
            timeout=self._timeout,
            transport=self._transport,
        )

    def create_object(
        self,
        bucket: str,
        object_key: str,
        data: bytes,
        *,
        content_type: str = "application/json",
    ) -> None:
        headers = self._auth_headers() | {"Content-Type": content_type}
        url = f"https://storage.googleapis.com/upload/storage/v1/b/{quote(bucket, safe='')}/o"
        try:
            with self._http_client() as client:
                response = client.post(
                    url,
                    params={"uploadType": "media", "name": object_key, "ifGenerationMatch": "0"},
                    headers=headers,
                    content=data,
                )
        except httpx.HTTPError:
            raise ArtifactStorageError("EXPORT_STORAGE_UNAVAILABLE") from None
        if response.status_code in (200, 201):
            return
        if response.status_code == 412:
            raise ArtifactAlreadyExistsError()
        if response.status_code in (401, 403):
            raise ArtifactStorageError("EXPORT_ACCESS_DENIED")
        if response.status_code == 404:
            raise ArtifactStorageError("EXPORT_BUCKET_NOT_FOUND")
        raise ArtifactStorageError("EXPORT_STORAGE_UNAVAILABLE")

    def download_object(self, bucket: str, object_key: str) -> bytes:
        headers = self._auth_headers()
        url = (
            f"https://storage.googleapis.com/storage/v1/b/{quote(bucket, safe='')}"
            f"/o/{quote(object_key, safe='')}"
        )
        try:
            with self._http_client() as client:
                response = client.get(url, params={"alt": "media"}, headers=headers)
        except httpx.HTTPError:
            raise ArtifactStorageError("EXPORT_STORAGE_UNAVAILABLE") from None
        if response.status_code == 200:
            return response.content
        if response.status_code == 404:
            raise ArtifactNotFoundError()
        if response.status_code in (401, 403):
            raise ArtifactStorageError("EXPORT_ACCESS_DENIED")
        raise ArtifactStorageError("EXPORT_STORAGE_UNAVAILABLE")

    def check_bucket_access(self, bucket: str) -> None:
        headers = self._auth_headers()
        url = f"https://storage.googleapis.com/storage/v1/b/{quote(bucket, safe='')}"
        try:
            with self._http_client() as client:
                response = client.get(url, params={"projection": "noAcl"}, headers=headers)
        except httpx.HTTPError:
            raise ArtifactStorageError("EXPORT_STORAGE_UNAVAILABLE") from None
        if response.status_code == 200:
            return
        if response.status_code in (401, 403):
            raise ArtifactStorageError("EXPORT_ACCESS_DENIED")
        if response.status_code == 404:
            raise ArtifactStorageError("EXPORT_BUCKET_NOT_FOUND")
        raise ArtifactStorageError("EXPORT_STORAGE_UNAVAILABLE")
