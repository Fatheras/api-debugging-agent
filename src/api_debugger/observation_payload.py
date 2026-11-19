"""Public diagnostic tool payloads."""

from collections.abc import Iterable
from typing import Literal


INVESTIGATION_SCOPE_META = "api-debugger/investigation-scope"


def envelope(
    data: dict[str, object], *, evidence_refs: Iterable[str] = (),
    next_cursor: str | None = None, truncated: bool = False,
    status: Literal["ok", "error"] = "ok",
) -> dict[str, object]:
    return {
        "status": status, "data": data, "evidence_refs": list(evidence_refs),
        "truncated": truncated, "next_cursor": next_cursor, "warnings": [],
    }


def scrub_text(value: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        value = value.replace(secret, "[redacted]")
    return value


def scrub_payload(payload: dict[str, object], secrets: tuple[str, ...]) -> dict[str, object]:
    """Scrub configured secrets from the values of an already allowlisted payload."""
    def scrub(value: object) -> object:
        if isinstance(value, dict):
            return {key: scrub(item) for key, item in value.items()}
        if isinstance(value, list):
            return [scrub(item) for item in value]
        if isinstance(value, str):
            return scrub_text(value, secrets)
        return value

    return {key: scrub(value) for key, value in payload.items()}
