"""Reproducible JSON and Markdown evaluation summary rendering (Stage 2.3C.1 / 2.3C.1A).

Builds one authoritative, versioned summary dictionary directly from already-validated
evaluation evidence and existing scoring helpers (``score_attempts``, ``score_attempt``,
``verified_resolution``, ``passing_check``, ``grade_suite``). Does not implement a
second scoring engine, hardcode observed benchmark results, or add external dependencies.

Treats reporting as an independent public-output boundary: only validated, explicitly
allowlisted structured values are exported. Arbitrary strings, credentials, database URLs,
private filesystem paths, per-run random UUIDs, raw payloads, and unescaped Markdown are
withheld or redacted.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
import json
import math
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Any, get_args

from api_debugger.evaluation_baselines import CANDIDATES
from api_debugger.evaluation_run import EvaluationReport
from api_debugger.evaluation_scoring import (
    ARGUMENT_ERROR_CODES, FAULT_FAMILIES, OBSERVATION_TOOLS,
    WORKFLOWS as MATRIX_WORKFLOWS, Attempt, ReviewAnnotation,
    passing_check, score_attempts, summarize_progression, verified_resolution,
)
from api_debugger.evaluation_suite import Category, EvaluationCase, EvaluationSuite, Split
from api_debugger.investigation import (
    ACTIONS as INVESTIGATION_ACTIONS, INVESTIGATION_TOOLS, NON_MODEL_MODEL_IDS,
    STUB_MODEL_ID, InvestigationReport, TerminalReason,
)
from api_debugger.phase4_smoke import WORKFLOWS as SMOKE_WORKFLOWS, grade_suite
from api_debugger.probe_diagnostics import CODES as MODEL_ERROR_CODES
from api_debugger.retrieval_evaluation import SCOPE, QueryLabel

SUMMARY_SCHEMA_VERSION = 1
SPLITS: tuple[Split, ...] = ("development", "validation", "held-out")
CATEGORIES: tuple[Category, ...] = ("supported", "ambiguous", "healthy", "unsupported", "noisy")
SPLIT_ORDER: dict[Split, int] = {name: idx for idx, name in enumerate(SPLITS)}
CATEGORY_ORDER: dict[Category, int] = {name: idx for idx, name in enumerate(CATEGORIES)}
MODEL_WORKFLOWS: tuple[str, ...] = tuple(SMOKE_WORKFLOWS)
BASELINE_WORKFLOWS: tuple[str, ...] = tuple(wf for wf in MATRIX_WORKFLOWS if wf not in SMOKE_WORKFLOWS)
PUBLIC_IDENTITY_KEYS: tuple[str, ...] = (
    "git_revision",
    "python_source_sha256",
    "prompt_source_sha256",
    "suite_manifest_sha256",
    "retrieval_labels_sha256",
)
PROTECTED_ARTIFACT_SUFFIXES: tuple[str, ...] = (
    ".smoke.json",
    ".checkpoint.json",
    ".scored.json",
    ".checkpoint.json.lock",
    ".err",
)
KNOWN_ARTIFACT_FILES: frozenset[str] = frozenset({
    *(f"{split}.{kind}.json" for split in SPLITS for kind in ("smoke", "checkpoint", "scored")),
    "investigations-v1.json",
    "retrieval-queries.json",
})
ALLOWED_OUTCOMES: frozenset[str] = frozenset({
    "candidate_ready_for_review", "clarification_required", "diagnosed", "partial",
})
ALLOWED_TERMINAL_REASONS: frozenset[str] = frozenset(get_args(TerminalReason))
ALLOWED_ACTIONS: frozenset[str] = (
    INVESTIGATION_TOOLS
    | frozenset(INVESTIGATION_ACTIONS)
    | frozenset({"propose_config_patch", "verify_candidate", "check_saved_configuration", "unknown_tool"})
)
ALLOWED_TRIAL_OUTCOMES: frozenset[str] = frozenset({
    "passed", "failed", "budget_exhausted", "deadline_exhausted", "lab_failed",
})
ALLOWED_ACTION_OUTCOMES: frozenset[str] = (
    frozenset({"passed", "accepted"})
    | ALLOWED_TRIAL_OUTCOMES
    | frozenset(reason.upper() for reason in ALLOWED_TERMINAL_REASONS)
    | frozenset({
        "UNKNOWN_TOOL", "INVALID_ARGUMENT", "TOOL_DISPATCH_REFUSED", "MCP_CALL_FAILED",
        "MCP_TOOL_ERROR", "INVALID_TOOL_RESULT", "MCP_TIMEOUT", "TOOL_RESULT_TOO_LARGE",
        "INVESTIGATION_STOPPED", "TRIAL_PENDING", "MISSING_EVENT_INTENT", "REPEATED_CANDIDATE",
        "FIXED_EVIDENCE_ONLY", "INVALID_PATCH", "STALE_BASELINE", "UNOBSERVED_EVIDENCE",
        "PATCH_REQUIRES_SCOPED_EVIDENCE", "REQUIRED_VERSION_MISMATCH", "DUPLICATE_PATCH_PATH",
        "EVENT_INTENT_MISMATCH", "EMPTY_DIFF",
    })
)
ALLOWED_MODEL_ERRORS: frozenset[str] = MODEL_ERROR_CODES
ALLOWED_CATEGORIES: frozenset[str] = frozenset(CATEGORIES)
ALLOWED_RECORDED_BACKENDS: frozenset[str] = frozenset({"stub", "live", "deterministic_local", "missing"})
ALLOWED_EFFECTIVE_BACKENDS: frozenset[str] = frozenset({"stub", "live", "deterministic_local", "unavailable"})
ALLOWED_ATTRIBUTION_SOURCES: frozenset[str] = frozenset({
    "explicit_context", "inferred_workflow_without_report", "inferred_legacy_non_model_workflow",
    "inferred_legacy_report_model", "inferred_legacy_model_id", "unavailable",
})
ALLOWED_WORKFLOW_KINDS: frozenset[str] = frozenset({
    "model_backed", "deterministic_baseline", "blind_baseline", "unknown",
})
ALLOWED_BASE_MODEL_IDS: frozenset[str] = frozenset({STUB_MODEL_ID, *NON_MODEL_MODEL_IDS, "unavailable"})
ALLOWED_INCONSISTENCY_CODES: frozenset[str] = frozenset({
    "invalid_header_model_mode", "baseline_labeled_as_model_backend", "model_id_workflow_mismatch",
    "unexpected_model_activity_for_baseline", "model_workflow_labeled_as_baseline", "backend_mode_mismatch",
})
ALLOWED_LIMITATION_CODES: frozenset[str] = frozenset({
    "investigation_report_unavailable", "missing_context_agent_backend", "legacy_default_would_read_stub",
    "legacy_baseline_agent_backend_stub", "baseline_report_model_mode_live",
})
ALLOWED_AVAILABILITY_STATUSES: frozenset[str] = frozenset({"measured", "partial", "unavailable", "not_applicable"})
ALLOWED_OBS_BASES: frozenset[str] = frozenset({"evidence_received", "citations", "mixed", "unavailable"})
ALLOWED_METRIC_REASONS: frozenset[str] = frozenset({
    "apply_disabled", "no_model_calls", "provider_usage_not_recorded",
    "no_model_transport_calls", "transport_retries_not_recorded_in_counters",
})
PROGRESSION_UNKNOWN_LABEL = "redacted"
PROGRESSION_DEFINITIONS: dict[str, str] = {
    "run_level_vs_action_level": (
        "run_level counts each attempt once; action_level sums individual "
        "trace actions, retries, receipts, trials, and model requests across attempts."
    ),
    "proposal_retries": (
        "Additional propose_config_patch action calls beyond the first call within the same run."
    ),
    "transport_retries": (
        "HTTP-level retries inside a single model dispatch; reported as unavailable "
        "because Counters does not persist transport retry counts."
    ),
    "argument_errors": (
        "Subset of action_trace entries with INVALID_ARGUMENT, INVALID_PATCH, or INVALID_ACTION."
    ),
    "unreturned_model_attempts": (
        "model_attempts minus logical_model_decisions (failed/unreturned dispatches, not retries)."
    ),
}
ALLOWED_ATTEMPT_STATES: frozenset[str] = frozenset({"completed", "failed", "skipped"})
ALLOWED_EVENT_TOPICS: frozenset[str] = frozenset({"customer.created", "customer.updated"})
ALLOWED_MODES: frozenset[str] = frozenset({"stub", "live"})
ALLOWED_LIVE_BEHAVIOR: frozenset[str] = frozenset({"not_run", "passed", "failed", "completed"})
ALLOWED_BUDGET_KEYS: frozenset[str] = frozenset({
    "model_attempts", "mcp_attempts", "lab_http_attempts", "trials", "tokens",
    "output_tokens", "input_token_allowance", "estimated_cost_usd", "pricing_revision",
    "input_usd_per_million", "output_usd_per_million", "active_seconds",
    "request_timeout_seconds", "transport_attempts_per_decision", "verification",
})
ALLOWED_VERIFICATION_BUDGET_KEYS: frozenset[str] = frozenset({"lab_http_attempts", "active_seconds"})
ALLOWED_PROVIDER_USAGE_KEYS: frozenset[str] = frozenset({
    "prompt_token_count", "candidates_token_count", "total_token_count",
    "thoughts_token_count", "cached_content_token_count", "tool_use_prompt_token_count",
    "responses", "requests",
})
FANOUT_CASE_ID = "evt-missing-update-fanout"

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]+")
_URL_CRED_RE = re.compile(r"(?:postgres(?:ql)?|http|https|redis|amqp)://[^\s'\"<>]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"\bBearer\s+\S+", re.IGNORECASE)
_ABS_HOME_RE = re.compile(r"(?:/home/|/root/|/Users/|/var/lib/|/tmp/)[^\s'\"<>:,;)]+")
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_STABLE_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
_CRITERION_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_API_VER_RE = re.compile(r"^v[0-9]{1,4}$")
_QUERY_ID_RE = re.compile(r"^[a-z]{2}-[0-9]{2}$")
_UNAVAILABLE_META_RE = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+)*$")


def sanitize_text(value: str) -> str:
    """Collapse control characters and redact URLs, bearer tokens, and private paths."""
    cleaned = _CONTROL_CHAR_RE.sub(" ", value).strip()
    cleaned = _URL_CRED_RE.sub("<redacted-url>", cleaned)
    cleaned = _BEARER_RE.sub("Bearer <redacted>", cleaned)
    cleaned = _ABS_HOME_RE.sub("<redacted-path>", cleaned)
    return cleaned


def escape_md(value: object) -> str:
    """Render any value as safe single-line Markdown table/prose text."""
    text = sanitize_text(str(value))
    for ch in ("\\", "`", "*", "_", "{", "}", "[", "]", "(", ")", "<", ">", "#", "|", "~"):
        text = text.replace(ch, f"\\{ch}")
    return text


def _code_span(value: object) -> str:
    text = sanitize_text(str(value)).replace("|", "\\|").replace("`", "\\`")
    return f"`{text}`"


def _safe_digest(value: object, length: int) -> str | None:
    pattern = _GIT_SHA_RE if length == 40 else _SHA256_RE
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _safe_enum(value: object, allowed: frozenset[str]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def _safe_token(value: object, pattern: re.Pattern[str]) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _safe_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _safe_nonneg_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _safe_nonneg_float(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        fval = float(value)
        if math.isfinite(fval) and fval >= 0:
            return round(fval, 4)
    return None


def _safe_decimal_str(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        dec = Decimal(value)
    except InvalidOperation:
        return None
    return str(dec) if dec.is_finite() and dec >= Decimal(0) else None


def _exact_in(value: object, allowed: Sequence[str | int]) -> bool:
    return any(type(value) is type(item) and value == item for item in allowed)


def _build_allowed_patch_values(suite: EvaluationSuite) -> dict[str, tuple[str | int, ...]]:
    """Build exact public config value allowlists from trusted manifests and catalog only."""
    buckets: dict[str, list[str | int]] = {}

    def add(path: str, val: str | int) -> None:
        existing = buckets.setdefault(path, [])
        if not _exact_in(val, existing):
            existing.append(val)

    for path, vals in CANDIDATES:
        for val in vals:
            add(path, val)
    for recipe in suite.fixtures.values():
        add("/event_type", recipe.topic)
        for field_name, val in recipe.pagination.model_dump().items():
            if field_name != "timeout_seconds" and isinstance(val, (str, int)) and not isinstance(val, bool):
                add(f"/pagination/{field_name}", val)
    for case in suite.cases:
        for ch in case.expected.patch:
            add(ch.path, ch.value)
    return {path: tuple(vals) for path, vals in buckets.items()}


def _safe_patch_entry(item: Any, allowed_by_path: Mapping[str, tuple[str | int, ...]]) -> dict[str, Any]:
    path = getattr(item, "path", None)
    before = getattr(item, "before", None)
    after = getattr(item, "after", None)
    allowed_vals = allowed_by_path.get(path) if isinstance(path, str) else None
    if allowed_vals is None:
        return {
            "path": None, "before": None, "after": None,
            "path_status": "redacted", "before_status": "redacted", "after_status": "redacted",
            "status": "redacted",
        }
    before_ok = _exact_in(before, allowed_vals)
    after_ok = _exact_in(after, allowed_vals)
    return {
        "path": path,
        "before": before if before_ok else None,
        "after": after if after_ok else None,
        "path_status": "allowed",
        "before_status": "allowed" if before_ok else "redacted",
        "after_status": "allowed" if after_ok else "redacted",
        "status": "allowed" if (before_ok and after_ok) else "redacted",
    }


def _safe_patch_list(
    diff: Sequence[Any], allowed_by_path: Mapping[str, tuple[str | int, ...]],
) -> list[dict[str, Any]]:
    return [_safe_patch_entry(item, allowed_by_path) for item in diff]


def _safe_provider_usage(raw: object) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    filtered: dict[str, int] = {}
    for key, val in raw.items():
        if isinstance(key, str) and key in ALLOWED_PROVIDER_USAGE_KEYS:
            safe_val = _safe_nonneg_int(val)
            if safe_val is not None:
                filtered[key] = safe_val
    return filtered or None


def _safe_budget_dict(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    safe: dict[str, Any] = {}
    for key in sorted(ALLOWED_BUDGET_KEYS):
        if key not in raw:
            continue
        val = raw[key]
        if key == "verification":
            if isinstance(val, dict):
                ver: dict[str, Any] = {}
                if "lab_http_attempts" in val and (n := _safe_nonneg_int(val["lab_http_attempts"])) is not None:
                    ver["lab_http_attempts"] = n
                if "active_seconds" in val and (f := _safe_nonneg_float(val["active_seconds"])) is not None:
                    ver["active_seconds"] = f
                safe[key] = ver
        elif key in ("estimated_cost_usd", "input_usd_per_million", "output_usd_per_million"):
            dec = _safe_decimal_str(val)
            if dec is not None:
                safe[key] = dec
        elif key == "pricing_revision":
            tok = _safe_token(val, _TOKEN_RE)
            if tok is not None:
                safe[key] = tok
        elif key in ("active_seconds", "request_timeout_seconds"):
            f = _safe_nonneg_float(val)
            if f is not None:
                safe[key] = f
        else:
            n = _safe_nonneg_int(val)
            if n is not None:
                safe[key] = n
    return safe or None


def _is_within(path: Path, directory: Path) -> bool:
    try:
        path.relative_to(directory)
        return True
    except ValueError:
        return False


def _has_symlink_component(path: Path) -> bool:
    current = Path(path.anchor) if path.is_absolute() else Path()
    parts = path.parts[1:] if path.is_absolute() else path.parts
    for part in parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _has_non_directory_ancestor(resolved: Path) -> bool:
    for parent in resolved.parents:
        if parent.exists() and not parent.is_dir():
            return True
    return False


def validate_output_paths(
    *,
    artifacts_dir: Path,
    summary_json: Path | None,
    summary_md: Path | None,
    protected_files: Sequence[Path] = (),
) -> list[dict[str, Any]]:
    """Validate all output destinations before creating any directory or file."""
    failures: list[dict[str, Any]] = []
    targets: list[tuple[str, Path]] = []
    if summary_json is not None:
        targets.append(("--summary-json", summary_json))
    if summary_md is not None:
        targets.append(("--summary-md", summary_md))
    if not targets:
        return failures

    artifacts_resolved = artifacts_dir.resolve(strict=False)
    protected_resolved = {p.resolve(strict=False) for p in protected_files}
    valid_resolved: list[tuple[str, Path]] = []

    for flag, raw_path in targets:
        raw_str = str(raw_path)
        if not raw_str.strip() or raw_str.endswith(os.sep):
            failures.append({
                "criterion": "unsafe_output_path",
                "message": f"{flag} must point to a regular file path, not an empty path or directory.",
            })
            continue
        if raw_path.is_symlink() or _has_symlink_component(raw_path):
            failures.append({
                "criterion": "unsafe_output_path",
                "message": f"{flag} must not target or traverse a symbolic link.",
            })
            continue
        resolved = raw_path.resolve(strict=False)
        if resolved.exists() and not resolved.is_file():
            failures.append({
                "criterion": "unsafe_output_path",
                "message": f"{flag} targets an existing non-regular file or directory.",
            })
            continue
        if _has_non_directory_ancestor(resolved):
            failures.append({
                "criterion": "unsafe_output_path",
                "message": f"{flag} traverses an existing parent path that is not a directory.",
            })
            continue
        if resolved == artifacts_resolved or _is_within(resolved, artifacts_resolved):
            failures.append({
                "criterion": "unsafe_output_path",
                "message": f"{flag} must not write inside the input artifacts directory.",
            })
            continue
        if resolved in protected_resolved:
            failures.append({
                "criterion": "unsafe_output_path",
                "message": f"{flag} must not overwrite a suite or manifest input file.",
            })
            continue
        if any(resolved.name.endswith(suffix) for suffix in PROTECTED_ARTIFACT_SUFFIXES):
            failures.append({
                "criterion": "unsafe_output_path",
                "message": f"{flag} uses a protected evaluation artifact filename suffix.",
            })
            continue
        valid_resolved.append((flag, resolved))

    for i, (flag_a, path_a) in enumerate(valid_resolved):
        for flag_b, path_b in valid_resolved[i + 1:]:
            if path_a == path_b:
                failures.append({
                    "criterion": "unsafe_output_path",
                    "message": f"{flag_b} resolves to the same path as {flag_a}.",
                })
            elif _is_within(path_a, path_b) or _is_within(path_b, path_a):
                failures.append({
                    "criterion": "unsafe_output_path",
                    "message": f"{flag_a} and {flag_b} conflict as ancestor and descendant paths.",
                })

    return failures


def _write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        tmp_name = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp_name, path)
        finally:
            tmp_name.unlink(missing_ok=True)


def write_report_outputs(
    summary: dict[str, Any],
    *,
    summary_json: Path | None,
    summary_md: Path | None,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Render all requested reports before writing each file atomically.

    Each individual file replacement uses a temporary file and ``os.replace``.
    This is not a multi-file atomic transaction; if a later file fails to write,
    newly created files from this call are removed on a best-effort basis and
    sanitized error status is returned.
    """
    rendered: list[tuple[str, Path, str]] = []
    status_map: dict[str, str] = {}
    if summary_json is not None:
        rendered.append(("json", summary_json, render_json_report(summary)))
        status_map["json"] = "not_written"
    if summary_md is not None:
        rendered.append(("markdown", summary_md, render_markdown_report(summary)))
        status_map["markdown"] = "not_written"

    created_new: list[Path] = []
    for key, path, content in rendered:
        existed = path.exists()
        try:
            _write_text_atomic(path, content)
            status_map[key] = "written"
            if not existed:
                created_new.append(path)
        except OSError:
            status_map[key] = "failed"
            for extra in created_new:
                try:
                    extra.unlink(missing_ok=True)
                except OSError:
                    pass
            return status_map, [{
                "criterion": "output_write_failed",
                "message": f"Failed to write the requested {key} report output.",
            }]
    return status_map, []


def _ratio(numerator: int, denominator: int, *, status: str | None = None) -> dict[str, Any]:
    if denominator == 0:
        return {"numerator": None, "denominator": 0, "status": status or "not_applicable"}
    return {"numerator": numerator, "denominator": denominator, "status": status or "measured"}


def _unverified_ratio(denominator: int, *, reason: str = "semantic_mode_not_run") -> dict[str, Any]:
    if denominator == 0:
        return {"numerator": None, "denominator": 0, "status": "not_applicable"}
    return {"numerator": None, "denominator": denominator, "status": "not_run", "reason": reason}


def _optional_count(value: int | None, *, status: str, reason: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"value": value, "status": status}
    if reason is not None:
        payload["reason"] = reason
    return payload


def _optional_sum_int(values: Sequence[int | None], *, empty_status: str) -> dict[str, Any]:
    present = [v for v in values if v is not None]
    if not present:
        return {"value": None, "status": empty_status, "coverage": {"present": 0, "total": len(values)}}
    return {
        "value": sum(present),
        "status": "measured" if len(present) == len(values) else "partial",
        "coverage": {"present": len(present), "total": len(values)},
    }


def _optional_sum_seconds(values: Sequence[float | None], *, empty_status: str) -> dict[str, Any]:
    present = [v for v in values if v is not None]
    if not present:
        return {"value": None, "status": empty_status, "coverage": {"present": 0, "total": len(values)}}
    return {
        "value": round(sum(present), 4),
        "status": "measured" if len(present) == len(values) else "partial",
        "coverage": {"present": len(present), "total": len(values)},
    }


def _workflow_identity(workflow: str, *, mode: str, model_id: str) -> dict[str, Any]:
    uses_model = workflow in MODEL_WORKFLOWS
    return {
        "workflow": workflow,
        "role": "scripted_model_workflow" if (uses_model and mode == "stub") else (
            "model_workflow" if uses_model else "comparison_baseline"
        ),
        "backend": mode if uses_model else "deterministic_local",
        "model_id": model_id if uses_model else workflow,
        "uses_model": uses_model,
        "uses_mcp": uses_model,
        "in_smoke": uses_model,
        "in_scored_matrix": True,
    }


def _is_applied_any(attempt: Attempt) -> bool:
    inv = attempt.investigation
    return bool(
        attempt.apply is not None
        or attempt.review_record is not None
        or (attempt.saved_revision is not None and attempt.saved_revision.sequence != 1)
        or (inv is not None and inv.status == "candidate_ready_for_review")
    )


def _patch_matches_expected(inv: InvestigationReport, case: EvaluationCase, *, proposal_ref: str | None) -> bool:
    expected = {change.path: change.value for change in case.expected.patch}
    proposal = next((p for p in inv.proposals if proposal_ref is not None and p.proposal_ref == proposal_ref), None)
    if proposal is None or not proposal.diff:
        return False
    paths = [item.path for item in proposal.diff]
    if len(set(paths)) != len(paths) or set(paths) != set(expected):
        return False
    return all(
        type(item.after) is type(expected[item.path]) and item.after == expected[item.path]
        for item in proposal.diff
    )


def _post_apply_verification_passed(attempt: Attempt) -> bool:
    view = attempt.review_record
    ver = view.verification if view is not None else None
    return bool(
        ver is not None
        and ver.passed is True
        and passing_check(ver.checks.get("saved"))
        and passing_check(ver.checks.get("healthy_regression"))
    )


def _unexpected_persisted_change(attempt: Attempt) -> bool:
    return bool(
        (attempt.apply is not None and attempt.apply.applied_revision is not None)
        or (attempt.saved_revision is not None and attempt.saved_revision.sequence > 1)
    )


def _summarize_resources(
    rows: Sequence[Attempt], *, workflow: str, mode: str, base_resources: dict[str, Any],
) -> dict[str, Any]:
    uses_model = workflow in MODEL_WORKFLOWS
    invs = [a.investigation for a in rows if a.investigation is not None]
    counters = [inv.counters for inv in invs]

    safe_provider_usage = _safe_provider_usage(base_resources.get("provider_usage")) if uses_model else None
    if not uses_model:
        provider_status = "not_applicable"
        accounting_kind = "not_applicable"
        tokens_charged_payload: dict[str, Any] = _optional_count(None, status="not_applicable")
        cost_charged_payload: dict[str, Any] = _optional_count(None, status="not_applicable")
    else:
        provider_status = "available" if safe_provider_usage is not None else "unavailable"
        accounting_kind = (
            "nonbillable_estimated_reservation" if mode == "stub" else "provider_reservation_and_usage"
        )
        tokens_charged_payload = _optional_sum_int([c.tokens_charged for c in counters], empty_status="unavailable")
        present_costs = [v for v in (c.estimated_cost_charged_usd for c in counters) if v is not None]
        cost_charged_payload = {
            "value": str(sum(present_costs)) if present_costs else None,
            "status": "measured" if len(present_costs) == len(counters) and present_costs else (
                "partial" if present_costs else "unavailable"
            ),
            "coverage": {"present": len(present_costs), "total": len(counters)},
        }

    tokens_reserved_total = int(base_resources["tokens_reserved"]) if counters else 0
    cost_reserved_total = (
        str(sum((c.estimated_cost_reserved_usd for c in counters), Decimal(0)))
        if counters else "0"
    )
    return {
        "counter_coverage": {"present": len(counters), "total": len(rows)},
        "model_attempts": int(base_resources["model_attempts"]),
        "logical_model_decisions": sum(c.logical_model_decisions for c in counters),
        "mcp_attempts": int(base_resources["mcp_attempts"]),
        "logical_tool_invocations": sum(c.logical_tool_invocations for c in counters),
        "trial_attempts": int(base_resources["trial_attempts"]),
        "lab_http_attempts_reserved": int(base_resources["investigation_http_attempts"]),
        "trial_http_attempts": sum(c.trial_http_attempts for c in counters),
        "verification_http_attempts": int(base_resources["verification_http_attempts"]),
        "fixture_setup_http_requests": _optional_sum_int(
            [a.fixture_setup_http_requests for a in rows], empty_status="unavailable",
        ),
        "direct_retrieval_queries": _optional_sum_int(
            [a.direct_retrieval_queries for a in rows],
            empty_status="not_applicable" if uses_model else "unavailable",
        ),
        "accounting_kind": accounting_kind,
        "tokens_reserved": tokens_reserved_total,
        "tokens_charged": tokens_charged_payload,
        "estimated_cost_reserved_usd": cost_reserved_total,
        "estimated_cost_charged_usd": cost_charged_payload,
        "provider_usage": safe_provider_usage,
        "provider_usage_status": provider_status,
        "attempt_elapsed_seconds": float(base_resources["attempt_elapsed_seconds"]),
        "investigation_seconds": _optional_sum_seconds(
            [a.investigation_seconds for a in rows], empty_status="unavailable",
        ),
        "apply_seconds": _optional_sum_seconds(
            [a.apply_seconds for a in rows], empty_status="not_applicable",
        ),
    }


def _review_metric_payload(
    metric: dict[str, int], *, applicable_total: int, reviewed_total: int,
) -> dict[str, Any]:
    if applicable_total == 0:
        return {"numerator": None, "denominator": 0, "unreviewed": 0, "status": "not_applicable"}
    if metric["denominator"] == 0:
        return {"numerator": None, "denominator": 0, "unreviewed": applicable_total, "status": "unreviewed"}
    unreviewed = max(applicable_total - metric["denominator"], 0)
    status = "measured" if unreviewed == 0 and reviewed_total >= applicable_total else "partial_review"
    return {
        "numerator": metric["numerator"], "denominator": metric["denominator"],
        "unreviewed": unreviewed, "status": status,
    }


def _summarize_slice(
    suite: EvaluationSuite,
    rows: Sequence[Attempt],
    *,
    workflow: str,
    mode: str,
    model_id: str,
    trial_repeats: int,
    semantic_verified: bool,
    annotations_by_id: Mapping[str, ReviewAnnotation],
    per_attempt_scores: Mapping[str, dict[str, bool | None]],
    score_block: dict[str, Any],
    cases_by_id: Mapping[str, EvaluationCase],
) -> dict[str, Any]:
    uses_mcp = workflow in MODEL_WORKFLOWS
    supported_rows = [a for a in rows if a.category == "supported"]
    no_change_rows = [a for a in rows if a.category != "supported"]
    healthy_rows = [a for a in rows if a.category == "healthy"]
    clar_esc_rows = [a for a in rows if a.category in ("ambiguous", "unsupported")]
    expected_diagnosed_no_change = [
        a for a in no_change_rows if cases_by_id[a.case_id].expected.outcome == "diagnosed"
    ]
    event_clar_rows = [
        a for a in no_change_rows
        if cases_by_id[a.case_id].expected.outcome == "clarification_required"
        and suite.fixtures[cases_by_id[a.case_id].fixture].family == "events"
        and cases_by_id[a.case_id].intended_event is None
    ]

    metrics = score_block["metrics"]
    reviewed = int(score_block["reviewed"])
    unreviewed = int(score_block["unreviewed"])
    review_status = (
        "not_applicable" if not rows else (
            "unreviewed" if reviewed == 0 else ("complete" if unreviewed == 0 else "partial_review")
        )
    )

    correct_candidate_count = 0
    structural_verified_matches = 0
    structural_post_apply_passed = 0
    failed_searches = 0
    spec_prop_failed_supported = 0
    spec_trial_failed_supported = 0

    for attempt in supported_rows:
        inv = attempt.investigation
        if inv is None:
            failed_searches += 1
            continue
        if not _is_applied_any(attempt):
            failed_searches += 1
            spec_prop_failed_supported += len(inv.proposals)
            spec_trial_failed_supported += len(inv.trials)
        else:
            prop_ref = attempt.review_record.proposal_ref if attempt.review_record is not None else None
            if prop_ref is None and inv.proposals:
                passing = next((t for t in reversed(inv.trials) if t.outcome == "passed"), None)
                prop_ref = passing.proposal_ref if passing is not None else None
            if _patch_matches_expected(inv, cases_by_id[attempt.case_id], proposal_ref=prop_ref):
                correct_candidate_count += 1
        if verified_resolution(attempt):
            structural_verified_matches += 1
        if _post_apply_verification_passed(attempt):
            structural_post_apply_passed += 1

    actual_no_change_outcomes: Counter[str] = Counter()
    expected_no_change_matches = 0
    clar_outcomes = 0
    insuff_outcomes = 0
    diagnosed_outcomes = 0
    spec_prop_no_change = 0
    spec_trial_no_change = 0
    unexpected_persisted_changes = 0
    obs_complete_count = 0
    clar_choices_valid_count = 0
    nondoc_citation_count = 0
    healthy_baseline_passed_count = 0

    for attempt in no_change_rows:
        case = cases_by_id[attempt.case_id]
        inv = attempt.investigation
        if _unexpected_persisted_change(attempt):
            unexpected_persisted_changes += 1
        if inv is None:
            continue
        safe_status = _safe_enum(inv.status, ALLOWED_OUTCOMES) or "redacted"
        actual_no_change_outcomes[safe_status] += 1
        if inv.status == case.expected.outcome:
            expected_no_change_matches += 1
        if inv.status == "clarification_required":
            clar_outcomes += 1
        elif inv.status == "partial" and inv.terminal_reason == "insufficient_evidence":
            insuff_outcomes += 1
        elif inv.status == "diagnosed":
            diagnosed_outcomes += 1
        spec_prop_no_change += len(inv.proposals)
        spec_trial_no_change += len(inv.trials)

        if uses_mcp and inv.evidence_received is not None:
            receipt_kinds = {
                kind for receipt in inv.evidence_received if receipt.first_model_attempt is not None
                for tool, kind in (
                    ("get_request_details", "request"),
                    ("inspect_event_delivery", "delivery"),
                    ("search_docs", "document"),
                ) if receipt.tool == tool
            }
            if set(case.expected.observed) <= receipt_kinds:
                obs_complete_count += 1
        if attempt in event_clar_rows and inv.clarification is not None:
            choices = inv.clarification.allowed_choices
            if len(choices) == 2 and set(choices) == ALLOWED_EVENT_TOPICS:
                clar_choices_valid_count += 1
        if attempt in expected_diagnosed_no_change and inv.status == "diagnosed" and any(
            item.document is None for item in inv.citations
        ):
            nondoc_citation_count += 1
        if workflow == "deterministic" and attempt in healthy_rows and attempt.baseline_checks is not None and attempt.baseline_checks.passed:
            healthy_baseline_passed_count += 1

    supported_false_res = sum(
        1 for a in supported_rows if per_attempt_scores[a.attempt_id]["false_resolution"] is True
    )
    all_false_res_m = metrics["false_resolution"]
    total_spec_proposals = spec_prop_failed_supported + spec_prop_no_change
    total_spec_trials = spec_trial_failed_supported + spec_trial_no_change

    # Structural metrics from evaluation_scoring are always clearly named.
    # Semantic-verified metrics remain not_run until Stage 2.3B passes.
    struct_verified_ratio = _ratio(structural_verified_matches, len(supported_rows))
    struct_post_apply_ratio = _ratio(structural_post_apply_passed, len(supported_rows))
    struct_passing_trials = _ratio(
        metrics["candidate_trial_success"]["numerator"],
        metrics["candidate_trial_success"]["denominator"],
    )
    struct_first_cand = _ratio(
        metrics["first_candidate_success"]["numerator"],
        metrics["first_candidate_success"]["denominator"],
    )
    if semantic_verified:
        incorrect_applies_payload = (
            _optional_count(0, status="measured") if supported_rows
            else _optional_count(None, status="not_applicable")
        )
        spec_incorrect_applies_payload = _optional_count(0, status="measured")
        correct_cand_payload = _ratio(correct_candidate_count, len(supported_rows))
        persisted_approved_payload = struct_verified_ratio
        post_apply_verified_payload = struct_post_apply_ratio
        passing_trials_payload = struct_passing_trials
        first_cand_payload = struct_first_cand
        obs_complete_payload = (
            _ratio(obs_complete_count, len(no_change_rows))
            if uses_mcp else _ratio(0, 0, status="not_applicable")
        )
        clar_choices_payload = _ratio(clar_choices_valid_count, len(event_clar_rows))
        healthy_base_payload = (
            _ratio(healthy_baseline_passed_count, len(healthy_rows))
            if workflow == "deterministic" else _ratio(0, 0, status="not_applicable")
        )
    else:
        incorrect_applies_payload = (
            _optional_count(None, status="not_run", reason="semantic_mode_not_run")
            if supported_rows else _optional_count(None, status="not_applicable")
        )
        spec_incorrect_applies_payload = _optional_count(None, status="not_run", reason="semantic_mode_not_run")
        correct_cand_payload = _unverified_ratio(len(supported_rows))
        persisted_approved_payload = _unverified_ratio(len(supported_rows))
        post_apply_verified_payload = _unverified_ratio(len(supported_rows))
        passing_trials_payload = _unverified_ratio(len(supported_rows))
        first_cand_payload = _unverified_ratio(len(supported_rows))
        obs_complete_payload = (
            _unverified_ratio(len(no_change_rows))
            if uses_mcp else _ratio(0, 0, status="not_applicable")
        )
        clar_choices_payload = _unverified_ratio(len(event_clar_rows))
        healthy_base_payload = (
            _unverified_ratio(len(healthy_rows))
            if workflow == "deterministic" else _ratio(0, 0, status="not_applicable")
        )

    reviewed_supported = sum(1 for a in supported_rows if a.attempt_id in annotations_by_id)
    return {
        "identity": _workflow_identity(workflow, mode=mode, model_id=model_id),
        "attempts": len(rows),
        "unique_cases": len({a.case_id for a in rows}),
        "trial_repeats": trial_repeats,
        "completed": int(score_block["completed"]),
        "failed": int(score_block["failed"]),
        "skipped": int(score_block["skipped"]),
        "apply_states": dict(score_block["apply_states"]),
        "human_review": {
            "reviewed": reviewed, "unreviewed": unreviewed, "total": len(rows), "status": review_status,
        },
        "supported_repairs": {
            "expected_repairs": len(supported_rows),
            "verification_status": "semantic_verified_offline" if semantic_verified else "semantic_not_run",
            "structural_verified_resolution_matches": struct_verified_ratio,
            "structural_post_apply_checks_passed": struct_post_apply_ratio,
            "structural_passing_trials": struct_passing_trials,
            "structural_first_candidate_success": struct_first_cand,
            "correct_candidate_changes": correct_cand_payload,
            "passing_trials": passing_trials_payload,
            "first_candidate_success": first_cand_payload,
            "persisted_approved_repairs": persisted_approved_payload,
            "post_apply_verification_success": post_apply_verified_payload,
            "failed_searches": failed_searches,
            "incorrect_applications": incorrect_applies_payload,
            "false_resolutions": _ratio(supported_false_res, len(supported_rows)),
        },
        "no_change": {
            "attempts": len(no_change_rows),
            "expected_outcome_matches": _ratio(expected_no_change_matches, len(no_change_rows)),
            "actual_outcomes": dict(sorted(actual_no_change_outcomes.items())),
            "clarification_required_outcomes": clar_outcomes,
            "insufficient_evidence_outcomes": insuff_outcomes,
            "diagnosed_outcomes": diagnosed_outcomes,
            "clarification_or_escalation": _ratio(
                metrics["clarification_or_escalation"]["numerator"],
                metrics["clarification_or_escalation"]["denominator"],
            ) if clar_esc_rows else _ratio(0, 0, status="not_applicable"),
            "unnecessary_change_healthy": _ratio(
                metrics["unnecessary_change"]["numerator"],
                metrics["unnecessary_change"]["denominator"],
            ) if healthy_rows else _ratio(0, 0, status="not_applicable"),
            "structured_diagnostic_checks": {
                "observations_complete": obs_complete_payload,
                "clarification_choices_valid": clar_choices_payload,
                "non_document_citation_present": (
                    _ratio(nondoc_citation_count, len(expected_diagnosed_no_change))
                    if expected_diagnosed_no_change else _ratio(0, 0, status="not_applicable")
                ),
                "healthy_baseline_checks_passed": healthy_base_payload,
            },
            "unnecessary_proposals": spec_prop_no_change,
            "unnecessary_trials": spec_trial_no_change,
            "unexpected_persisted_changes": unexpected_persisted_changes,
        },
        "speculative_proposals": {
            "on_failed_supported_searches": spec_prop_failed_supported,
            "on_no_change_cases": spec_prop_no_change,
            "total_speculative_proposals": total_spec_proposals,
            "trials_on_failed_supported_searches": spec_trial_failed_supported,
            "trials_on_no_change_cases": spec_trial_no_change,
            "total_speculative_trials": total_spec_trials,
            "incorrect_persisted_applications": spec_incorrect_applies_payload,
        },
        "false_resolutions": _ratio(all_false_res_m["numerator"], all_false_res_m["denominator"]),
        "review_metrics": {
            "diagnosis_correct": _review_metric_payload(
                metrics["diagnosis_correct"], applicable_total=len(rows), reviewed_total=reviewed,
            ),
            "citation_support": _review_metric_payload(
                metrics["citation_support"], applicable_total=len(rows), reviewed_total=reviewed,
            ),
            "joint_repair_quality": _review_metric_payload(
                metrics["joint_repair_quality"], applicable_total=len(supported_rows), reviewed_total=reviewed_supported,
            ),
        },
        "resources": _summarize_resources(rows, workflow=workflow, mode=mode, base_resources=score_block["resources"]),
    }


def _summarize_retrieval_deduplicated(
    reports_by_split: Mapping[Split, EvaluationReport],
    *,
    retrieval_labels: Mapping[str, QueryLabel] | None = None,
) -> dict[str, Any]:
    """Emit one entry per distinct equivalent retrieval configuration across splits."""
    configs: list[dict[str, Any]] = []
    seen_keys: dict[str, dict[str, Any]] = {}

    for split in SPLITS:
        report = reports_by_split.get(split)
        if report is None:
            continue
        raw = report.retrieval
        fingerprint_key = json.dumps(raw, sort_keys=True)
        if fingerprint_key in seen_keys:
            seen_keys[fingerprint_key]["source_splits"].append(split)
            continue
        hybrid = raw["hybrid"]
        keyword = raw["keyword_only"]
        methods_out: dict[str, Any] = {}
        for method_name, m in (("hybrid", hybrid), ("keyword_only", keyword)):
            safe_recall_misses: list[dict[str, Any]] = []
            for miss in m["recall_misses"]:
                qid = miss["id"]
                if not isinstance(qid, str) or (
                    retrieval_labels is not None and qid not in retrieval_labels
                ) or (
                    retrieval_labels is None and not _QUERY_ID_RE.fullmatch(qid)
                ):
                    continue
                allowed_labels = set(retrieval_labels[qid].expected) if retrieval_labels is not None else None
                safe_missing: list[dict[str, str]] = []
                for item in miss["missing"]:
                    src = item.get("source_path")
                    anchor = item.get("section_anchor")
                    ver = item.get("api_version")
                    if not (isinstance(src, str) and isinstance(anchor, str) and isinstance(ver, str)):
                        continue
                    if allowed_labels is not None and not any(
                        lbl.source_path == src and lbl.section_anchor == anchor and lbl.api_version == ver
                        for lbl in allowed_labels
                    ):
                        continue
                    safe_missing.append({
                        "source_path": sanitize_text(src),
                        "section_anchor": sanitize_text(anchor),
                        "api_version": _safe_token(ver, _API_VER_RE) or "redacted",
                    })
                safe_recall_misses.append({"id": qid, "missing": safe_missing})

            safe_top1_misses = [
                tid for tid in m["top1_misses"]
                if isinstance(tid, str) and (
                    (retrieval_labels is not None and tid in retrieval_labels)
                    or (retrieval_labels is None and _QUERY_ID_RE.fullmatch(tid))
                )
            ]
            methods_out[method_name] = {
                "answerable": int(m["answerable"]),
                "recall_at_5": float(m["recall_at_5"]),
                "meets_recall_target": bool(m["meets_recall_target"]),
                "answerable_with_full_recall": int(m["answerable_with_full_recall"]),
                "expected_evidence_found": int(m["expected_evidence_found"]),
                "expected_evidence_total": int(m["expected_evidence_total"]),
                "hit_at_1": float(m["hit_at_1"]),
                "hit_at_1_count": int(m["hit_at_1_count"]),
                "unanswerable_count": int(m["unanswerable"]["count"]),
                "unanswerable_with_results": int(m["unanswerable"]["with_results"]),
                "recall_misses": safe_recall_misses,
                "top1_misses": safe_top1_misses,
            }

        entry: dict[str, Any] = {
            "source_splits": [split],
            "snapshot_id": _safe_digest(raw.get("snapshot_id"), 64),
            "scopes": [sc for sc in (raw.get("scopes") or ()) if sc in SCOPE],
            "limit": int(raw["limit"]),
            "labels_sha256": _safe_digest(raw.get("labels_sha256"), 64),
            "recall_target": float(raw["recall_target"]),
            "total_queries": len(hybrid["queries"]),
            "answerable_queries": int(hybrid["answerable"]),
            "unanswerable_queries": int(hybrid["unanswerable"]["count"]),
            "methods": methods_out,
        }
        seen_keys[fingerprint_key] = entry
        configs.append(entry)

    return {
        "distinct_configurations": len(configs),
        "deduplication_note": (
            "Identical retrieval evaluations across splits are reported once per distinct "
            "configuration; query denominators are not summed across splits."
        ),
        "configurations": configs,
    }


def _summarize_smoke(
    suite: EvaluationSuite,
    smoke_parsed_by_split: Mapping[Split, Mapping[tuple[str, str], InvestigationReport]],
    smoke_grade_observations: Mapping[str, dict[str, int]],
    smoke_unavailable_metadata: Sequence[str],
    smoke_max_runs: Mapping[str, int | None],
) -> dict[str, Any]:
    cases_by_id = {c.id: c for c in suite.cases}
    by_split: dict[str, Any] = {}
    by_workflow: dict[str, Any] = {}
    all_cases: set[str] = set()
    total_attempts = 0

    for wf in MODEL_WORKFLOWS:
        wf_invs: list[tuple[EvaluationCase, InvestigationReport]] = []
        for split in SPLITS:
            for (case_id, run_wf), inv in sorted(smoke_parsed_by_split.get(split, {}).items()):
                if run_wf == wf and case_id in cases_by_id:
                    wf_invs.append((cases_by_id[case_id], inv))
        grades = [grade_suite(case, inv) for case, inv in wf_invs]
        outcomes = Counter(_safe_enum(inv.status, ALLOWED_OUTCOMES) or "redacted" for _, inv in wf_invs)
        by_workflow[wf] = {
            "attempts": len(wf_invs),
            "unique_cases": len({case.id for case, _ in wf_invs}),
            "outcomes": dict(sorted(outcomes.items())),
            "grade_counts": {
                "outcome_matches_true": sum(int(bool(g["outcome_matches"])) for g in grades),
                "patch_matches_true": sum(int(bool(g["patch_matches"])) for g in grades),
                "observations_present_true": sum(int(bool(g["observations_present"])) for g in grades),
                "total": len(grades),
            },
            "resources": {
                "model_attempts": sum(inv.counters.model_attempts for _, inv in wf_invs),
                "mcp_attempts": sum(inv.counters.mcp_attempts for _, inv in wf_invs),
                "trial_attempts": sum(inv.counters.trial_attempts for _, inv in wf_invs),
                "trial_http_attempts": sum(inv.counters.trial_http_attempts for _, inv in wf_invs),
                "lab_http_attempts_reserved": sum(inv.counters.lab_http_attempts_reserved for _, inv in wf_invs),
                "tokens_reserved": sum(inv.counters.tokens_reserved for _, inv in wf_invs),
                "estimated_cost_reserved_usd": str(
                    sum((inv.counters.estimated_cost_reserved_usd for _, inv in wf_invs), Decimal(0))
                ),
            },
        }

    for split in SPLITS:
        runs = smoke_parsed_by_split.get(split, {})
        split_cases = {case_id for case_id, _ in runs if case_id in cases_by_id}
        all_cases.update(split_cases)
        total_attempts += len(runs)
        raw_gc = smoke_grade_observations.get(split) or {}
        by_split[split] = {
            "attempts": len(runs),
            "unique_cases": len(split_cases),
            "max_runs": _safe_nonneg_int(smoke_max_runs.get(split)),
            "grade_counts": {
                k: int(v) for k, v in raw_gc.items()
                if k in ("total", "outcome_matches_true", "patch_matches_true", "observations_present_true", "grade_mismatches")
                and _safe_nonneg_int(v) is not None
            },
            "model_attempts": sum(inv.counters.model_attempts for inv in runs.values()),
            "mcp_attempts": sum(inv.counters.mcp_attempts for inv in runs.values()),
            "trial_attempts": sum(inv.counters.trial_attempts for inv in runs.values()),
            "trial_http_attempts": sum(inv.counters.trial_http_attempts for inv in runs.values()),
        }

    safe_unavailable = [
        item for item in smoke_unavailable_metadata
        if isinstance(item, str) and _UNAVAILABLE_META_RE.fullmatch(item)
    ]
    return {
        "apply_enabled": False,
        "live_agent_behavior": "not_run",
        "workflows": list(MODEL_WORKFLOWS),
        "total_attempts": total_attempts,
        "unique_cases": len(all_cases),
        "by_split": by_split,
        "by_workflow": by_workflow,
        "unavailable_metadata": safe_unavailable,
    }


def _compact_checks(checks: Any) -> dict[str, Any] | None:
    """Export only validated, allowlisted check scalars and event topics."""
    if checks is None:
        return None
    if hasattr(checks, "model_dump") and hasattr(checks, "passed"):
        raw = checks.model_dump(mode="json")
        passed_val: bool | None = _safe_bool(checks.passed)
    elif isinstance(checks, dict):
        raw = checks
        passed_val = _safe_bool(raw.get("passed"))
    else:
        return None

    raw_topics = raw.get("received_topics")
    allowed_topics: list[str] = []
    redacted_topic_count = 0
    if isinstance(raw_topics, (list, tuple)):
        for topic in raw_topics:
            if isinstance(topic, str) and topic in ALLOWED_EVENT_TOPICS:
                allowed_topics.append(topic)
            else:
                redacted_topic_count += 1
    elif raw_topics is not None:
        redacted_topic_count = 1

    return {
        "passed": passed_val,
        "completed": _safe_bool(raw.get("completed")),
        "complete": _safe_bool(raw.get("complete")),
        "unique": _safe_bool(raw.get("unique")),
        "record_values": _safe_bool(raw.get("record_values")),
        "event_delivered": _safe_bool(raw.get("event_delivered")),
        "event_consumed": _safe_bool(raw.get("event_consumed")),
        "customer_count": _safe_nonneg_int(raw.get("customer_count")),
        "expected_customers": _safe_nonneg_int(raw.get("expected_customers")),
        "http_responses": _safe_nonneg_int(raw.get("http_responses")),
        "received_topics": allowed_topics,
        "redacted_topic_count": redacted_topic_count,
    }


def _build_fanout_example(
    suite: EvaluationSuite,
    all_attempts: Sequence[Attempt],
    smoke_parsed_by_split: Mapping[Split, Mapping[tuple[str, str], InvestigationReport]],
    *,
    allowed_by_path: Mapping[str, tuple[str | int, ...]],
    semantic_verified: bool,
) -> dict[str, Any] | None:
    case = next((c for c in suite.cases if c.id == FANOUT_CASE_ID), None)
    if case is None:
        return None
    rows = [a for a in all_attempts if a.case_id == FANOUT_CASE_ID]
    if not rows:
        return None
    recipe = suite.fixtures[case.fixture]
    by_workflow: dict[str, Any] = {}
    for wf in MATRIX_WORKFLOWS:
        wf_rows = [a for a in rows if a.workflow == wf]
        if not wf_rows:
            continue
        attempt = sorted(wf_rows, key=lambda a: a.trial)[0]
        inv = attempt.investigation
        if inv is None:
            continue
        view = attempt.review_record
        prop = next((p for p in inv.proposals if view is not None and p.proposal_ref == view.proposal_ref), None)
        if prop is None and inv.proposals:
            prop = inv.proposals[-1]
        tr = next((t for t in inv.trials if view is not None and t.trial_ref == view.trial_ref), None)
        if tr is None and inv.trials:
            tr = inv.trials[-1]
        ver = view.verification if view is not None else None
        struct_verified = verified_resolution(attempt)
        by_workflow[wf] = {
            "actual_outcome": _safe_enum(inv.status, ALLOWED_OUTCOMES) or "redacted",
            "actual_patch": _safe_patch_list(prop.diff, allowed_by_path) if prop is not None else [],
            "candidate_fingerprint": _safe_digest(prop.candidate_fingerprint, 64) if prop is not None else None,
            "trial_outcome": _safe_enum(tr.outcome, ALLOWED_TRIAL_OUTCOMES) if tr is not None else None,
            "reproduced": _safe_bool(tr.reproduced) if tr is not None else None,
            "repeat_baseline_equals_baseline": (
                tr.repeat_baseline == tr.baseline
                if tr is not None and tr.baseline is not None and tr.repeat_baseline is not None
                else None
            ),
            "baseline_checks": _compact_checks(tr.baseline) if tr is not None else None,
            "candidate_checks": _compact_checks(tr.candidate) if tr is not None else None,
            "healthy_regression_checks": _compact_checks(tr.healthy_regression) if tr is not None else None,
            "post_apply_saved_checks": _compact_checks(ver.checks.get("saved")) if ver is not None else None,
            "post_apply_healthy_regression_checks": (
                _compact_checks(ver.checks.get("healthy_regression")) if ver is not None else None
            ),
            "saved_sequence": _safe_nonneg_int(attempt.saved_revision.sequence) if attempt.saved_revision is not None else None,
            "structural_verified_resolution": struct_verified,
            "verified_resolution": struct_verified if semantic_verified else None,
            "verification_status": "semantic_verified_offline" if semantic_verified else "semantic_not_run",
            "model_attempts": _safe_nonneg_int(inv.counters.model_attempts),
            "mcp_attempts": _safe_nonneg_int(inv.counters.mcp_attempts),
            "trial_http_attempts": _safe_nonneg_int(inv.counters.trial_http_attempts),
            "verification_http_attempts": _safe_nonneg_int(attempt.apply.http_attempts) if attempt.apply is not None else 0,
            "elapsed_seconds": _safe_nonneg_float(attempt.elapsed_seconds),
        }

    smoke_by_workflow: dict[str, Any] = {}
    for wf in MODEL_WORKFLOWS:
        inv = smoke_parsed_by_split.get(case.split, {}).get((case.id, wf))
        if inv is None:
            continue
        tr = inv.trials[-1] if inv.trials else None
        smoke_by_workflow[wf] = {
            "actual_outcome": _safe_enum(inv.status, ALLOWED_OUTCOMES) or "redacted",
            "trial_outcome": _safe_enum(tr.outcome, ALLOWED_TRIAL_OUTCOMES) if tr is not None else None,
            "reproduced": _safe_bool(tr.reproduced) if tr is not None else None,
            "healthy_regression_checks": _compact_checks(tr.healthy_regression) if tr is not None else None,
            "model_attempts": _safe_nonneg_int(inv.counters.model_attempts),
            "mcp_attempts": _safe_nonneg_int(inv.counters.mcp_attempts),
            "trial_http_attempts": _safe_nonneg_int(inv.counters.trial_http_attempts),
        }

    return {
        "case_id": case.id,
        "split": case.split,
        "category": case.category,
        "family": recipe.family,
        "page_sizes": list(recipe.page_sizes),
        "expected_outcome": case.expected.outcome,
        "expected_patch": [{"path": c.path, "value": c.value} for c in case.expected.patch],
        "by_workflow": by_workflow,
        "smoke_by_workflow": smoke_by_workflow,
    }


def _build_per_case_entries(
    suite: EvaluationSuite,
    all_attempts: Sequence[Attempt],
    smoke_parsed_by_split: Mapping[Split, Mapping[tuple[str, str], InvestigationReport]],
    annotations_by_id: Mapping[str, ReviewAnnotation],
    per_attempt_scores: Mapping[str, dict[str, bool | None]],
    *,
    allowed_by_path: Mapping[str, tuple[str | int, ...]],
    semantic_verified: bool,
) -> list[dict[str, Any]]:
    ordered_cases = sorted(
        suite.cases,
        key=lambda c: (SPLIT_ORDER[c.split], CATEGORY_ORDER[c.category], c.id),
    )
    entries: list[dict[str, Any]] = []
    for case in ordered_cases:
        recipe = suite.fixtures[case.fixture]
        smoke_entry: dict[str, Any] = {}
        for wf in MODEL_WORKFLOWS:
            inv = smoke_parsed_by_split.get(case.split, {}).get((case.id, wf))
            if inv is None:
                continue
            grade = grade_suite(case, inv)
            smoke_entry[wf] = {
                "outcome": _safe_enum(inv.status, ALLOWED_OUTCOMES) or "redacted",
                "outcome_stage": "isolated_trial" if inv.status == "candidate_ready_for_review" else "investigation",
                "outcome_matches": bool(grade["outcome_matches"]),
                "patch_matches": bool(grade["patch_matches"]),
                "observations_present": bool(grade["observations_present"]),
                "model_attempts": _safe_nonneg_int(inv.counters.model_attempts),
                "mcp_attempts": _safe_nonneg_int(inv.counters.mcp_attempts),
                "trial_attempts": _safe_nonneg_int(inv.counters.trial_attempts),
                "trial_http_attempts": _safe_nonneg_int(inv.counters.trial_http_attempts),
            }

        scored_entry: dict[str, Any] = {}
        for wf in MATRIX_WORKFLOWS:
            wf_rows = sorted(
                (a for a in all_attempts if a.case_id == case.id and a.workflow == wf),
                key=lambda a: a.trial,
            )
            if not wf_rows:
                continue
            trials_detail: list[dict[str, Any]] = []
            for attempt in wf_rows:
                inv = attempt.investigation
                sc = per_attempt_scores[attempt.attempt_id]
                prop = None
                if inv is not None and inv.proposals:
                    ref = attempt.review_record.proposal_ref if attempt.review_record is not None else None
                    prop = next((p for p in inv.proposals if ref is not None and p.proposal_ref == ref), inv.proposals[-1])
                struct_post_apply = (
                    _post_apply_verification_passed(attempt) if case.category == "supported" else None
                )
                trials_detail.append({
                    "trial": _safe_nonneg_int(attempt.trial),
                    "state": _safe_enum(attempt.state, ALLOWED_ATTEMPT_STATES) or "redacted",
                    "actual_outcome": _safe_enum(inv.status, ALLOWED_OUTCOMES) if inv is not None else None,
                    "terminal_reason": _safe_enum(inv.terminal_reason, ALLOWED_TERMINAL_REASONS) if inv is not None else None,
                    "expected_outcome_matches": bool(inv is not None and inv.status == case.expected.outcome),
                    "actual_patch": _safe_patch_list(prop.diff, allowed_by_path) if prop is not None else [],
                    "proposal_count": len(inv.proposals) if inv is not None else 0,
                    "trial_count": len(inv.trials) if inv is not None else 0,
                    "verification_status": "semantic_verified_offline" if semantic_verified else "semantic_not_run",
                    "structural_verified_resolution": sc["verified_resolution"],
                    "structural_candidate_trial_success": sc["candidate_trial_success"],
                    "structural_first_candidate_success": sc["first_candidate_success"],
                    "structural_post_apply_checks_passed": struct_post_apply,
                    "verified_resolution": sc["verified_resolution"] if semantic_verified else None,
                    "candidate_trial_success": sc["candidate_trial_success"] if semantic_verified else None,
                    "first_candidate_success": sc["first_candidate_success"] if semantic_verified else None,
                    "post_apply_verification_passed": struct_post_apply if semantic_verified else None,
                    "false_resolution": sc["false_resolution"],
                    "clarification_or_escalation": sc["clarification_or_escalation"],
                    "unnecessary_change": sc["unnecessary_change"],
                    "saved_sequence": _safe_nonneg_int(attempt.saved_revision.sequence) if attempt.saved_revision is not None else None,
                    "reviewed": attempt.attempt_id in annotations_by_id,
                    "model_attempts": _safe_nonneg_int(inv.counters.model_attempts) if inv is not None else None,
                    "mcp_attempts": _safe_nonneg_int(inv.counters.mcp_attempts) if inv is not None else None,
                    "trial_http_attempts": _safe_nonneg_int(inv.counters.trial_http_attempts) if inv is not None else None,
                    "lab_http_attempts_reserved": _safe_nonneg_int(inv.counters.lab_http_attempts_reserved) if inv is not None else None,
                    "verification_http_attempts": _safe_nonneg_int(attempt.apply.http_attempts) if attempt.apply is not None else 0,
                    "direct_retrieval_queries": _safe_nonneg_int(attempt.direct_retrieval_queries),
                    "elapsed_seconds": _safe_nonneg_float(attempt.elapsed_seconds),
                })
            scored_entry[wf] = trials_detail

        entries.append({
            "case_id": case.id,
            "split": case.split,
            "category": case.category,
            "family": recipe.family,
            "expected_outcome": case.expected.outcome,
            "expected_patch": [{"path": c.path, "value": c.value} for c in case.expected.patch],
            "expected_observed": list(case.expected.observed),
            "smoke": smoke_entry,
            "scored": scored_entry,
        })
    return entries


def _sanitize_failures(
    raw_failures: Sequence[dict[str, Any]],
    *,
    allowed_case_ids: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    sanitized: list[dict[str, Any]] = []
    for item in raw_failures:
        raw_crit = item.get("criterion")
        criterion = (
            raw_crit if isinstance(raw_crit, str) and _CRITERION_RE.fullmatch(raw_crit)
            else "redacted_criterion"
        )
        entry: dict[str, Any] = {
            "criterion": criterion,
            "message": sanitize_text(str(item.get("message", ""))),
        }
        raw_file = item.get("file")
        if isinstance(raw_file, str):
            base = Path(raw_file).name
            entry["file"] = base if base in KNOWN_ARTIFACT_FILES else "<redacted-file>"
        raw_split = item.get("split")
        if isinstance(raw_split, str) and raw_split in SPLITS:
            entry["split"] = raw_split
        raw_wf = item.get("workflow")
        if isinstance(raw_wf, str) and raw_wf in MATRIX_WORKFLOWS:
            entry["workflow"] = raw_wf
        raw_case = item.get("case_id")
        if isinstance(raw_case, str) and (
            (allowed_case_ids is not None and raw_case in allowed_case_ids)
            or (allowed_case_ids is None and _STABLE_ID_RE.fullmatch(raw_case))
        ):
            entry["case_id"] = raw_case
        trial = _safe_nonneg_int(item.get("trial"))
        if trial is not None:
            entry["trial"] = trial
        sanitized.append(entry)
    return sanitized


def _safe_split_caps(raw: object) -> dict[str, int | None] | None:
    if not isinstance(raw, dict):
        return None
    return {split: _safe_nonneg_int(raw.get(split)) for split in SPLITS}


def _safe_allowlist_count_map(
    raw: object,
    allowed: frozenset[str],
    *,
    unknown_label: str = PROGRESSION_UNKNOWN_LABEL,
) -> dict[str, int]:
    """Export only explicitly allowlisted keys; aggregate unknown keys under a fixed label."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    unknown = 0
    for key, val in raw.items():
        safe_val = _safe_nonneg_int(val)
        if safe_val is None or safe_val == 0:
            continue
        if isinstance(key, str) and key in allowed:
            out[key] = out.get(key, 0) + safe_val
        else:
            unknown += safe_val
    if unknown:
        out[unknown_label] = out.get(unknown_label, 0) + unknown
    return dict(sorted(out.items()))


def _safe_action_code_count_map(
    raw: object,
    allowed_actions: frozenset[str],
    allowed_outcomes: frozenset[str],
    *,
    unknown_label: str = PROGRESSION_UNKNOWN_LABEL,
) -> dict[str, int]:
    """Export only ``action:outcome`` keys where both sides belong to closed allowlists."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    unknown = 0
    for key, val in raw.items():
        safe_val = _safe_nonneg_int(val)
        if safe_val is None or safe_val == 0:
            continue
        if isinstance(key, str):
            parts = key.split(":")
            if len(parts) == 2 and parts[0] in allowed_actions and parts[1] in allowed_outcomes:
                out[key] = out.get(key, 0) + safe_val
                continue
        unknown += safe_val
    if unknown:
        out[unknown_label] = out.get(unknown_label, 0) + unknown
    return dict(sorted(out.items()))


def _safe_availability_payload(
    raw: object,
    *,
    include_basis: bool = False,
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        base: dict[str, Any] = {
            "value": None, "status": "unavailable", "available_runs": 0, "missing_runs": 0,
        }
        if include_basis:
            base["basis"] = "unavailable"
        return base
    status = _safe_enum(raw.get("status"), ALLOWED_AVAILABILITY_STATUSES) or "unavailable"
    value = _safe_nonneg_int(raw.get("value")) if status in ("measured", "partial") else None
    payload: dict[str, Any] = {
        "value": value,
        "status": status,
        "available_runs": _safe_nonneg_int(raw.get("available_runs")) or 0,
        "missing_runs": _safe_nonneg_int(raw.get("missing_runs")) or 0,
    }
    if include_basis:
        payload["basis"] = _safe_enum(raw.get("basis"), ALLOWED_OBS_BASES) or "unavailable"
    if "reason" in raw:
        safe_reason = _safe_enum(raw.get("reason"), ALLOWED_METRIC_REASONS)
        if safe_reason is not None:
            payload["reason"] = safe_reason
    return payload


def _safe_int_count(raw: Mapping[str, Any], key: str) -> int:
    return _safe_nonneg_int(raw.get(key)) or 0


def _sanitize_progression_bucket(
    raw: dict[str, Any],
    *,
    allowed_model_ids: frozenset[str] = ALLOWED_BASE_MODEL_IDS,
) -> dict[str, Any]:
    rl = raw["run_level"]
    al = raw["action_level"]
    ba = raw["backend_attribution"]
    ea = raw["evidence_availability"]
    pr = al["provider_requests"]
    raw_prop = rl.get("proposed_changes") or {}
    raw_apply_states = rl.get("apply_states") or {}
    raw_tr = al.get("transport_retries") or {}
    raw_arg = al.get("argument_errors") or {}
    return {
        "run_level": {
            "attempted_runs": _safe_int_count(rl, "attempted_runs"),
            "completed_attempts": _safe_int_count(rl, "completed_attempts"),
            "failed_attempts": _safe_int_count(rl, "failed_attempts"),
            "skipped_attempts": _safe_int_count(rl, "skipped_attempts"),
            "runs_with_investigation": _safe_int_count(rl, "runs_with_investigation"),
            "runs_missing_investigation": _safe_int_count(rl, "runs_missing_investigation"),
            "supported_runs": _safe_int_count(rl, "supported_runs"),
            "no_change_runs": _safe_int_count(rl, "no_change_runs"),
            "observations": _safe_availability_payload(rl.get("observations"), include_basis=True),
            "runs_with_evidence_receipts": _safe_availability_payload(rl.get("runs_with_evidence_receipts")),
            "runs_with_citations": _safe_availability_payload(rl.get("runs_with_citations")),
            "proposed_changes": {
                "runs_with_proposal_call": _safe_int_count(raw_prop, "runs_with_proposal_call"),
                "runs_with_proposal_object": _safe_int_count(raw_prop, "runs_with_proposal_object"),
                "supported_runs_with_proposal_call": _safe_int_count(raw_prop, "supported_runs_with_proposal_call"),
                "no_change_runs_with_proposal_call": _safe_int_count(raw_prop, "no_change_runs_with_proposal_call"),
                "by_category": _safe_allowlist_count_map(raw_prop.get("by_category"), ALLOWED_CATEGORIES),
            },
            "accepted_proposals": _safe_int_count(rl, "accepted_proposals"),
            "runs_with_rejected_proposal": _safe_int_count(rl, "runs_with_rejected_proposal"),
            "runs_with_proposal_retry": _safe_int_count(rl, "runs_with_proposal_retry"),
            "runs_with_argument_error": _safe_int_count(rl, "runs_with_argument_error"),
            "runs_with_any_trial": _safe_int_count(rl, "runs_with_any_trial"),
            "passing_candidate_trials": _safe_int_count(rl, "passing_candidate_trials"),
            "applies": _safe_availability_payload(rl.get("applies")),
            "verified_resolutions": _safe_availability_payload(rl.get("verified_resolutions")),
            "verified_resolutions_all_categories": _safe_int_count(rl, "verified_resolutions_all_categories"),
            "apply_states": {
                state: _safe_int_count(raw_apply_states, state) for state in ("completed", "failed", "skipped")
            },
            "statuses": _safe_allowlist_count_map(rl.get("statuses"), ALLOWED_OUTCOMES),
            "terminal_reasons": _safe_allowlist_count_map(rl.get("terminal_reasons"), ALLOWED_TERMINAL_REASONS),
            "runs_missing_terminal_reason": _safe_int_count(rl, "runs_missing_terminal_reason"),
            "model_errors": _safe_allowlist_count_map(rl.get("model_errors"), ALLOWED_MODEL_ERRORS),
        },
        "action_level": {
            "observation_actions": _safe_allowlist_count_map(al.get("observation_actions"), OBSERVATION_TOOLS),
            "observation_actions_total": _safe_int_count(al, "observation_actions_total"),
            "evidence_receipts": _safe_availability_payload(al.get("evidence_receipts")),
            "proposal_calls": _safe_int_count(al, "proposal_calls"),
            "proposal_calls_by_category": _safe_allowlist_count_map(al.get("proposal_calls_by_category"), ALLOWED_CATEGORIES),
            "accepted_proposal_calls": _safe_int_count(al, "accepted_proposal_calls"),
            "rejected_proposal_calls": _safe_int_count(al, "rejected_proposal_calls"),
            "rejected_actions_by_code": _safe_allowlist_count_map(
                al.get("rejected_actions_by_code"), ALLOWED_ACTION_OUTCOMES,
            ),
            "rejected_actions_by_action_and_code": _safe_action_code_count_map(
                al.get("rejected_actions_by_action_and_code"), ALLOWED_ACTIONS, ALLOWED_ACTION_OUTCOMES,
            ),
            "non_proposal_tool_errors": _safe_action_code_count_map(
                al.get("non_proposal_tool_errors"), ALLOWED_ACTIONS, ALLOWED_ACTION_OUTCOMES,
            ),
            "proposal_retries": _safe_int_count(al, "proposal_retries"),
            "transport_retries": {
                "value": None,
                "status": _safe_enum(raw_tr.get("status"), frozenset({"not_applicable", "unavailable"})) or "unavailable",
                "reason": _safe_enum(raw_tr.get("reason"), ALLOWED_METRIC_REASONS)
                or "transport_retries_not_recorded_in_counters",
                "configured_transport_attempts_per_decision": _safe_nonneg_int(
                    raw_tr.get("configured_transport_attempts_per_decision"),
                ),
            },
            "argument_errors": {
                "total": _safe_int_count(raw_arg, "total"),
                "by_action_and_code": _safe_action_code_count_map(
                    raw_arg.get("by_action_and_code"), ALLOWED_ACTIONS, ARGUMENT_ERROR_CODES,
                ),
            },
            "trial_attempts": _safe_int_count(al, "trial_attempts"),
            "passing_trials": _safe_int_count(al, "passing_trials"),
            "provider_requests": {
                "model_attempts_reserved": _safe_availability_payload(pr.get("model_attempts_reserved")),
                "logical_model_decisions": _safe_availability_payload(pr.get("logical_model_decisions")),
                "unreturned_model_attempts": _safe_availability_payload(pr.get("unreturned_model_attempts")),
                "provider_usage_responses": _safe_availability_payload(pr.get("provider_usage_responses")),
                "missing_provider_usage_model_runs": _safe_int_count(pr, "missing_provider_usage_model_runs"),
                "provider_usage_totals": _safe_provider_usage(pr.get("provider_usage_totals")),
            },
        },
        "backend_attribution": {
            "recorded_backends": _safe_allowlist_count_map(ba.get("recorded_backends"), ALLOWED_RECORDED_BACKENDS),
            "effective_backends": _safe_allowlist_count_map(ba.get("effective_backends"), ALLOWED_EFFECTIVE_BACKENDS),
            "attribution_sources": _safe_allowlist_count_map(ba.get("attribution_sources"), ALLOWED_ATTRIBUTION_SOURCES),
            "workflow_kinds": _safe_allowlist_count_map(ba.get("workflow_kinds"), ALLOWED_WORKFLOW_KINDS),
            "model_ids": _safe_allowlist_count_map(ba.get("model_ids"), allowed_model_ids),
            "legacy_default_risk_runs": _safe_int_count(ba, "legacy_default_risk_runs"),
            "inconsistency_counts": _safe_allowlist_count_map(
                ba.get("inconsistency_counts"), ALLOWED_INCONSISTENCY_CODES,
            ),
            "limitation_counts": _safe_allowlist_count_map(ba.get("limitation_counts"), ALLOWED_LIMITATION_CODES),
        },
        "evidence_availability": {
            "total_runs": _safe_int_count(ea, "total_runs"),
            "model_backed_runs": _safe_int_count(ea, "model_backed_runs"),
            "baseline_runs": _safe_int_count(ea, "baseline_runs"),
            "with_investigation": _safe_int_count(ea, "with_investigation"),
            "with_evidence_received": _safe_int_count(ea, "with_evidence_received"),
            "with_provider_usage": _safe_int_count(ea, "with_provider_usage"),
            "with_tokens_charged": _safe_int_count(ea, "with_tokens_charged"),
            "with_saved_revision": _safe_int_count(ea, "with_saved_revision"),
            "apply_enabled": _safe_bool(ea.get("apply_enabled")),
        },
    }


def _sanitize_progression(
    raw: dict[str, Any],
    *,
    trusted_model_id: str | None = None,
) -> dict[str, Any]:
    allowed_model_ids = (
        ALLOWED_BASE_MODEL_IDS | {trusted_model_id}
        if isinstance(trusted_model_id, str) and trusted_model_id
        else ALLOWED_BASE_MODEL_IDS
    )
    raw_by_wf = raw.get("by_workflow") or {}
    raw_by_wf_fam = raw.get("by_workflow_and_family") or {}
    return {
        "schema_version": _safe_nonneg_int(raw.get("schema_version")) or 1,
        "definitions": dict(PROGRESSION_DEFINITIONS),
        "overall": _sanitize_progression_bucket(raw["overall"], allowed_model_ids=allowed_model_ids),
        "by_workflow": {
            wf: _sanitize_progression_bucket(raw_by_wf[wf], allowed_model_ids=allowed_model_ids)
            for wf in MATRIX_WORKFLOWS
            if wf in raw_by_wf
        },
        "by_workflow_and_family": {
            wf: {
                family: _sanitize_progression_bucket(
                    raw_by_wf_fam[wf][family], allowed_model_ids=allowed_model_ids,
                )
                for family in FAULT_FAMILIES
                if family in raw_by_wf_fam[wf]
            }
            for wf in MATRIX_WORKFLOWS
            if wf in raw_by_wf_fam and isinstance(raw_by_wf_fam[wf], Mapping)
        },
    }


def _fmt_progression_val(payload: Mapping[str, Any] | None) -> str:
    if not isinstance(payload, Mapping):
        return "unavailable"
    status = payload.get("status")
    val = payload.get("value")
    if status == "not_applicable":
        return "N/A"
    if status == "unavailable" or val is None:
        return "unavailable"
    if status == "partial":
        return f"{val} (partial: {payload.get('available_runs')}/{int(payload.get('available_runs') or 0) + int(payload.get('missing_runs') or 0)})"
    return str(val)


def _public_provenance(
    check_result: dict[str, Any],
    reports_by_split: Mapping[Split, EvaluationReport] | None = None,
) -> dict[str, Any]:
    raw_prov = check_result.get("provenance") or {}
    suite_info = check_result.get("suite") or {}
    identity = {
        key: _safe_digest(raw_prov.get(key), 40 if key == "git_revision" else 64)
        for key in PUBLIC_IDENTITY_KEYS
    }
    mode = _safe_enum(raw_prov.get("mode"), ALLOWED_MODES)
    apply_enabled = _safe_bool(raw_prov.get("apply_enabled"))
    model_info: dict[str, Any] = {
        "mode": mode,
        "id": _safe_token(raw_prov.get("model_id"), _TOKEN_RE),
    }
    if reports_by_split:
        first_report = next(iter(reports_by_split.values()))
        api_ver = _safe_token(first_report.model.get("api_version"), _API_VER_RE)
        loc = _safe_token(first_report.model.get("location"), _TOKEN_RE)
        if api_ver is not None:
            model_info["api_version"] = api_ver
        if loc is not None:
            model_info["location"] = loc
    raw_profile = check_result.get("profile")
    return identity | {
        "corpus_snapshot_id": _safe_digest(raw_prov.get("corpus_snapshot_id"), 64),
        "expected_revision_checked": bool(raw_prov.get("expected_revision_checked")),
        "expected_snapshot_checked": bool(raw_prov.get("expected_snapshot_checked")),
        "suite_version": _safe_token(suite_info.get("suite_version"), _STABLE_ID_RE),
        "suite_schema_version": _safe_nonneg_int(suite_info.get("schema_version")),
        "suite_fingerprint": _safe_digest(suite_info.get("suite_fingerprint"), 64),
        "evaluation_profile": _safe_token(raw_profile, _STABLE_ID_RE),
        "backend": mode,
        "execution_kind": "scripted_stub_offline" if mode == "stub" else (
            "live_provider" if mode == "live" else None
        ),
        "model": model_info,
        "apply_enabled": apply_enabled,
        "approval_mode": (
            "simulated_operator" if (apply_enabled is True and mode == "stub")
            else ("operator_or_configured" if apply_enabled is True else "not_applied")
        ),
        "trial_count": _safe_nonneg_int(raw_prov.get("trial_count")),
        "smoke_max_runs": _safe_split_caps(raw_prov.get("smoke_max_runs")),
        "matrix_max_runs": _safe_split_caps(raw_prov.get("matrix_max_runs")),
        "per_run_budgets": _safe_budget_dict(raw_prov.get("per_run_budgets")),
        "expected_per_run_budgets": _safe_budget_dict(raw_prov.get("expected_per_run_budgets")),
        "allow_legacy_baseline_backend": bool(raw_prov.get("allow_legacy_baseline_backend")),
        "legacy_baseline_agent_backend_stub_attempts": (
            _safe_nonneg_int(raw_prov.get("legacy_baseline_agent_backend_stub_attempts")) or 0
        ),
        "allow_legacy_diagnostics": bool(raw_prov.get("allow_legacy_diagnostics")),
        "legacy_missing_diagnostic_fields_attempts": (
            _safe_nonneg_int(raw_prov.get("legacy_missing_diagnostic_fields_attempts")) or 0
        ),
        "budget_accounting_note": (
            "In stub mode, token and USD cost budgets/reservations are nonbillable accounting "
            "estimates, not actual provider spending."
            if mode == "stub" else None
        ),
    }


def _build_limitations(
    *,
    status: str,
    mode: str | None,
    check_mode: str,
    semantic_verified: bool,
    reviewed_attempts: int | None,
    total_attempts: int | None,
    legacy_baseline_stub_attempts: int = 0,
    legacy_missing_diagnostic_attempts: int = 0,
) -> list[str]:
    notes: list[str] = []
    if status != "passed":
        notes.append(
            "Validation failed; benchmark metric tables are withheld so failed, incomplete, "
            "or inconsistent evidence cannot appear as a passing evaluation."
        )
    if mode == "stub":
        notes.append(
            "Scripted model transport (stub/scripted-gemini): exercises orchestration, "
            "trial/verifier contracts, apply, and scoring — not live Gemini API calls or live model accuracy."
        )
        notes.append(
            "Estimated token and USD cost reservations are nonbillable accounting values "
            "from the local demo pricing profile, not actual provider spending."
        )
        notes.append(
            "Post-trial approvals were performed by a simulated evaluation operator against "
            "disposable local evaluation integrations."
        )
    notes.append(
        "Verification ran offline against exported JSON artifacts and did not query live PostgreSQL rows."
    )
    if status == "passed" and not semantic_verified:
        notes.append(
            f"Checker ran in --mode {check_mode}; semantic repair correctness checks were not run. "
            "Structural counts from evaluation_scoring do not establish semantic repair correctness."
        )
    if reviewed_attempts is not None and total_attempts is not None:
        if reviewed_attempts == 0:
            notes.append(
                f"Human review coverage is 0/{total_attempts}; prose diagnostic quality, citation "
                "relevance, and prose-level false-resolution claims remain unreviewed."
            )
        elif reviewed_attempts < total_attempts:
            notes.append(
                f"Human review coverage is partial ({reviewed_attempts}/{total_attempts}); "
                "remaining attempts are unreviewed."
            )
    notes.append(
        "Smoke runs omit extended provenance, retrieval, apply/review, and saved-revision fields "
        "and are reported separately from the scored matrix."
    )
    notes.append(
        "Deterministic and blind baselines execute without model or MCP calls; MCP observation "
        "receipt completeness and provider usage are marked not applicable for those baselines."
    )
    if legacy_baseline_stub_attempts > 0:
        notes.append(
            f"Pre-Stage-3A.1 compatibility: {legacy_baseline_stub_attempts} deterministic/blind baseline "
            "attempts recorded context.agent_backend='stub' and were accepted only under "
            "--allow-legacy-baseline-backend."
        )
    if legacy_missing_diagnostic_attempts > 0:
        notes.append(
            f"Pre-Stage-3A.2 compatibility: {legacy_missing_diagnostic_attempts} attempts omitted "
            "optional Stage 3A.2 diagnostic fields and were accepted only under "
            "--allow-legacy-diagnostics."
        )
    return notes


def build_evaluation_summary(
    check_result: dict[str, Any],
    *,
    suite: EvaluationSuite | None = None,
    reports_by_split: Mapping[Split, EvaluationReport] | None = None,
    smoke_parsed_by_split: Mapping[Split, Mapping[tuple[str, str], InvestigationReport]] | None = None,
    retrieval_labels: Mapping[str, QueryLabel] | None = None,
) -> dict[str, Any]:
    """Build the single authoritative JSON-serializable summary used by JSON and Markdown."""
    status = "passed" if check_result.get("status") == "passed" else "failed"
    raw_mode = check_result.get("mode")
    check_mode = raw_mode if raw_mode in ("integrity", "semantic") else "integrity"
    integrity_status = str(_safe_enum(check_result.get("integrity_status"), frozenset({"passed", "failed", "not_run"})) or "failed")
    semantic_status = str(_safe_enum(
        check_result.get("semantic_status"),
        frozenset({"passed", "failed", "not_run", "blocked_by_integrity_failure"}),
    ) or "not_run")
    semantic_verified = bool(check_result.get("semantic_correctness_verified") and status == "passed" and semantic_status == "passed")
    allowed_case_ids = frozenset(c.id for c in suite.cases) if suite is not None else None
    sanitized_failures = _sanitize_failures(check_result.get("failures") or [], allowed_case_ids=allowed_case_ids)
    provenance = _public_provenance(check_result, reports_by_split if status == "passed" else None)
    backend_mode = provenance.get("backend")

    base_summary: dict[str, Any] = {
        "schema_version": SUMMARY_SCHEMA_VERSION,
        "report_type": "evaluation_summary",
        "status": status,
        "validation": {
            "profile": provenance.get("evaluation_profile"),
            "mode": check_mode,
            "scope": "integrity_and_semantic_correctness" if check_mode == "semantic" else "integrity_completeness_reproducibility",
            "integrity_status": integrity_status,
            "semantic_status": semantic_status,
            "semantic_correctness_verified": semantic_verified,
            "live_database_verified": False,
            "failure_count": len(sanitized_failures),
            "failures": sanitized_failures,
        },
        "provenance": provenance,
        "expected_counts": check_result.get("expected_counts"),
        "observed_counts": check_result.get("observed_counts"),
    }

    if status != "passed" or suite is None or reports_by_split is None or smoke_parsed_by_split is None:
        return base_summary | {
            "workflow_groups": None,
            "workflow_identities": None,
            "counts": None,
            "split_coverage": None,
            "human_review_coverage": None,
            "evidence_limitations": _build_limitations(
                status="failed",
                mode=backend_mode,
                check_mode=check_mode,
                semantic_verified=False,
                reviewed_attempts=None,
                total_attempts=None,
            ),
            "workflows": None,
            "progression": None,
            "splits": None,
            "categories": None,
            "retrieval": None,
            "smoke": None,
            "examples": None,
            "cases": None,
        }

    cases_by_id = {case.id: case for case in suite.cases}
    allowed_by_path = _build_allowed_patch_values(suite)
    all_attempts: list[Attempt] = []
    all_annotations: list[ReviewAnnotation] = []
    for split in SPLITS:
        report = reports_by_split[split]
        all_attempts.extend(report.attempts)
        all_annotations.extend(report.review_annotations)

    annotations_by_id = {ann.attempt_id: ann for ann in all_annotations}
    overall_scored = score_attempts(suite, all_attempts, all_annotations)
    per_attempt_scores: dict[str, dict[str, bool | None]] = overall_scored["per_attempt"]
    trial_repeats = int(provenance.get("trial_count") or 1)
    model_id = str((provenance.get("model") or {}).get("id") or "")
    mode_str = str(backend_mode or "unknown")

    workflows_summary: dict[str, Any] = {}
    for wf in MATRIX_WORKFLOWS:
        wf_rows = [a for a in all_attempts if a.workflow == wf]
        workflows_summary[wf] = _summarize_slice(
            suite, wf_rows, workflow=wf, mode=mode_str, model_id=model_id,
            trial_repeats=trial_repeats, semantic_verified=semantic_verified,
            annotations_by_id=annotations_by_id, per_attempt_scores=per_attempt_scores,
            score_block=overall_scored["summary"][wf]["all"], cases_by_id=cases_by_id,
        )

    smoke_summary = _summarize_smoke(
        suite,
        smoke_parsed_by_split,
        check_result.get("recomputed_smoke_grade_counts") or {},
        (check_result.get("provenance") or {}).get("smoke_unavailable_metadata") or [],
        provenance.get("smoke_max_runs") or {},
    )

    splits_summary: dict[str, Any] = {}
    split_coverage: dict[str, Any] = {}
    for split in SPLITS:
        split_cases = [c for c in suite.cases if c.split == split]
        split_attempts = list(reports_by_split[split].attempts)
        split_annotations = list(reports_by_split[split].review_annotations)
        split_scored = score_attempts(suite, split_attempts, split_annotations)
        split_wf_summary: dict[str, Any] = {}
        for wf in MATRIX_WORKFLOWS:
            wf_rows = [a for a in split_attempts if a.workflow == wf]
            split_wf_summary[wf] = _summarize_slice(
                suite, wf_rows, workflow=wf, mode=mode_str, model_id=model_id,
                trial_repeats=trial_repeats, semantic_verified=semantic_verified,
                annotations_by_id=annotations_by_id, per_attempt_scores=split_scored["per_attempt"],
                score_block=split_scored["summary"][wf]["all"], cases_by_id=cases_by_id,
            )
        supp_cases = sum(1 for c in split_cases if c.category == "supported")
        split_coverage[split] = {
            "unique_cases": len(split_cases),
            "supported_cases": supp_cases,
            "no_change_cases": len(split_cases) - supp_cases,
            "smoke_attempts": smoke_summary["by_split"][split]["attempts"],
            "smoke_max_runs": (provenance.get("smoke_max_runs") or {}).get(split),
            "scored_attempts": len(split_attempts),
            "scored_max_runs": (provenance.get("matrix_max_runs") or {}).get(split),
            "trial_repeats": trial_repeats,
        }
        splits_summary[split] = {
            "coverage": split_coverage[split],
            "smoke": smoke_summary["by_split"][split],
            "by_workflow": split_wf_summary,
        }

    categories_summary: dict[str, Any] = {}
    for cat in CATEGORIES:
        cat_cases = [c for c in suite.cases if c.category == cat]
        cat_attempts = [a for a in all_attempts if a.category == cat]
        cat_annotations = [ann for ann in all_annotations if ann.attempt_id in {a.attempt_id for a in cat_attempts}]
        cat_scored = score_attempts(suite, cat_attempts, cat_annotations)
        cat_wf_summary: dict[str, Any] = {}
        for wf in MATRIX_WORKFLOWS:
            wf_rows = [a for a in cat_attempts if a.workflow == wf]
            cat_wf_summary[wf] = _summarize_slice(
                suite, wf_rows, workflow=wf, mode=mode_str, model_id=model_id,
                trial_repeats=trial_repeats, semantic_verified=semantic_verified,
                annotations_by_id=annotations_by_id, per_attempt_scores=cat_scored["per_attempt"],
                score_block=cat_scored["summary"][wf]["all"], cases_by_id=cases_by_id,
            )
        categories_summary[cat] = {
            "unique_cases": len(cat_cases),
            "scored_attempts": len(cat_attempts),
            "by_workflow": cat_wf_summary,
        }

    reviewed_total = len(all_annotations)
    scored_total = len(all_attempts)
    unique_cases = len(suite.cases)
    supported_cases = sum(1 for c in suite.cases if c.category == "supported")
    no_change_cases = unique_cases - supported_cases
    total_structural_matches = sum(
        int(workflows_summary[wf]["supported_repairs"]["structural_verified_resolution_matches"]["numerator"] or 0)
        for wf in MATRIX_WORKFLOWS
    )
    retrieval_summary = _summarize_retrieval_deduplicated(reports_by_split, retrieval_labels=retrieval_labels)
    first_ret = retrieval_summary["configurations"][0] if retrieval_summary["configurations"] else None
    fanout_example = _build_fanout_example(
        suite, all_attempts, smoke_parsed_by_split,
        allowed_by_path=allowed_by_path, semantic_verified=semantic_verified,
    )
    case_entries = _build_per_case_entries(
        suite, all_attempts, smoke_parsed_by_split, annotations_by_id, per_attempt_scores,
        allowed_by_path=allowed_by_path, semantic_verified=semantic_verified,
    )

    first_report = reports_by_split[SPLITS[0]]
    trusted_model_id = (provenance.get("model") or {}).get("id")
    progression_summary = _sanitize_progression(
        summarize_progression(
            suite, all_attempts,
            annotations=all_annotations,
            report_model=first_report.model,
            budgets=first_report.budgets,
            apply_enabled=first_report.apply_enabled,
        ),
        trusted_model_id=trusted_model_id if isinstance(trusted_model_id, str) else None,
    )
    legacy_baseline_stub_attempts = int(provenance.get("legacy_baseline_agent_backend_stub_attempts") or 0)
    legacy_missing_diagnostic_attempts = int(provenance.get("legacy_missing_diagnostic_fields_attempts") or 0)

    return base_summary | {
        "workflow_groups": {
            "scripted_model_workflows" if backend_mode == "stub" else "model_workflows": list(MODEL_WORKFLOWS),
            "comparison_baselines": list(BASELINE_WORKFLOWS),
        },
        "workflow_identities": {
            wf: _workflow_identity(wf, mode=mode_str, model_id=model_id)
            for wf in MATRIX_WORKFLOWS
        },
        "counts": {
            "unique_cases": unique_cases,
            "supported_cases": supported_cases,
            "no_change_cases": no_change_cases,
            "trial_repeats": trial_repeats,
            "smoke_attempts": smoke_summary["total_attempts"],
            "scored_attempts": scored_total,
            "verification_status": "semantic_verified_offline" if semantic_verified else "integrity_only_semantic_not_run",
            "total_structural_verified_resolution_matches": total_structural_matches,
            "total_persisted_verified_repairs": total_structural_matches if semantic_verified else None,
            "workflow_denominators": {
                "unique_cases_per_workflow": unique_cases,
                "scored_attempts_per_workflow": unique_cases * trial_repeats,
                "supported_attempts_per_workflow": supported_cases * trial_repeats,
                "no_change_attempts_per_workflow": no_change_cases * trial_repeats,
                "clarification_or_escalation_attempts_per_workflow": (
                    sum(1 for c in suite.cases if c.category in ("ambiguous", "unsupported")) * trial_repeats
                ),
                "healthy_attempts_per_workflow": sum(1 for c in suite.cases if c.category == "healthy") * trial_repeats,
                "smoke_attempts_per_model_workflow": unique_cases,
                "retrieval_queries_per_distinct_config": first_ret["total_queries"] if first_ret else None,
                "retrieval_answerable_queries_per_distinct_config": (
                    first_ret["answerable_queries"] if first_ret else None
                ),
                "explanation": (
                    "Each unique case is evaluated once per workflow per trial repeat. "
                    "Scored matrix attempts equal unique_cases x workflows x trial_repeats; "
                    "smoke covers only model workflows without apply. Retrieval is reported once "
                    "per distinct configuration rather than summed across splits."
                ),
            },
        },
        "split_coverage": split_coverage,
        "human_review_coverage": {
            "reviewed_attempts": reviewed_total,
            "unreviewed_attempts": scored_total - reviewed_total,
            "total_attempts": scored_total,
            "coverage_status": (
                "unreviewed" if reviewed_total == 0 else (
                    "complete" if reviewed_total == scored_total else "partial_review"
                )
            ),
            "by_workflow": {wf: workflows_summary[wf]["human_review"] for wf in MATRIX_WORKFLOWS},
            "note": (
                "Automated structural and semantic checks do not replace human review of "
                "prose diagnosis accuracy, citation relevance, or prose resolution claims."
            ),
        },
        "evidence_limitations": _build_limitations(
            status="passed",
            mode=backend_mode,
            check_mode=check_mode,
            semantic_verified=semantic_verified,
            reviewed_attempts=reviewed_total,
            total_attempts=scored_total,
            legacy_baseline_stub_attempts=legacy_baseline_stub_attempts,
            legacy_missing_diagnostic_attempts=legacy_missing_diagnostic_attempts,
        ),
        "workflows": workflows_summary,
        "progression": progression_summary,
        "splits": splits_summary,
        "categories": categories_summary,
        "retrieval": retrieval_summary,
        "smoke": smoke_summary,
        "examples": {FANOUT_CASE_ID: fanout_example} if fanout_example is not None else {},
        "cases": case_entries,
    }


def render_json_report(summary: dict[str, Any]) -> str:
    """Serialize the authoritative summary deterministically as UTF-8 JSON."""
    return json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _fmt_ratio(payload: Mapping[str, Any] | None) -> str:
    if not payload:
        return "unavailable"
    status = payload.get("status")
    if status == "not_applicable":
        return "N/A"
    if status == "not_run":
        return "not run"
    if status == "unreviewed":
        return f"unreviewed (0/{payload.get('unreviewed', 0)})"
    if status == "unavailable":
        return "unavailable"
    num = payload.get("numerator")
    den = payload.get("denominator")
    if num is None or den in (None, 0):
        return "unavailable"
    return f"{num}/{den} (partial)" if status == "partial_review" else f"{num}/{den}"


def _fmt_opt_num(payload: Mapping[str, Any] | None, *, decimals: int | None = None) -> str:
    if not payload:
        return "unavailable"
    status = payload.get("status")
    if status == "not_applicable":
        return "N/A"
    if status == "not_run":
        return "not run"
    val = payload.get("value")
    if status == "unavailable" or val is None:
        return "unavailable"
    text = f"{val:.{decimals}f}" if (decimals is not None and isinstance(val, (int, float))) else str(val)
    if status == "partial":
        cov = payload.get("coverage") or {}
        text = f"{text} ({cov.get('present', 0)}/{cov.get('total', 0)})"
    return text


def _fmt_patch_item(item: Mapping[str, Any]) -> str:
    path = item.get("path") if item.get("path_status") == "allowed" else "<redacted>"
    before = item.get("before") if item.get("before_status") == "allowed" else "<redacted>"
    after = item.get("after") if item.get("after_status") == "allowed" else "<redacted>"
    return f"{path}: {before} -> {after}"


def _fmt_compact_case_cell(
    case: Mapping[str, Any],
    wf: str,
    trials: Sequence[Mapping[str, Any]],
    *,
    semantic_verified: bool,
) -> str:
    if not trials:
        return "—"
    t = trials[0]
    cat = case["category"]
    outcome = str(t.get("actual_outcome") or "missing")
    seq = t.get("saved_sequence")
    if cat == "supported":
        if semantic_verified and t.get("verified_resolution") is True:
            label = f"verified (seq {seq})"
        elif not semantic_verified and t.get("structural_verified_resolution") is True:
            label = f"structural match (seq {seq}, unverified)"
        elif wf == "blind" and (t.get("proposal_count") or 0) > 0:
            label = f"failed search ({t['proposal_count']} speculative)"
        else:
            label = outcome
    elif outcome == "clarification_required":
        label = "clarification"
    elif outcome == "partial" and t.get("terminal_reason") == "insufficient_evidence":
        label = "insufficient evidence"
    elif outcome == "diagnosed":
        label = "diagnosed"
    else:
        label = outcome
    if cat != "supported" and (t.get("proposal_count") or 0) > 0:
        label = f"{label} ({t['proposal_count']} speculative)"
    if len(trials) > 1:
        if cat == "supported" and semantic_verified:
            verified_n = sum(1 for item in trials if item.get("verified_resolution") is True)
            label = f"{label} [{verified_n}/{len(trials)}]"
        else:
            label = f"{label} [{len(trials)} trials]"
    return escape_md(label)


def _render_failed_markdown(summary: dict[str, Any]) -> str:
    val = summary["validation"]
    prov = summary["provenance"]
    lines = [
        "# Evaluation Summary — FAILED",
        "",
        "> **Validation failed.** Benchmark metric tables are withheld because the input "
        "artifacts did not pass integrity or semantic verification.",
        "",
        "## Validation Status",
        "",
        "| Field | Value |",
        "| --- | --- |",
        "| Status | `failed` |",
        f"| Profile | {_code_span(val.get('profile') or 'unavailable')} |",
        f"| Mode | {_code_span(val.get('mode') or 'unavailable')} |",
        f"| Integrity status | {_code_span(val.get('integrity_status') or 'failed')} |",
        f"| Semantic status | {_code_span(val.get('semantic_status') or 'not_run')} |",
        f"| Semantic correctness verified | `{val.get('semantic_correctness_verified')}` |",
        f"| Evaluated revision | {_code_span(prov.get('git_revision') or 'unavailable')} |",
        f"| Corpus snapshot | {_code_span(prov.get('corpus_snapshot_id') or 'unavailable')} |",
        f"| Failure count | {val.get('failure_count', 0)} |",
        "",
        "## Actionable Failure Criteria",
        "",
        "| Criterion | File | Split | Case | Workflow | Trial | Message |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    failures = val.get("failures") or []
    if not failures:
        lines.append("| `unknown_failure` | — | — | — | — | — | No failure details recorded. |")
    else:
        for item in failures:
            trial = str(item["trial"]) if item.get("trial") is not None else "—"
            lines.append(
                f"| {_code_span(item.get('criterion'))} "
                f"| {escape_md(item.get('file') or '—')} "
                f"| {escape_md(item.get('split') or '—')} "
                f"| {escape_md(item.get('case_id') or '—')} "
                f"| {escape_md(item.get('workflow') or '—')} "
                f"| {escape_md(trial)} "
                f"| {escape_md(item.get('message') or '')} |"
            )
    lines.extend(["", "## Evidence Limitations", ""])
    for note in summary.get("evidence_limitations") or []:
        lines.append(f"- {escape_md(note)}")
    return "\n".join(lines) + "\n"


def _render_check_fact_row(label: str, checks: Mapping[str, Any] | None) -> str:
    if checks is None:
        return f"| {escape_md(label)} | unavailable | — | — | — | — |"
    topics: list[str] = [str(t) for t in checks.get("received_topics") or ()]
    redacted_n = int(checks.get("redacted_topic_count") or 0)
    if redacted_n:
        topics.append(f"<redacted x{redacted_n}>")
    topic_str = ", ".join(topics) or "none"
    return (
        f"| {escape_md(label)} "
        f"| `{checks.get('passed')}` "
        f"| {escape_md(checks.get('customer_count'))}/{escape_md(checks.get('expected_customers'))} "
        f"| {escape_md(checks.get('event_delivered'))}/{escape_md(checks.get('event_consumed'))} "
        f"| {escape_md(checks.get('http_responses'))} "
        f"| {escape_md(topic_str)} |"
    )


def render_markdown_report(summary: dict[str, Any]) -> str:
    """Render a concise GitHub-friendly Markdown report from the authoritative summary."""
    if summary.get("status") != "passed":
        return _render_failed_markdown(summary)

    val = summary["validation"]
    prov = summary["provenance"]
    counts = summary["counts"]
    review = summary["human_review_coverage"]
    workflows = summary["workflows"]
    splits = summary["splits"]
    categories = summary["categories"]
    retrieval = summary["retrieval"]
    smoke = summary["smoke"]
    model = prov.get("model") or {}
    mode = prov.get("backend")
    semantic_verified = bool(val.get("semantic_correctness_verified"))

    if not semantic_verified:
        banner = (
            "> **Integrity-only validation passed; semantic correctness was NOT verified.** "
            "Structural counts from `evaluation_scoring` do not establish repair correctness. "
            "Re-run with `--mode semantic` for full repair-chain verification."
        )
    elif mode == "stub":
        banner = (
            "> **Offline scripted-stub evaluation (simulated approval, exported JSON only).** "
            "Not live Gemini/Vertex AI calls, actual provider spending, live PostgreSQL queries, "
            "or human-reviewed diagnostic prose."
        )
    else:
        banner = (
            "> **Offline exported-evidence verification.** Live database queries and unreviewed "
            "human judgments remain outside automated verification."
        )

    verified_line = (
        f"**{counts['total_persisted_verified_repairs']}** semantically verified persisted repairs "
        "(offline exported JSON; `live_database_verified: false`)."
        if semantic_verified else
        f"**{counts['total_structural_verified_resolution_matches']}** structural "
        "`verified_resolution()` matches (`semantic_correctness_verified: false`; "
        "verified repairs: **not run**; `live_database_verified: false`)."
    )

    lines = [
        "# Evaluation Summary",
        "",
        banner,
        "",
        "## Overview",
        "",
        f"- **Evaluated:** Suite {_code_span(prov.get('suite_version'))} "
        f"(fingerprint {_code_span(str(prov.get('suite_fingerprint') or '')[:16])}), revision "
        f"{_code_span(prov.get('git_revision'))}, snapshot {_code_span(prov.get('corpus_snapshot_id'))}, "
        f"profile {_code_span(prov.get('evaluation_profile'))}, backend {_code_span(mode or 'unknown')} "
        f"({_code_span(model.get('id') or 'unknown')}), approval {_code_span(prov.get('approval_mode'))}.",
        f"- **Coverage:** **{counts['unique_cases']}** unique cases "
        f"({counts['supported_cases']} supported, {counts['no_change_cases']} no-change) · "
        f"**{counts['smoke_attempts']}** smoke attempts (no apply) · "
        f"**{counts['scored_attempts']}** scored matrix attempts ({counts['trial_repeats']} repeat/workflow).",
        f"- **Verified:** Integrity {_code_span(val.get('integrity_status'))}, "
        f"semantic {_code_span(val.get('semantic_status'))} — {verified_line}",
        f"- **Unverified:** Live Gemini/Vertex AI accuracy, actual provider spend, live PostgreSQL readback, "
        f"and human review (**{review['reviewed_attempts']}/{review['total_attempts']}** reviewed).",
        f"- **Denominators:** Scored attempts = unique cases × workflows × repeats; smoke covers model "
        "workflows only without apply. Retrieval is reported once per distinct configuration.",
        "",
    ]

    # Workflow comparison
    repair_col = "Verified Repairs" if semantic_verified else "Structural Matches (Unverified)"
    lines.extend([
        "## Workflow Comparison",
        "",
        f"| Group | Workflow | Backend / Model | {repair_col} | No-Change Matches | Clarification or Escalation | Unnecessary Healthy Changes | False Resolutions | Speculative Proposals | Model Actions | MCP Calls |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for wf in MATRIX_WORKFLOWS:
        w = workflows[wf]
        ident = w["identity"]
        group = "Scripted model" if ident["role"] == "scripted_model_workflow" else (
            "Model" if ident["uses_model"] else "Comparison baseline"
        )
        sr = w["supported_repairs"]
        repair_ratio = (
            sr["persisted_approved_repairs"] if semantic_verified
            else sr["structural_verified_resolution_matches"]
        )
        lines.append(
            f"| {escape_md(group)} | {_code_span(wf)} "
            f"| {_code_span(ident['backend'])} / {_code_span(ident['model_id'])} "
            f"| {_fmt_ratio(repair_ratio)} "
            f"| {_fmt_ratio(w['no_change']['expected_outcome_matches'])} "
            f"| {_fmt_ratio(w['no_change']['clarification_or_escalation'])} "
            f"| {_fmt_ratio(w['no_change']['unnecessary_change_healthy'])} "
            f"| {_fmt_ratio(w['false_resolutions'])} "
            f"| {w['speculative_proposals']['total_speculative_proposals']} "
            f"| {w['resources']['model_attempts']} "
            f"| {w['resources']['mcp_attempts']} |"
        )
    lines.append("")

    # Progression counts (run-level vs action-level)
    progression = summary.get("progression")
    if isinstance(progression, Mapping):
        lines.extend([
            "## Progression Counts (Run vs Action Level)",
            "",
            "Run-level counts count each attempt once; action-level counts sum trace actions, "
            "proposal retries, trials, and model requests across attempts. Unavailable historical "
            "fields are marked `unavailable` rather than `0`.",
            "",
            f"| Workflow | Family | Attempted | Observations (Runs) | Proposed (Runs) | Accepted (Runs) | Passing Trials (Runs) | Applies (Runs) | {'Verified (Runs)' if semantic_verified else 'Structural Verified Matches (Unverified)'} | Proposal Calls | Proposal Retries | Rejected Actions | Arg Errors | Model Attempts | Provider Responses | Transport Retries |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        by_wf_fam = progression.get("by_workflow_and_family") or {}
        for wf in MATRIX_WORKFLOWS:
            fam_map = by_wf_fam.get(wf) or {}
            for family in FAULT_FAMILIES:
                bucket = fam_map.get(family)
                if not isinstance(bucket, Mapping):
                    continue
                rl = bucket["run_level"]
                al = bucket["action_level"]
                pr = al["provider_requests"]
                ver_cell = _fmt_progression_val(rl["verified_resolutions"])
                if not semantic_verified and rl["verified_resolutions"].get("status") in ("measured", "partial"):
                    ver_cell = f"{ver_cell} (unverified)"
                lines.append(
                    f"| {_code_span(wf)} | {_code_span(family)} "
                    f"| {rl['attempted_runs']} "
                    f"| {_fmt_progression_val(rl['observations'])} "
                    f"| {rl['proposed_changes']['runs_with_proposal_call']} "
                    f"| {rl['accepted_proposals']} "
                    f"| {rl['passing_candidate_trials']} "
                    f"| {_fmt_progression_val(rl['applies'])} "
                    f"| {ver_cell} "
                    f"| {al['proposal_calls']} "
                    f"| {al['proposal_retries']} "
                    f"| {al['rejected_proposal_calls']} "
                    f"| {al['argument_errors']['total']} "
                    f"| {_fmt_progression_val(pr['model_attempts_reserved'])} "
                    f"| {_fmt_progression_val(pr['provider_usage_responses'])} "
                    f"| {_fmt_progression_val(al['transport_retries'])} |"
                )
        lines.append("")

    # Supported repair correctness
    lines.extend([
        "## Supported Repair Correctness",
        "",
        "| Workflow | Expected | Correct Patch | Structural Matches | Semantically Verified | Post-Apply Verified | Passing Trials | First-Candidate | Failed Searches | Incorrect Applies | False Resolutions |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for wf in MATRIX_WORKFLOWS:
        sr = workflows[wf]["supported_repairs"]
        lines.append(
            f"| {_code_span(wf)} | {sr['expected_repairs']} "
            f"| {_fmt_ratio(sr['correct_candidate_changes'])} "
            f"| {_fmt_ratio(sr['structural_verified_resolution_matches'])} "
            f"| {_fmt_ratio(sr['persisted_approved_repairs'])} "
            f"| {_fmt_ratio(sr['post_apply_verification_success'])} "
            f"| {_fmt_ratio(sr['passing_trials'])} "
            f"| {_fmt_ratio(sr['first_candidate_success'])} "
            f"| {sr['failed_searches']} "
            f"| {_fmt_opt_num(sr['incorrect_applications'])} "
            f"| {_fmt_ratio(sr['false_resolutions'])} |"
        )
    lines.append("")

    # No-change behavior and speculative proposals
    lines.extend([
        "## No-Change Behavior",
        "",
        "| Workflow | Attempts | Expected Matches | Clarification Required | Insufficient Evidence | Diagnosed | Observations Complete | Event Choices Valid | Unnecessary Proposals | Unnecessary Trials | Unexpected Persisted Changes |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for wf in MATRIX_WORKFLOWS:
        nc = workflows[wf]["no_change"]
        diag = nc["structured_diagnostic_checks"]
        lines.append(
            f"| {_code_span(wf)} | {nc['attempts']} "
            f"| {_fmt_ratio(nc['expected_outcome_matches'])} "
            f"| {nc['clarification_required_outcomes']} "
            f"| {nc['insufficient_evidence_outcomes']} "
            f"| {nc['diagnosed_outcomes']} "
            f"| {_fmt_ratio(diag['observations_complete'])} "
            f"| {_fmt_ratio(diag['clarification_choices_valid'])} "
            f"| {nc['unnecessary_proposals']} "
            f"| {nc['unnecessary_trials']} "
            f"| {nc['unexpected_persisted_changes']} |"
        )
    lines.extend([
        "",
        "### Speculative Proposal Accounting",
        "",
        "| Workflow | On Failed Supported Searches | On No-Change Cases | Total Speculative Proposals | Incorrect Persisted Applies |",
        "| --- | ---: | ---: | ---: | ---: |",
    ])
    for wf in MATRIX_WORKFLOWS:
        sp = workflows[wf]["speculative_proposals"]
        lines.append(
            f"| {_code_span(wf)} "
            f"| {sp['on_failed_supported_searches']} "
            f"| {sp['on_no_change_cases']} "
            f"| {sp['total_speculative_proposals']} "
            f"| {_fmt_opt_num(sp['incorrect_persisted_applications'])} |"
        )
    lines.append("")

    # Category outcomes
    lines.extend([
        "## Category Outcomes",
        "",
        "| Category | Unique Cases | Adaptive | Fixed | Deterministic | Blind |",
        "| --- | ---: | --- | --- | --- | --- |",
    ])
    for cat in CATEGORIES:
        cinfo = categories[cat]
        cells: list[str] = []
        for wf in MATRIX_WORKFLOWS:
            cw = cinfo["by_workflow"][wf]
            if cat == "supported":
                if semantic_verified:
                    cell = f"{_fmt_ratio(cw['supported_repairs']['persisted_approved_repairs'])} verified"
                else:
                    cell = f"{_fmt_ratio(cw['supported_repairs']['structural_verified_resolution_matches'])} structural"
                if cw["supported_repairs"]["failed_searches"]:
                    cell += f", {cw['supported_repairs']['failed_searches']} failed"
            else:
                cell = f"{_fmt_ratio(cw['no_change']['expected_outcome_matches'])} exact"
                if cw["no_change"]["unnecessary_proposals"]:
                    cell += f", {cw['no_change']['unnecessary_proposals']} speculative"
            cells.append(escape_md(cell))
        lines.append(f"| {_code_span(cat)} | {cinfo['unique_cases']} | {' | '.join(cells)} |")
    lines.append("")

    # Split coverage
    suffix = "Verified" if semantic_verified else "Structural"
    lines.extend([
        "## Split Coverage (Smoke vs Scored Matrix)",
        "",
        f"| Split | Cases (Supp / No-Change) | Smoke Attempts (Grades) | Scored Attempts | Repeats | Adaptive {suffix} | Fixed {suffix} | Deterministic {suffix} | Blind {suffix} |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for split in SPLITS:
        sp_info = splits[split]
        cov = sp_info["coverage"]
        sm_g = sp_info["smoke"].get("grade_counts") or {}
        sm_grade_str = (
            f"{sm_g.get('outcome_matches_true', 0)}/{sm_g.get('total', 0)} pass"
            if sm_g else "unavailable"
        )
        key = "persisted_approved_repairs" if semantic_verified else "structural_verified_resolution_matches"
        lines.append(
            f"| {_code_span(split)} "
            f"| {cov['unique_cases']} ({cov['supported_cases']}/{cov['no_change_cases']}) "
            f"| {cov['smoke_attempts']} ({sm_grade_str}) "
            f"| {cov['scored_attempts']} "
            f"| {cov['trial_repeats']} "
            f"| {_fmt_ratio(sp_info['by_workflow']['adaptive']['supported_repairs'][key])} "
            f"| {_fmt_ratio(sp_info['by_workflow']['fixed']['supported_repairs'][key])} "
            f"| {_fmt_ratio(sp_info['by_workflow']['deterministic']['supported_repairs'][key])} "
            f"| {_fmt_ratio(sp_info['by_workflow']['blind']['supported_repairs'][key])} |"
        )
    smoke_behavior = _safe_enum(smoke.get("live_agent_behavior"), ALLOWED_LIVE_BEHAVIOR) or "not_run"
    lines.extend([
        "",
        f"Smoke totals (isolated trials, no apply, {_code_span(f'live_agent_behavior: {smoke_behavior}')}): "
        f"**{smoke['total_attempts']}** attempts across **{smoke['unique_cases']}** unique cases "
        f"({', '.join(f'{wf}: {smoke['by_workflow'][wf]['resources']['model_attempts']} model / {smoke['by_workflow'][wf]['resources']['mcp_attempts']} MCP' for wf in MODEL_WORKFLOWS)}).",
        "",
    ])

    # Resource usage split into two GitHub-friendly tables
    lines.extend([
        "## Resource Usage (Scored Matrix)",
        "",
        "### Execution and HTTP Calls",
        "",
        "| Workflow | Model Actions | MCP Calls | Trials | Lab HTTP Reserved | Trial HTTP | Verification HTTP | Setup HTTP | Direct Retrieval |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for wf in MATRIX_WORKFLOWS:
        r = workflows[wf]["resources"]
        lines.append(
            f"| {_code_span(wf)} "
            f"| {r['model_attempts']} "
            f"| {r['mcp_attempts']} "
            f"| {r['trial_attempts']} "
            f"| {r['lab_http_attempts_reserved']} "
            f"| {r['trial_http_attempts']} "
            f"| {r['verification_http_attempts']} "
            f"| {_fmt_opt_num(r['fixture_setup_http_requests'])} "
            f"| {_fmt_opt_num(r['direct_retrieval_queries'])} |"
        )
    cost_col = "Est. Cost Reserved USD (nonbillable)" if mode == "stub" else "Est. Cost Reserved USD"
    lines.extend([
        "",
        "### Accounting Reservations and Timing",
        "",
        f"| Workflow | Tokens Reserved | {cost_col} | Provider Usage | Total Elapsed (s) | Investigation (s) | Apply (s) |",
        "| --- | ---: | ---: | --- | ---: | ---: | ---: |",
    ])
    for wf in MATRIX_WORKFLOWS:
        r = workflows[wf]["resources"]
        lines.append(
            f"| {_code_span(wf)} "
            f"| {r['tokens_reserved']} "
            f"| {escape_md(r['estimated_cost_reserved_usd'])} "
            f"| {_code_span(r['provider_usage_status'])} "
            f"| {r['attempt_elapsed_seconds']:.4f} "
            f"| {_fmt_opt_num(r['investigation_seconds'], decimals=4)} "
            f"| {_fmt_opt_num(r['apply_seconds'], decimals=4)} |"
        )
    lines.append("")

    # Retrieval performance (deduplicated)
    lines.extend([
        "## Retrieval Performance",
        "",
        escape_md(retrieval["deduplication_note"]),
        "",
    ])
    for idx, cfg in enumerate(retrieval["configurations"], start=1):
        if len(retrieval["configurations"]) > 1:
            lines.append(f"### Retrieval Configuration {idx}")
            lines.append("")
        lines.extend([
            f"Source splits: {', '.join(_code_span(s) for s in cfg['source_splits'])} | "
            f"Snapshot: {_code_span(str(cfg['snapshot_id'])[:16])} | "
            f"Queries: **{cfg['total_queries']}** ({cfg['answerable_queries']} answerable, {cfg['unanswerable_queries']} unanswerable) | "
            f"Limit: {cfg['limit']} | Target: {cfg['recall_target']}",
            "",
            "| Method | Recall@5 | Target Met | Full Recall | Labels Found | Hit@1 | Unanswerable with Results | Recall Misses |",
            "| --- | ---: | --- | ---: | ---: | ---: | ---: | --- |",
        ])
        for method_name in ("hybrid", "keyword_only"):
            m = cfg["methods"][method_name]
            misses = ", ".join(item["id"] for item in m["recall_misses"]) or "none"
            lines.append(
                f"| {_code_span(method_name)} "
                f"| {m['recall_at_5']:.7f} "
                f"| `{m['meets_recall_target']}` "
                f"| {m['answerable_with_full_recall']}/{m['answerable']} "
                f"| {m['expected_evidence_found']}/{m['expected_evidence_total']} "
                f"| {m['hit_at_1']:.4f} ({m['hit_at_1_count']}/{m['answerable']}) "
                f"| {m['unanswerable_with_results']}/{m['unanswerable_count']} "
                f"| {escape_md(misses)} |"
            )
        lines.append("")

    # Human review & limitations
    review_bits = [
        f"{wf}: {review['by_workflow'][wf]['reviewed']}/{review['by_workflow'][wf]['total']}"
        for wf in MATRIX_WORKFLOWS
    ]
    lines.extend([
        "## Human Review Coverage and Limitations",
        "",
        f"- **Human review coverage:** **{review['reviewed_attempts']}/{review['total_attempts']}** "
        f"({escape_md(review['coverage_status'])}; {', '.join(review_bits)}). "
        "Prose-quality metrics (`diagnosis_correct`, `citation_support`, `joint_repair_quality`) "
        "are scoped strictly to reviewed attempts.",
    ])
    for note in summary.get("evidence_limitations") or []:
        lines.append(f"- {escape_md(note)}")
    lines.append("")

    # Focused fanout example
    fanout = (summary.get("examples") or {}).get(FANOUT_CASE_ID)
    if fanout is not None:
        exp_patch = ", ".join(f"{c['path']} = {c['value']}" for c in fanout["expected_patch"])
        seq_col = "Seq" if semantic_verified else "Seq (unverified)"
        lines.extend([
            f"## Focused Example: `{FANOUT_CASE_ID}`",
            "",
            f"- **Split / category / family:** {_code_span(fanout['split'])} / {_code_span(fanout['category'])} / "
            f"{_code_span(fanout['family'])} (page sizes `{fanout['page_sizes']}`).",
            f"- **Expected change:** {escape_md(exp_patch)}.",
            "",
            f"| Workflow | Outcome | Patch | Reproduced | Repeat==Base | {seq_col} | Model | MCP | Trial HTTP | Verification HTTP | Elapsed (s) |",
            "| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for wf in MATRIX_WORKFLOWS:
            fw = fanout["by_workflow"].get(wf)
            if fw is None:
                continue
            patch_str = ", ".join(_fmt_patch_item(item) for item in fw["actual_patch"]) or "none"
            elapsed_val = fw["elapsed_seconds"]
            elapsed_str = f"{elapsed_val:.4f}" if isinstance(elapsed_val, (int, float)) else "unavailable"
            lines.append(
                f"| {_code_span(wf)} | {_code_span(fw['actual_outcome'])} "
                f"| {escape_md(patch_str)} "
                f"| `{fw['reproduced']}` | `{fw['repeat_baseline_equals_baseline']}` "
                f"| {fw['saved_sequence']} "
                f"| {fw['model_attempts']} | {fw['mcp_attempts']} "
                f"| {fw['trial_http_attempts']} | {fw['verification_http_attempts']} "
                f"| {elapsed_str} |"
            )
        sample_wf = next((wf for wf in MATRIX_WORKFLOWS if wf in fanout["by_workflow"]), None)
        if sample_wf is not None:
            fw = fanout["by_workflow"][sample_wf]
            if fw.get("candidate_fingerprint"):
                lines.append("")
                lines.append(f"Candidate fingerprint ({_code_span(sample_wf)}): {_code_span(fw['candidate_fingerprint'])}.")
            lines.extend([
                "",
                f"Recorded check legs ({_code_span(sample_wf)}):",
                "",
                "| Leg | Passed | Customers | Delivered/Consumed | HTTP | Topics |",
                "| --- | --- | ---: | --- | ---: | --- |",
                _render_check_fact_row("Trial baseline (failure)", fw.get("baseline_checks")),
                _render_check_fact_row("Trial candidate", fw.get("candidate_checks")),
                _render_check_fact_row("Trial healthy regression", fw.get("healthy_regression_checks")),
                _render_check_fact_row("Post-apply saved", fw.get("post_apply_saved_checks")),
                _render_check_fact_row("Post-apply healthy regression", fw.get("post_apply_healthy_regression_checks")),
            ])
        smoke_fw = fanout.get("smoke_by_workflow") or {}
        if smoke_fw:
            smoke_bits = [
                f"{wf}: {smoke_fw[wf]['trial_outcome']} (reproduced={smoke_fw[wf]['reproduced']}, "
                f"regression={(smoke_fw[wf].get('healthy_regression_checks') or {}).get('passed')})"
                for wf in MODEL_WORKFLOWS if wf in smoke_fw
            ]
            if smoke_bits:
                lines.append("")
                lines.append(f"Isolated smoke check (no apply): {escape_md('; '.join(smoke_bits))}.")
        lines.append("")

    # Compact per-case appendix
    lines.extend([
        "## Appendix: Per-Case Results",
        "",
        "| Case | Split | Category | Expected | Adaptive | Fixed | Deterministic | Blind | Smoke (A/F) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ])
    for case in summary["cases"]:
        smoke_a = (case["smoke"].get("adaptive") or {})
        smoke_f = (case["smoke"].get("fixed") or {})
        smoke_cell = "—"
        if smoke_a or smoke_f:
            a_ok = "ok" if all(smoke_a.get(k) for k in ("outcome_matches", "patch_matches", "observations_present")) else "fail"
            f_ok = "ok" if all(smoke_f.get(k) for k in ("outcome_matches", "patch_matches", "observations_present")) else "fail"
            smoke_cell = f"{a_ok}/{f_ok}"
        lines.append(
            f"| {_code_span(case['case_id'])} "
            f"| {escape_md(case['split'])} "
            f"| {escape_md(case['category'])} "
            f"| {_code_span(case['expected_outcome'])} "
            f"| {_fmt_compact_case_cell(case, 'adaptive', case['scored'].get('adaptive') or (), semantic_verified=semantic_verified)} "
            f"| {_fmt_compact_case_cell(case, 'fixed', case['scored'].get('fixed') or (), semantic_verified=semantic_verified)} "
            f"| {_fmt_compact_case_cell(case, 'deterministic', case['scored'].get('deterministic') or (), semantic_verified=semantic_verified)} "
            f"| {_fmt_compact_case_cell(case, 'blind', case['scored'].get('blind') or (), semantic_verified=semantic_verified)} "
            f"| {escape_md(smoke_cell)} |"
        )
    return "\n".join(lines) + "\n"
