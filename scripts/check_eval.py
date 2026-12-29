"""Offline integrity, completeness, and reproducibility checker for evaluation artifacts.

Validates saved evaluation report directories against the versioned evaluation suite and
retrieval label manifest without starting services, touching databases, accessing the
network, or running models.

Stage 2.3A / 2.3A.1 scope (default ``stub-matrix`` profile):
- Verifies schema/suite versions, fingerprints, cross-artifact provenance, stub mode,
  model identity, run caps, per-run budgets, reserved and charged counters, trial HTTP
  accounting, and post-apply verification HTTP accounting.
- Verifies complete, unique expected keys for smoke (case_id, workflow) and matrix
  (case_id, workflow, trial) reports, global cross-split matrix attempt_id and
  integration_ref uniqueness, and rejects incomplete, interrupted, in-flight,
  technically failed, or budget-exhausted executions.
- Validates complete retrieval evidence and recomputes deterministic retrieval metrics
  for both ``hybrid`` and ``keyword_only`` against the versioned query manifest.
- Reuses ``load_report()``, ``score_report()``, and ``grade_suite()`` to verify raw
  checkpoint/scored equality and recomputed derived fields and smoke grades.
- Redacts untrusted identifiers, unexpected JSON keys, payloads, and credentials from
  all failure diagnostics.

Does NOT certify full semantic repair correctness (Stage 2.3B) or CI/export wiring
(Stage 2.3C).
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from hashlib import sha256
import json
import math
from pathlib import Path
import re
from typing import Any, TypeGuard

from pydantic import BaseModel, TypeAdapter, ValidationError

from api_debugger.corpus_retrieval import RESULT_LIMIT
from api_debugger.durable_execution import (
    ApplyOutcome, ApprovalRecord, OperationSummary, ReviewProposalView, VerificationRecord,
)
from api_debugger.evaluation_journal import BenchmarkProgress, Cell
from api_debugger.evaluation_run import EvaluationReport, load_report, score_report, suite_fingerprint
from api_debugger.evaluation_scoring import (
    WORKFLOWS as MATRIX_WORKFLOWS, Attempt, ReviewAnnotation, SavedRevision, case_version,
)
from api_debugger.evaluation_suite import (
    SUITE_PATH, EvaluationCase, EvaluationSuite, Split, build_fixture, load_suite,
)
from api_debugger.investigation import (
    AskUser, Counters, DocumentCitation, Evidence, EvidenceReceipt, InvestigationReport,
    RunContext, TraceEntry,
)
from api_debugger.investigation_trial import AppliedChange, Proposal, RunChecks, TrialResult
from api_debugger.lab.cases import SEEDS
from api_debugger.live_probe import LocalAttemptLimits, ModelInputDiagnostic
from api_debugger.phase4_smoke import (
    INTEGRATION, WORKFLOWS as SMOKE_WORKFLOWS, grade_suite, smoke_settings,
)
from api_debugger.retrieval_evaluation import LABELS_PATH, RECALL_TARGET, SCOPE, EvidenceLabel, QueryLabel

SPLITS: tuple[Split, ...] = ("development", "validation", "held-out")
EXPECTED_SPLIT_CASE_COUNTS: dict[Split, int] = {"development": 18, "validation": 6, "held-out": 12}
DERIVED_REPORT_FIELDS = ("summary", "per_attempt", "coverage")
EXPECTED_SMOKE_TOP_KEYS = frozenset({
    "status", "mode", "live_agent_behavior", "suite_version",
    "max_runs", "corpus_snapshot_id", "per_run_limits", "runs",
})
EXPECTED_SMOKE_RUN_KEYS = frozenset({
    "case", "workflow", "split", "fixture", "symptom", "elapsed_seconds",
    "fixture_setup_http_requests", "evidence_refs", "trial_refs", "outcome",
    "outcome_stage", "investigation", "grade",
})
EXPECTED_RETRIEVAL_TOP_KEYS = frozenset({
    "snapshot_id", "scopes", "limit", "labels_sha256", "recall_target", "hybrid", "keyword_only",
})
EXPECTED_RETRIEVAL_METHOD_KEYS = frozenset({
    "queries", "answerable", "recall_at_5", "meets_recall_target",
    "answerable_with_full_recall", "expected_evidence_found", "expected_evidence_total",
    "hit_at_1", "hit_at_1_count", "recall_misses", "top1_misses", "unanswerable",
})
EXPECTED_RETRIEVAL_QUERY_KEYS = frozenset({
    "id", "category", "api_version", "query", "returned_chunk_ids", "evidence_hits", "evidence_total",
})
EXPECTED_RETRIEVAL_UNANSWERABLE_KEYS = frozenset({"count", "with_results", "cases"})
EXPECTED_RETRIEVAL_UNANSWERABLE_CASE_KEYS = frozenset({"id", "returned", "first_result"})
EXPECTED_RETRIEVAL_MISS_KEYS = frozenset({"id", "missing"})
EXPECTED_EVIDENCE_LABEL_KEYS = frozenset({"source_path", "section_anchor", "api_version"})
REQUIRED_IDENTITY_HEX64_FIELDS = (
    "python_source_sha256", "prompt_source_sha256", "suite_manifest_sha256",
    "retrieval_labels_sha256", "evaluation_database",
)
EXPECTED_IDENTITY_KEYS = ("git_revision", *REQUIRED_IDENTITY_HEX64_FIELDS)
SMOKE_UNAVAILABLE_METADATA: tuple[str, ...] = (
    "schema_version", "suite_fingerprint",
    *(f"benchmark.identity.{name}" for name in EXPECTED_IDENTITY_KEYS),
    "model.api_version", "model.location", "model.project_fingerprint",
    "per_run_limits.output_tokens", "per_run_limits.input_token_allowance",
    "per_run_limits.pricing_revision", "per_run_limits.input_usd_per_million",
    "per_run_limits.output_usd_per_million", "per_run_limits.request_timeout_seconds",
    "per_run_limits.verification", "case_version", "fixture_version",
    "retrieval", "apply_and_review_records",
)
TECHNICAL_TERMINAL_REASONS = frozenset({"model_failed", "mcp_setup_failed", "scope_mismatch", "trial_failed"})
BUDGET_TERMINAL_REASONS = frozenset({"budget_exhausted", "deadline_exhausted"})
UNEXPECTED_PARTIAL_REASONS = frozenset({"invalid_action", "repeated_action", "unsupported_claim"})
GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ALLOWED_SCALAR_DIFF_TYPES = (bool, int, type(None))
QUERY_LABELS_ADAPTER = TypeAdapter(list[QueryLabel])
EVIDENCE_LABEL_ADAPTER = TypeAdapter(EvidenceLabel)

_SCHEMA_MODELS: tuple[type[BaseModel], ...] = (
    EvaluationReport, Attempt, ReviewAnnotation, SavedRevision, BenchmarkProgress, Cell,
    InvestigationReport, RunContext, Counters, TraceEntry, Evidence, DocumentCitation,
    EvidenceReceipt, AskUser, ModelInputDiagnostic, Proposal, AppliedChange, RunChecks,
    TrialResult, ApplyOutcome, ApprovalRecord, OperationSummary, VerificationRecord,
    ReviewProposalView, EvidenceLabel, QueryLabel,
)
SAFE_SCHEMA_FIELD_NAMES: frozenset[str] = frozenset().union(
    *(model.model_fields.keys() for model in _SCHEMA_MODELS),
    EXPECTED_SMOKE_TOP_KEYS, EXPECTED_SMOKE_RUN_KEYS, EXPECTED_RETRIEVAL_TOP_KEYS,
    EXPECTED_RETRIEVAL_METHOD_KEYS, EXPECTED_RETRIEVAL_QUERY_KEYS,
    EXPECTED_RETRIEVAL_UNANSWERABLE_KEYS, EXPECTED_RETRIEVAL_UNANSWERABLE_CASE_KEYS,
    EXPECTED_RETRIEVAL_MISS_KEYS, EXPECTED_EVIDENCE_LABEL_KEYS, EXPECTED_IDENTITY_KEYS,
    DERIVED_REPORT_FIELDS, ("saved", "healthy_regression", "failure_reason"),
    ("api_version", "id", "location", "mode", "project_fingerprint"),
    ("model_attempts", "mcp_attempts", "lab_http_attempts", "trials", "tokens",
     "output_tokens", "input_token_allowance", "estimated_cost_usd", "pricing_revision",
     "input_usd_per_million", "output_usd_per_million", "active_seconds",
     "request_timeout_seconds", "transport_attempts_per_decision", "verification"),
)


@dataclass(frozen=True)
class MatrixProfile:
    name: str
    mode: str
    model_id: str
    apply_enabled: bool
    trial_count: int
    smoke_workflows: tuple[str, ...]
    matrix_workflows: tuple[str, ...]
    split_case_counts: dict[Split, int]
    expected_model: dict[str, Any]
    expected_per_run_budgets: dict[str, Any]
    expected_smoke_per_run_limits: dict[str, Any]
    expected_per_request_tokens: int
    expected_per_request_cost: Decimal

    def expected_workflow_model_id(self, workflow: str) -> str:
        return self.model_id if workflow in self.smoke_workflows else workflow

    def expected_smoke_runs(self, split: Split) -> int:
        return self.split_case_counts[split] * len(self.smoke_workflows)

    def expected_matrix_runs(self, split: Split) -> int:
        return self.split_case_counts[split] * len(self.matrix_workflows) * self.trial_count


def build_stub_matrix_profile() -> MatrixProfile:
    settings = smoke_settings(live=False, suite=True)
    limits = LocalAttemptLimits(settings)
    shared: dict[str, Any] = {
        "model_attempts": settings.max_model_turns,
        "mcp_attempts": settings.max_tool_calls,
        "lab_http_attempts": settings.max_lab_http_requests,
        "trials": settings.max_trials,
        "tokens": settings.max_run_tokens,
        "estimated_cost_usd": str(settings.max_estimated_run_cost),
        "active_seconds": settings.max_active_seconds,
        "transport_attempts_per_decision": 1,
    }
    return MatrixProfile(
        name="stub-matrix", mode="stub", model_id=settings.agent_model_id,
        apply_enabled=True, trial_count=1,
        smoke_workflows=tuple(SMOKE_WORKFLOWS), matrix_workflows=tuple(MATRIX_WORKFLOWS),
        split_case_counts=dict(EXPECTED_SPLIT_CASE_COUNTS),
        expected_model={
            "id": settings.agent_model_id, "mode": "stub",
            "api_version": settings.agent_model_api_version,
            "location": settings.google_cloud_location, "project_fingerprint": None,
        },
        expected_per_run_budgets=shared | {
            "output_tokens": settings.max_model_output_tokens,
            "input_token_allowance": settings.probe_input_token_allowance,
            "pricing_revision": settings.probe_pricing_revision,
            "input_usd_per_million": str(settings.probe_input_usd_per_million),
            "output_usd_per_million": str(settings.probe_output_usd_per_million),
            "request_timeout_seconds": settings.probe_request_timeout_seconds,
            "verification": {
                "lab_http_attempts": settings.max_lab_http_requests,
                "active_seconds": settings.max_active_seconds,
            },
        },
        expected_smoke_per_run_limits=dict(shared),
        expected_per_request_tokens=limits.per_request_tokens,
        expected_per_request_cost=limits.per_request_cost,
    )


PROFILES: dict[str, MatrixProfile] = {"stub-matrix": build_stub_matrix_profile()}


@dataclass(frozen=True)
class Failure:
    criterion: str
    message: str
    file: str | None = None
    split: str | None = None
    case_id: str | None = None
    workflow: str | None = None
    trial: int | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"criterion": self.criterion, "message": self.message}
        for key in ("file", "split", "case_id", "workflow", "trial"):
            value = getattr(self, key)
            if value is not None:
                payload[key] = value
        return payload


@dataclass
class SmokeSplitEvidence:
    split: Split
    file: str
    corpus_snapshot_id: str | None = None
    max_runs: int | None = None
    per_run_limits: dict[str, Any] | None = None
    observed_cases: set[str] = field(default_factory=set)
    attempt_count: int = 0
    unique_key_count: int = 0
    outcome_matches_true: int = 0
    patch_matches_true: int = 0
    observations_present_true: int = 0
    grade_mismatches: int = 0


@dataclass
class MatrixSplitEvidence:
    split: Split
    checkpoint_file: str
    scored_file: str
    corpus_snapshot_id: str | None = None
    checkpoint_snapshot_id: str | None = None
    scored_snapshot_id: str | None = None
    identity: dict[str, Any] | None = None
    model: dict[str, Any] | None = None
    max_runs: int | None = None
    per_run_budgets: dict[str, Any] | None = None
    observed_cases: set[str] = field(default_factory=set)
    attempt_count: int = 0
    unique_key_count: int = 0


@dataclass
class RetrievalManifest:
    labels: tuple[QueryLabel, ...]
    labels_by_id: dict[str, QueryLabel]
    answerable_ids: frozenset[str]
    unanswerable_ids: frozenset[str]
    labels_sha256: str


@dataclass
class CheckContext:
    profile: MatrixProfile
    suite: EvaluationSuite
    suite_fingerprint: str
    suite_manifest_sha256: str
    retrieval_manifest: RetrievalManifest
    expected_revision: str | None
    expected_snapshot: str | None
    cases_by_id: dict[str, EvaluationCase]
    cases_by_split: dict[Split, tuple[EvaluationCase, ...]]
    expected_case_versions: dict[str, str]
    expected_fixture_versions: dict[str, str]
    seen_attempt_ids: dict[str, str] = field(default_factory=dict)
    seen_integration_refs: dict[str, str] = field(default_factory=dict)
    failures: list[Failure] = field(default_factory=list)

    def fail(
        self, criterion: str, message: str, *, file: str | None = None,
        split: str | None = None, case_id: str | None = None,
        workflow: str | None = None, trial: int | None = None,
    ) -> None:
        safe_case = case_id if case_id in self.cases_by_id else None
        safe_workflow = workflow if workflow in self.profile.matrix_workflows else None
        safe_trial = trial if isinstance(trial, int) and not isinstance(trial, bool) else None
        self.failures.append(Failure(
            criterion=criterion, message=message, file=file, split=split,
            case_id=safe_case, workflow=safe_workflow, trial=safe_trial,
        ))


def _reject_non_finite_json(value: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {value}")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _load_json_value_strict(path: Path, *, missing_criterion: str) -> tuple[Any, Failure | None]:
    label = path.name
    if not path.exists():
        return None, Failure(missing_criterion, "Required JSON file is missing.", file=label)
    if not path.is_file():
        return None, Failure("invalid_file_type", "Required path is not a regular file.", file=label)
    try:
        raw_text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return None, Failure("malformed_json", "File is not valid UTF-8.", file=label)
    except OSError:
        return None, Failure("unreadable_file", "File could not be read.", file=label)
    try:
        return json.loads(
            raw_text, parse_constant=_reject_non_finite_json, object_pairs_hook=_reject_duplicate_keys,
        ), None
    except json.JSONDecodeError as error:
        return None, Failure(
            "malformed_json", f"Malformed JSON at line {error.lineno}, column {error.colno}.", file=label,
        )
    except ValueError as error:
        return None, Failure("malformed_json", str(error), file=label)


def load_json_strict(path: Path) -> tuple[dict[str, Any] | None, Failure | None]:
    parsed, error = _load_json_value_strict(path, missing_criterion="missing_file")
    if error is not None:
        return None, error
    if not isinstance(parsed, dict):
        return None, Failure("invalid_schema", "Top-level JSON value must be an object.", file=path.name)
    return parsed, None


def strict_json_equal(left: Any, right: Any) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(strict_json_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(strict_json_equal(a, b) for a, b in zip(left, right))
    return bool(left == right)


def _format_safe_scalar(value: Any) -> str | None:
    return json.dumps(value) if isinstance(value, ALLOWED_SCALAR_DIFF_TYPES) else None


def _describe_mismatch(expected: Any, observed: Any) -> str:
    exp_s, obs_s = _format_safe_scalar(expected), _format_safe_scalar(observed)
    if exp_s is not None and obs_s is not None:
        return f"expected {exp_s}, observed {obs_s}"
    if type(expected) is not type(observed):
        return f"expected type {type(expected).__name__}, observed type {type(observed).__name__}"
    return "value differs from expected result"


def collect_diff_paths(expected: Any, observed: Any, prefix: str, *, limit: int = 8) -> list[str]:
    diffs: list[str] = []

    def _walk(exp: Any, obs: Any, path: str) -> None:
        if len(diffs) >= limit:
            return
        if type(exp) is not type(obs):
            diffs.append(f"{path} ({_describe_mismatch(exp, obs)})")
            return
        if isinstance(exp, dict):
            missing = sorted(set(exp) - set(obs))
            extra_count = len(set(obs) - set(exp))
            for key in missing:
                if len(diffs) >= limit:
                    return
                diffs.append(f"{path}.{key} (missing)")
            if extra_count and len(diffs) < limit:
                diffs.append(f"{path} ({extra_count} unexpected key(s))")
            for key in sorted(set(exp) & set(obs)):
                if len(diffs) >= limit:
                    return
                _walk(exp[key], obs[key], f"{path}.{key}")
            return
        if isinstance(exp, list):
            if len(exp) != len(obs):
                diffs.append(f"{path} (expected length {len(exp)}, observed {len(obs)})")
                return
            for idx, (exp_item, obs_item) in enumerate(zip(exp, obs)):
                if len(diffs) >= limit:
                    return
                _walk(exp_item, obs_item, f"{path}[{idx}]")
            return
        if exp != obs:
            diffs.append(f"{path} ({_describe_mismatch(exp, obs)})")

    _walk(expected, observed, prefix)
    return diffs


def is_hex_digest(value: Any, length: int) -> bool:
    return isinstance(value, str) and bool((GIT_SHA_RE if length == 40 else SHA256_RE).fullmatch(value))


def is_non_negative_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def is_non_negative_finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)) and value >= 0


def _parse_decimal(value: Any) -> Decimal | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


def _format_validation_locations(error: ValidationError) -> str:
    locations: list[str] = []
    for item in error.errors()[:5]:
        err_type = str(item.get("type", "validation_error"))
        raw_loc = item.get("loc", ())
        parts: list[str] = []
        for idx, part in enumerate(raw_loc):
            if err_type == "extra_forbidden" and idx == len(raw_loc) - 1:
                parts.append("<unexpected_key>")
            elif isinstance(part, int):
                parts.append(str(part))
            elif isinstance(part, str) and part in SAFE_SCHEMA_FIELD_NAMES:
                parts.append(part)
            else:
                parts.append("<key>")
        loc = ".".join(parts) or "$"
        locations.append(f"{loc} ({err_type})")
    suffix = f" (+{len(error.errors()) - 5} more)" if len(error.errors()) > 5 else ""
    return ", ".join(locations) + suffix


def _check_dict_keys(
    ctx: CheckContext, obj: dict[str, Any], expected: frozenset[str], label: str, *,
    file: str, split: str | None = None, criterion: str = "invalid_schema",
    case_id: str | None = None, workflow: str | None = None, trial: int | None = None,
) -> None:
    missing = sorted(expected - set(obj))
    extra_count = len(set(obj) - expected)
    if missing:
        ctx.fail(
            criterion, f"{label} missing required keys: {', '.join(missing)}.",
            file=file, split=split, case_id=case_id, workflow=workflow, trial=trial,
        )
    if extra_count:
        ctx.fail(
            criterion, f"{label} contains {extra_count} unexpected key(s).",
            file=file, split=split, case_id=case_id, workflow=workflow, trial=trial,
        )


def _check_int_bound(
    ctx: CheckContext, name: str, observed: int, limit: Any, *,
    file: str, split: str, case_id: str, workflow: str, trial: int | None,
    criterion: str = "budget_exhausted",
) -> None:
    if observed < 0:
        ctx.fail("invalid_counters", f"{name} is negative.", file=file, split=split, case_id=case_id, workflow=workflow, trial=trial)
    elif is_non_negative_int(limit) and observed > limit:
        ctx.fail(
            criterion, f"{name} ({observed}) exceeds limit ({limit}).",
            file=file, split=split, case_id=case_id, workflow=workflow, trial=trial,
        )


def _check_decimal_bound(
    ctx: CheckContext, name: str, observed: Decimal, *, max_value: Decimal | None,
    reserved_value: Decimal | None = None, file: str, split: str,
    case_id: str, workflow: str, trial: int | None,
) -> None:
    if not observed.is_finite():
        ctx.fail("invalid_counters", f"{name} must be finite.", file=file, split=split, case_id=case_id, workflow=workflow, trial=trial)
        return
    if observed < Decimal(0):
        ctx.fail("invalid_counters", f"{name} is negative.", file=file, split=split, case_id=case_id, workflow=workflow, trial=trial)
        return
    if reserved_value is not None and reserved_value.is_finite() and observed > reserved_value:
        ctx.fail(
            "accounting_inconsistency", f"{name} exceeds reserved cost.",
            file=file, split=split, case_id=case_id, workflow=workflow, trial=trial,
        )
    if max_value is not None and observed > max_value:
        ctx.fail(
            "budget_exhausted", f"{name} exceeds configured budget.",
            file=file, split=split, case_id=case_id, workflow=workflow, trial=trial,
        )


def _check_trial_accounting(
    ctx: CheckContext, report: InvestigationReport, per_run_budgets: dict[str, Any], *,
    file: str, split: str, case_id: str, workflow: str, trial: int | None,
) -> None:
    lab_limit = per_run_budgets.get("lab_http_attempts")
    for idx, tr in enumerate(report.trials):
        if tr.outcome == "lab_failed":
            ctx.fail("technical_failure", f"trials[{idx}] ended with outcome 'lab_failed'.", file=file, split=split, case_id=case_id, workflow=workflow, trial=trial)
        elif tr.outcome in BUDGET_TERMINAL_REASONS:
            ctx.fail("budget_exhausted", f"trials[{idx}] ended with a budget or deadline exhaustion outcome.", file=file, split=split, case_id=case_id, workflow=workflow, trial=trial)
        _check_int_bound(ctx, f"trials[{idx}].http_attempts", tr.http_attempts, lab_limit, file=file, split=split, case_id=case_id, workflow=workflow, trial=trial)
        legs = (
            ("candidate", tr.candidate),
            ("healthy_regression", tr.healthy_regression),
            ("repeat_baseline", tr.repeat_baseline),
        ) if tr.baseline_reused else (
            ("baseline", tr.baseline),
            ("candidate", tr.candidate),
            ("healthy_regression", tr.healthy_regression),
            ("repeat_baseline", tr.repeat_baseline),
        )
        executed_http = 0
        for leg_name, checks in (
            ("baseline", tr.baseline), ("candidate", tr.candidate),
            ("healthy_regression", tr.healthy_regression), ("repeat_baseline", tr.repeat_baseline),
        ):
            if checks is None:
                continue
            if checks.http_responses < 0 or checks.customer_count < 0 or checks.expected_customers < 0:
                ctx.fail(
                    "invalid_counters", f"trials[{idx}].{leg_name} contains negative counts.",
                    file=file, split=split, case_id=case_id, workflow=workflow, trial=trial,
                )
        for _, checks in legs:
            if checks is not None and checks.http_responses >= 0:
                executed_http += checks.http_responses
        if tr.http_attempts >= 0 and executed_http > tr.http_attempts:
            ctx.fail(
                "accounting_inconsistency",
                f"trials[{idx}].http_attempts ({tr.http_attempts}) is less than executed leg HTTP responses ({executed_http}).",
                file=file, split=split, case_id=case_id, workflow=workflow, trial=trial,
            )


def _check_counters_accounting(
    ctx: CheckContext, report: InvestigationReport, per_run_budgets: dict[str, Any], *,
    file: str, split: str, case_id: str, workflow: str, trial: int | None,
) -> None:
    c = report.counters
    loc: dict[str, Any] = {"file": file, "split": split, "case_id": case_id, "workflow": workflow, "trial": trial}
    _check_int_bound(ctx, "counters.model_attempts", c.model_attempts, per_run_budgets.get("model_attempts"), **loc)
    _check_int_bound(ctx, "counters.logical_model_decisions", c.logical_model_decisions, per_run_budgets.get("model_attempts"), **loc)
    _check_int_bound(ctx, "counters.mcp_attempts", c.mcp_attempts, per_run_budgets.get("mcp_attempts"), **loc)
    _check_int_bound(ctx, "counters.logical_tool_invocations", c.logical_tool_invocations, per_run_budgets.get("mcp_attempts"), **loc)
    _check_int_bound(ctx, "counters.trial_attempts", c.trial_attempts, per_run_budgets.get("trials"), **loc)
    _check_int_bound(ctx, "counters.lab_http_attempts_reserved", c.lab_http_attempts_reserved, per_run_budgets.get("lab_http_attempts"), **loc)
    _check_int_bound(ctx, "counters.trial_http_attempts", c.trial_http_attempts, per_run_budgets.get("lab_http_attempts"), **loc)
    _check_int_bound(ctx, "counters.tokens_reserved", c.tokens_reserved, per_run_budgets.get("tokens"), **loc)

    if c.logical_model_decisions > c.model_attempts:
        ctx.fail("accounting_inconsistency", "counters.logical_model_decisions exceeds counters.model_attempts.", **loc)
    if c.logical_tool_invocations > c.mcp_attempts:
        ctx.fail("accounting_inconsistency", "counters.logical_tool_invocations exceeds counters.mcp_attempts.", **loc)
    if c.trial_attempts != len(report.trials):
        ctx.fail(
            "accounting_inconsistency",
            f"counters.trial_attempts ({c.trial_attempts}) does not match recorded trials ({len(report.trials)}).",
            **loc,
        )
    if c.trial_http_attempts > c.lab_http_attempts_reserved:
        ctx.fail(
            "accounting_inconsistency",
            f"counters.trial_http_attempts ({c.trial_http_attempts}) exceeds lab_http_attempts_reserved ({c.lab_http_attempts_reserved}).",
            **loc,
        )
    trial_http_sum = sum(t.http_attempts for t in report.trials)
    if c.trial_http_attempts != trial_http_sum:
        ctx.fail(
            "accounting_inconsistency",
            f"counters.trial_http_attempts ({c.trial_http_attempts}) does not equal sum of trial http_attempts ({trial_http_sum}).",
            **loc,
        )

    if c.tokens_charged is not None:
        _check_int_bound(ctx, "counters.tokens_charged", c.tokens_charged, per_run_budgets.get("tokens"), **loc)
        if c.tokens_charged > c.tokens_reserved:
            ctx.fail(
                "accounting_inconsistency",
                f"counters.tokens_charged ({c.tokens_charged}) exceeds counters.tokens_reserved ({c.tokens_reserved}).",
                **loc,
            )

    max_cost = _parse_decimal(per_run_budgets.get("estimated_cost_usd"))
    _check_decimal_bound(ctx, "counters.estimated_cost_reserved_usd", c.estimated_cost_reserved_usd, max_value=max_cost, **loc)
    if c.estimated_cost_charged_usd is not None:
        _check_decimal_bound(
            ctx, "counters.estimated_cost_charged_usd", c.estimated_cost_charged_usd,
            max_value=max_cost, reserved_value=c.estimated_cost_reserved_usd, **loc,
        )

    if c.provider_usage is not None and any(val < 0 for val in c.provider_usage.values()):
        ctx.fail("invalid_counters", "counters.provider_usage contains negative values.", **loc)

    if workflow in ctx.profile.smoke_workflows:
        expected_reserved_tokens = c.model_attempts * ctx.profile.expected_per_request_tokens
        expected_reserved_cost = c.model_attempts * ctx.profile.expected_per_request_cost
        if c.model_attempts >= 0 and c.tokens_reserved != expected_reserved_tokens:
            ctx.fail(
                "accounting_inconsistency",
                f"counters.tokens_reserved ({c.tokens_reserved}) does not match expected reservation ({expected_reserved_tokens}).",
                **loc,
            )
        if (
            c.model_attempts >= 0
            and c.estimated_cost_reserved_usd.is_finite()
            and c.estimated_cost_reserved_usd != expected_reserved_cost
        ):
            ctx.fail(
                "accounting_inconsistency",
                "counters.estimated_cost_reserved_usd does not match expected reservation.",
                **loc,
            )
        if c.model_attempts > 0:
            if c.tokens_charged is None:
                ctx.fail("accounting_inconsistency", "counters.tokens_charged is required when model_attempts > 0.", **loc)
            elif c.tokens_charged == 0:
                ctx.fail("accounting_inconsistency", "counters.tokens_charged must be positive when model_attempts > 0.", **loc)
            if c.estimated_cost_charged_usd is None:
                ctx.fail("accounting_inconsistency", "counters.estimated_cost_charged_usd is required when model_attempts > 0.", **loc)
            elif (
                ctx.profile.expected_per_request_cost > Decimal(0)
                and c.estimated_cost_charged_usd.is_finite()
                and c.estimated_cost_charged_usd == Decimal(0)
            ):
                ctx.fail("accounting_inconsistency", "counters.estimated_cost_charged_usd must be positive when model_attempts > 0.", **loc)
    else:
        if (
            c.model_attempts != 0 or c.mcp_attempts != 0 or c.logical_model_decisions != 0
            or c.logical_tool_invocations != 0 or c.tokens_reserved != 0
            or c.estimated_cost_reserved_usd != Decimal(0)
            or c.tokens_charged is not None or c.estimated_cost_charged_usd is not None
            or c.provider_usage is not None
        ):
            ctx.fail("accounting_inconsistency", "Non-model baseline recorded model, MCP, token, cost, or provider usage.", **loc)


def _check_verification_accounting(
    ctx: CheckContext, attempt: Attempt, per_run_budgets: dict[str, Any], *,
    file: str, split: Split,
) -> None:
    loc: dict[str, Any] = {
        "file": file, "split": split, "case_id": attempt.case_id,
        "workflow": attempt.workflow, "trial": attempt.trial,
    }
    ver_cfg = per_run_budgets.get("verification")
    ver_limit = ver_cfg.get("lab_http_attempts") if isinstance(ver_cfg, dict) else None
    apply = attempt.apply
    view = attempt.review_record
    ver = view.verification if view is not None else None
    op = view.latest_operation if view is not None else None

    if apply is not None:
        _check_int_bound(ctx, "apply.http_attempts", apply.http_attempts, ver_limit, **loc)
    if ver is not None:
        _check_int_bound(ctx, "review_record.verification.http_attempts", ver.http_attempts, ver_limit, **loc)
        if apply is not None and apply.http_attempts != ver.http_attempts:
            ctx.fail(
                "accounting_inconsistency",
                f"apply.http_attempts ({apply.http_attempts}) does not match verification.http_attempts ({ver.http_attempts}).",
                **loc,
            )
        checks_http = 0
        for leg_name in ("saved", "healthy_regression"):
            leg = ver.checks.get(leg_name)
            if isinstance(leg, dict) and "http_responses" in leg:
                responses = leg["http_responses"]
                if not is_non_negative_int(responses):
                    ctx.fail("invalid_counters", f"verification.checks.{leg_name}.http_responses must be a non-negative integer.", **loc)
                else:
                    checks_http += responses
        if ver.http_attempts >= 0 and checks_http > ver.http_attempts:
            ctx.fail(
                "accounting_inconsistency",
                f"verification.http_attempts ({ver.http_attempts}) is less than recorded check http_responses ({checks_http}).",
                **loc,
            )
    if op is not None:
        if op.verification_http_limit is not None:
            if not is_non_negative_int(op.verification_http_limit) or op.verification_http_limit == 0:
                ctx.fail("invalid_counters", "latest_operation.verification_http_limit must be a positive integer.", **loc)
            elif is_non_negative_int(ver_limit) and op.verification_http_limit > ver_limit:
                ctx.fail("budget_exhausted", f"latest_operation.verification_http_limit ({op.verification_http_limit}) exceeds limit ({ver_limit}).", **loc)
            elif ver is not None and ver.http_attempts > op.verification_http_limit:
                ctx.fail(
                    "budget_exhausted",
                    f"verification.http_attempts ({ver.http_attempts}) exceeds verification_http_limit ({op.verification_http_limit}).",
                    **loc,
                )
        if op.verification_requests is not None:
            _check_int_bound(ctx, "latest_operation.verification_requests", op.verification_requests, ver_limit, **loc)
            if ver is not None and op.verification_requests != ver.http_attempts:
                ctx.fail(
                    "accounting_inconsistency",
                    f"latest_operation.verification_requests ({op.verification_requests}) does not match verification.http_attempts ({ver.http_attempts}).",
                    **loc,
                )


def check_investigation_execution(
    ctx: CheckContext, report: InvestigationReport, *,
    file: str, split: str, case: EvaluationCase, workflow: str,
    trial: int | None, per_run_budgets: dict[str, Any], expected_snapshot: str | None,
) -> None:
    recipe = ctx.suite.fixtures[case.fixture]
    context = report.context
    loc: dict[str, Any] = {"file": file, "split": split, "case_id": case.id, "workflow": workflow, "trial": trial}

    if expected_snapshot is not None and context.corpus_snapshot_id != expected_snapshot:
        ctx.fail("corpus_snapshot_mismatch", "Investigation context corpus_snapshot_id does not match report snapshot.", **loc)
    if context.agent_backend != ctx.profile.mode:
        ctx.fail("invalid_mode", f"Expected agent_backend {ctx.profile.mode!r}.", **loc)
    expected_model_id = ctx.profile.expected_workflow_model_id(workflow)
    if context.model_id != expected_model_id:
        ctx.fail("invalid_model_identity", f"Expected model_id {expected_model_id!r} for workflow {workflow!r}.", **loc)
    if context.fixture != recipe.family:
        ctx.fail("fixture_mismatch", f"Investigation fixture does not match suite family {recipe.family!r}.", **loc)
    if context.required_api_version != recipe.pagination.api_version:
        ctx.fail("api_version_mismatch", "Investigation required_api_version does not match suite fixture.", **loc)
    if context.expected_event != case.intended_event:
        ctx.fail("expected_event_mismatch", "Investigation expected_event does not match suite case.", **loc)

    if report.model_error is not None:
        ctx.fail("technical_failure", "Investigation recorded a model_error.", **loc)
    reason = report.terminal_reason
    if reason in TECHNICAL_TERMINAL_REASONS:
        ctx.fail("technical_failure", f"Investigation ended with technical terminal_reason {reason!r}.", **loc)
    elif reason in BUDGET_TERMINAL_REASONS:
        ctx.fail("budget_exhausted", f"Investigation ended with {reason!r}.", **loc)
    elif reason in UNEXPECTED_PARTIAL_REASONS:
        ctx.fail("unexpected_terminal_reason", f"Investigation ended with unexpected terminal_reason {reason!r}.", **loc)

    status = report.status
    if status == "candidate_ready_for_review":
        if reason != "candidate_ready":
            ctx.fail("inconsistent_attempt_state", "status 'candidate_ready_for_review' requires terminal_reason 'candidate_ready'.", **loc)
        if not report.trials:
            ctx.fail("inconsistent_attempt_state", "status 'candidate_ready_for_review' requires at least one recorded trial.", **loc)
    elif status == "clarification_required":
        if reason != "clarification_requested" or report.clarification is None:
            ctx.fail("inconsistent_attempt_state", "status 'clarification_required' requires terminal_reason 'clarification_requested' and clarification payload.", **loc)
    elif status == "diagnosed":
        if reason != "diagnosis_accepted":
            ctx.fail("inconsistent_attempt_state", "status 'diagnosed' requires terminal_reason 'diagnosis_accepted'.", **loc)
    elif status == "partial" and reason in ("candidate_ready", "clarification_requested", "diagnosis_accepted"):
        ctx.fail("inconsistent_attempt_state", "status 'partial' is inconsistent with its terminal_reason.", **loc)

    _check_trial_accounting(ctx, report, per_run_budgets, **loc)
    _check_counters_accounting(ctx, report, per_run_budgets, **loc)


def _validate_evidence_label_dict(value: Any) -> EvidenceLabel | None:
    if not isinstance(value, dict) or set(value) != EXPECTED_EVIDENCE_LABEL_KEYS:
        return None
    try:
        parsed = EVIDENCE_LABEL_ADAPTER.validate_python(value)
    except ValidationError:
        return None
    if not parsed.source_path.strip() or not parsed.section_anchor.strip() or not parsed.api_version.strip():
        return None
    return parsed


def _validate_retrieval_method(
    ctx: CheckContext, method: str, section: Any, *,
    file: str, split: Split, limit: int, recall_target: float,
) -> None:
    manifest = ctx.retrieval_manifest
    if not isinstance(section, dict):
        ctx.fail("retrieval_incomplete", f"retrieval.{method} must be an object.", file=file, split=split)
        return
    _check_dict_keys(
        ctx, section, EXPECTED_RETRIEVAL_METHOD_KEYS, f"retrieval.{method}",
        file=file, split=split, criterion="retrieval_incomplete",
    )
    if set(section) != EXPECTED_RETRIEVAL_METHOD_KEYS:
        return

    queries = section["queries"]
    if not isinstance(queries, list):
        ctx.fail("retrieval_incomplete", f"retrieval.{method}.queries must be a list.", file=file, split=split)
        return

    seen_query_ids: set[str] = set()
    query_hits: dict[str, int] = {}
    query_totals: dict[str, int] = {}
    query_returned_len: dict[str, int] = {}

    for idx, entry in enumerate(queries):
        if not isinstance(entry, dict):
            ctx.fail("retrieval_invalid", f"retrieval.{method}.queries[{idx}] must be an object.", file=file, split=split)
            continue
        _check_dict_keys(
            ctx, entry, EXPECTED_RETRIEVAL_QUERY_KEYS, f"retrieval.{method}.queries[{idx}]",
            file=file, split=split, criterion="retrieval_invalid",
        )
        raw_id = entry.get("id")
        if not isinstance(raw_id, str) or raw_id not in manifest.labels_by_id:
            ctx.fail("retrieval_unexpected_query", f"retrieval.{method}.queries[{idx}] references an unexpected query ID.", file=file, split=split)
            continue
        if raw_id in seen_query_ids:
            ctx.fail("retrieval_duplicate_query", f"retrieval.{method}.queries[{idx}] duplicates query '{raw_id}'.", file=file, split=split)
            continue
        seen_query_ids.add(raw_id)
        label = manifest.labels_by_id[raw_id]
        if entry.get("category") != label.category or entry.get("api_version") != label.api_version or entry.get("query") != label.query:
            ctx.fail("retrieval_query_mismatch", f"retrieval.{method}.queries[{idx}] ('{raw_id}') does not match label manifest.", file=file, split=split)
        chunk_ids = entry.get("returned_chunk_ids")
        if not isinstance(chunk_ids, list):
            ctx.fail("retrieval_invalid", f"retrieval.{method}.queries[{idx}].returned_chunk_ids must be a list.", file=file, split=split)
            returned_len = -1
        else:
            returned_len = len(chunk_ids)
            if returned_len > limit:
                ctx.fail("retrieval_invalid", f"retrieval.{method}.queries[{idx}] ('{raw_id}') exceeds retrieval limit ({limit}).", file=file, split=split)
            if any(not is_hex_digest(cid, 64) for cid in chunk_ids):
                ctx.fail("retrieval_invalid", f"retrieval.{method}.queries[{idx}] ('{raw_id}') contains an invalid chunk ID.", file=file, split=split)
            if len(set(chunk_ids)) != returned_len:
                ctx.fail("retrieval_invalid", f"retrieval.{method}.queries[{idx}] ('{raw_id}') contains duplicate chunk IDs.", file=file, split=split)
        query_returned_len[raw_id] = returned_len

        hits = entry.get("evidence_hits")
        total = entry.get("evidence_total")
        expected_total = len(label.expected)
        if not is_non_negative_int(total) or total != expected_total:
            ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.queries[{idx}] ('{raw_id}') evidence_total does not match manifest ({expected_total}).", file=file, split=split)
        if not is_non_negative_int(hits):
            ctx.fail("retrieval_invalid", f"retrieval.{method}.queries[{idx}] ('{raw_id}') evidence_hits must be a non-negative integer.", file=file, split=split)
        else:
            if hits > expected_total:
                ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.queries[{idx}] ('{raw_id}') evidence_hits exceeds evidence_total.", file=file, split=split)
            if expected_total > 0 and returned_len >= 0 and hits > returned_len:
                ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.queries[{idx}] ('{raw_id}') evidence_hits exceeds returned results.", file=file, split=split)
            query_hits[raw_id] = hits
        query_totals[raw_id] = expected_total

    missing_queries = sorted(set(manifest.labels_by_id) - seen_query_ids)
    for qid in missing_queries:
        ctx.fail("retrieval_missing_query", f"retrieval.{method} is missing query '{qid}'.", file=file, split=split)

    unans = section["unanswerable"]
    if not isinstance(unans, dict):
        ctx.fail("retrieval_invalid", f"retrieval.{method}.unanswerable must be an object.", file=file, split=split)
    else:
        _check_dict_keys(
            ctx, unans, EXPECTED_RETRIEVAL_UNANSWERABLE_KEYS, f"retrieval.{method}.unanswerable",
            file=file, split=split, criterion="retrieval_invalid",
        )
        if not is_non_negative_int(unans.get("count")) or unans.get("count") != len(manifest.unanswerable_ids):
            ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.unanswerable.count does not match manifest ({len(manifest.unanswerable_ids)}).", file=file, split=split)
        cases = unans.get("cases")
        if not isinstance(cases, list):
            ctx.fail("retrieval_invalid", f"retrieval.{method}.unanswerable.cases must be a list.", file=file, split=split)
        else:
            seen_unans: set[str] = set()
            recomputed_with_results = 0
            for idx, item in enumerate(cases):
                if not isinstance(item, dict):
                    ctx.fail("retrieval_invalid", f"retrieval.{method}.unanswerable.cases[{idx}] must be an object.", file=file, split=split)
                    continue
                _check_dict_keys(
                    ctx, item, EXPECTED_RETRIEVAL_UNANSWERABLE_CASE_KEYS, f"retrieval.{method}.unanswerable.cases[{idx}]",
                    file=file, split=split, criterion="retrieval_invalid",
                )
                uid = item.get("id")
                if not isinstance(uid, str) or uid not in manifest.unanswerable_ids:
                    ctx.fail("retrieval_unexpected_query", f"retrieval.{method}.unanswerable.cases[{idx}] references an unexpected query ID.", file=file, split=split)
                    continue
                if uid in seen_unans:
                    ctx.fail("retrieval_duplicate_query", f"retrieval.{method}.unanswerable.cases[{idx}] duplicates query '{uid}'.", file=file, split=split)
                    continue
                seen_unans.add(uid)
                returned = item.get("returned")
                if not is_non_negative_int(returned) or returned > limit:
                    ctx.fail("retrieval_invalid", f"retrieval.{method}.unanswerable.cases[{idx}] ('{uid}') returned count is invalid.", file=file, split=split)
                else:
                    if uid in query_returned_len and query_returned_len[uid] >= 0 and returned != query_returned_len[uid]:
                        ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.unanswerable ('{uid}') returned count differs from queries.", file=file, split=split)
                    if returned > 0:
                        recomputed_with_results += 1
                        if _validate_evidence_label_dict(item.get("first_result")) is None:
                            ctx.fail("retrieval_invalid", f"retrieval.{method}.unanswerable ('{uid}') first_result is invalid.", file=file, split=split)
                    elif item.get("first_result") is not None:
                        ctx.fail("retrieval_invalid", f"retrieval.{method}.unanswerable ('{uid}') first_result must be null when returned is 0.", file=file, split=split)
            for uid in sorted(manifest.unanswerable_ids - seen_unans):
                ctx.fail("retrieval_missing_query", f"retrieval.{method}.unanswerable is missing query '{uid}'.", file=file, split=split)
            if not is_non_negative_int(unans.get("with_results")) or unans.get("with_results") != recomputed_with_results:
                ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.unanswerable.with_results does not match cases.", file=file, split=split)

    recall_misses = section["recall_misses"]
    seen_recall_miss_ids: set[str] = set()
    recall_misses_valid = isinstance(recall_misses, list)
    if not recall_misses_valid:
        ctx.fail("retrieval_invalid", f"retrieval.{method}.recall_misses must be a list.", file=file, split=split)
    else:
        for idx, item in enumerate(recall_misses):
            if not isinstance(item, dict):
                ctx.fail("retrieval_invalid", f"retrieval.{method}.recall_misses[{idx}] must be an object.", file=file, split=split)
                continue
            _check_dict_keys(
                ctx, item, EXPECTED_RETRIEVAL_MISS_KEYS, f"retrieval.{method}.recall_misses[{idx}]",
                file=file, split=split, criterion="retrieval_invalid",
            )
            mid = item.get("id")
            if not isinstance(mid, str) or mid not in manifest.answerable_ids:
                ctx.fail("retrieval_unexpected_query", f"retrieval.{method}.recall_misses[{idx}] references an unexpected query ID.", file=file, split=split)
                continue
            if mid in seen_recall_miss_ids:
                ctx.fail("retrieval_duplicate_query", f"retrieval.{method}.recall_misses[{idx}] duplicates query '{mid}'.", file=file, split=split)
                continue
            seen_recall_miss_ids.add(mid)
            missing_items = item.get("missing")
            expected_labels = set(manifest.labels_by_id[mid].expected)
            if not isinstance(missing_items, list) or not missing_items:
                ctx.fail("retrieval_invalid", f"retrieval.{method}.recall_misses ('{mid}') missing list must be non-empty.", file=file, split=split)
                continue
            parsed_missing: set[EvidenceLabel] = set()
            for m_item in missing_items:
                parsed = _validate_evidence_label_dict(m_item)
                if parsed is None or parsed not in expected_labels or parsed in parsed_missing:
                    ctx.fail("retrieval_invalid", f"retrieval.{method}.recall_misses ('{mid}') contains an invalid or duplicate label.", file=file, split=split)
                else:
                    parsed_missing.add(parsed)
            if mid in query_hits and len(missing_items) != len(expected_labels) - query_hits[mid]:
                ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.recall_misses ('{mid}') length does not match missed evidence count.", file=file, split=split)

    top1_misses = section["top1_misses"]
    seen_top1_ids: set[str] = set()
    if not isinstance(top1_misses, list):
        ctx.fail("retrieval_invalid", f"retrieval.{method}.top1_misses must be a list.", file=file, split=split)
    else:
        for idx, tid in enumerate(top1_misses):
            if not isinstance(tid, str) or tid not in manifest.answerable_ids:
                ctx.fail("retrieval_unexpected_query", f"retrieval.{method}.top1_misses[{idx}] references an unexpected query ID.", file=file, split=split)
            elif tid in seen_top1_ids:
                ctx.fail("retrieval_duplicate_query", f"retrieval.{method}.top1_misses[{idx}] duplicates query '{tid}'.", file=file, split=split)
            else:
                seen_top1_ids.add(tid)

    answerable_count = len(manifest.answerable_ids)
    expected_ev_total = sum(len(manifest.labels_by_id[qid].expected) for qid in manifest.answerable_ids)
    if not is_non_negative_int(section["answerable"]) or section["answerable"] != answerable_count:
        ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.answerable does not match manifest ({answerable_count}).", file=file, split=split)
    if not is_non_negative_int(section["expected_evidence_total"]) or section["expected_evidence_total"] != expected_ev_total:
        ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.expected_evidence_total does not match manifest ({expected_ev_total}).", file=file, split=split)

    if len(query_hits) == len(manifest.labels_by_id):
        expected_recall_miss_ids = {qid for qid in manifest.answerable_ids if query_hits[qid] < query_totals[qid]}
        if recall_misses_valid and seen_recall_miss_ids != expected_recall_miss_ids:
            ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.recall_misses IDs do not match queries with missing evidence.", file=file, split=split)
        must_miss_top1 = {qid for qid in manifest.answerable_ids if query_hits[qid] == 0 or query_returned_len.get(qid, 0) == 0}
        if isinstance(top1_misses, list) and not must_miss_top1 <= seen_top1_ids:
            ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.top1_misses omits answerable queries with zero hits.", file=file, split=split)

        recomputed_found = sum(query_hits[qid] for qid in manifest.answerable_ids)
        recomputed_full = answerable_count - len(expected_recall_miss_ids)
        recomputed_recall = float(
            sum(Fraction(query_hits[qid], query_totals[qid]) for qid in manifest.answerable_ids) / answerable_count
        )
        if not is_non_negative_int(section["expected_evidence_found"]) or section["expected_evidence_found"] != recomputed_found:
            ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.expected_evidence_found does not match per-query sum ({recomputed_found}).", file=file, split=split)
        if not is_non_negative_int(section["answerable_with_full_recall"]) or section["answerable_with_full_recall"] != recomputed_full:
            ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.answerable_with_full_recall does not match queries ({recomputed_full}).", file=file, split=split)
        obs_recall = section["recall_at_5"]
        if not isinstance(obs_recall, (int, float)) or isinstance(obs_recall, bool) or not math.isfinite(float(obs_recall)) or not 0.0 <= float(obs_recall) <= 1.0:
            ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.recall_at_5 must be a finite number in [0, 1].", file=file, split=split)
        elif obs_recall != recomputed_recall:
            ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.recall_at_5 does not match recomputed per-query recall.", file=file, split=split)
        expected_meets = recomputed_recall >= recall_target
        if not isinstance(section["meets_recall_target"], bool) or section["meets_recall_target"] is not expected_meets:
            ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.meets_recall_target does not match recall_at_5 >= recall_target.", file=file, split=split)

    if isinstance(top1_misses, list):
        recomputed_hit1_count = answerable_count - len(seen_top1_ids)
        recomputed_hit1 = recomputed_hit1_count / answerable_count
        obs_hit1_count = section["hit_at_1_count"]
        obs_hit1 = section["hit_at_1"]
        if not is_non_negative_int(obs_hit1_count) or obs_hit1_count != recomputed_hit1_count:
            ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.hit_at_1_count does not match top1_misses ({recomputed_hit1_count}).", file=file, split=split)
        if not isinstance(obs_hit1, (int, float)) or isinstance(obs_hit1, bool) or not math.isfinite(float(obs_hit1)) or not 0.0 <= float(obs_hit1) <= 1.0:
            ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.hit_at_1 must be a finite number in [0, 1].", file=file, split=split)
        elif obs_hit1 != recomputed_hit1:
            ctx.fail("retrieval_metric_mismatch", f"retrieval.{method}.hit_at_1 does not match hit_at_1_count / answerable.", file=file, split=split)


def validate_retrieval_report(ctx: CheckContext, report: EvaluationReport, *, file: str, split: Split) -> None:
    retrieval = report.retrieval
    if retrieval.get("status") in ("not_run", "failed"):
        ctx.fail("retrieval_incomplete", "Report retrieval status indicates incomplete or failed execution.", file=file, split=split)
    _check_dict_keys(ctx, retrieval, EXPECTED_RETRIEVAL_TOP_KEYS, "retrieval", file=file, split=split, criterion="retrieval_incomplete")
    if retrieval.get("snapshot_id") != report.corpus_snapshot_id:
        ctx.fail("corpus_snapshot_mismatch", "Report retrieval.snapshot_id does not match report corpus_snapshot_id.", file=file, split=split)
    if not strict_json_equal(retrieval.get("scopes"), list(SCOPE)):
        ctx.fail("retrieval_invalid", f"Report retrieval.scopes must equal {list(SCOPE)!r}.", file=file, split=split)
    limit = retrieval.get("limit")
    if not is_non_negative_int(limit) or limit != RESULT_LIMIT:
        ctx.fail("retrieval_invalid", f"Report retrieval.limit must equal {RESULT_LIMIT}.", file=file, split=split)
        limit = RESULT_LIMIT
    recall_target = retrieval.get("recall_target")
    if not isinstance(recall_target, (int, float)) or isinstance(recall_target, bool) or not math.isfinite(float(recall_target)) or recall_target != RECALL_TARGET:
        ctx.fail("retrieval_invalid", f"Report retrieval.recall_target must equal {RECALL_TARGET}.", file=file, split=split)
        recall_target = RECALL_TARGET
    labels_sha = retrieval.get("labels_sha256")
    if not is_hex_digest(labels_sha, 64):
        ctx.fail("retrieval_provenance_mismatch", "Report retrieval.labels_sha256 is missing or invalid.", file=file, split=split)
    elif labels_sha != ctx.retrieval_manifest.labels_sha256:
        ctx.fail("retrieval_provenance_mismatch", "Report retrieval.labels_sha256 does not match current retrieval labels manifest.", file=file, split=split)
    for method in ("hybrid", "keyword_only"):
        _validate_retrieval_method(ctx, method, retrieval.get(method), file=file, split=split, limit=limit, recall_target=float(recall_target))


def validate_smoke_split(ctx: CheckContext, artifacts_dir: Path, split: Split) -> SmokeSplitEvidence:
    filename = f"{split}.smoke.json"
    evidence = SmokeSplitEvidence(split=split, file=filename)
    data, error = load_json_strict(artifacts_dir / filename)
    if error is not None:
        ctx.failures.append(error)
        return evidence
    assert data is not None

    _check_dict_keys(ctx, data, EXPECTED_SMOKE_TOP_KEYS, "Smoke report", file=filename, split=split)
    if data.get("status") != "completed":
        ctx.fail("incomplete_execution", "Expected smoke status 'completed'.", file=filename, split=split)
    if data.get("mode") != ctx.profile.mode:
        ctx.fail("invalid_mode", f"Expected smoke mode {ctx.profile.mode!r}.", file=filename, split=split)
    if data.get("live_agent_behavior") != "not_run":
        ctx.fail("invalid_mode", "Expected smoke live_agent_behavior 'not_run' in stub profile.", file=filename, split=split)
    if data.get("suite_version") != ctx.suite.suite_version:
        ctx.fail("suite_version_mismatch", f"Expected smoke suite_version {ctx.suite.suite_version!r}.", file=filename, split=split)

    expected_max_runs = ctx.profile.expected_smoke_runs(split)
    max_runs = data.get("max_runs")
    if not is_non_negative_int(max_runs) or max_runs != expected_max_runs:
        ctx.fail("run_cap_mismatch", f"Expected smoke max_runs {expected_max_runs}.", file=filename, split=split)
    else:
        evidence.max_runs = max_runs

    snapshot = data.get("corpus_snapshot_id")
    if not is_hex_digest(snapshot, 64):
        ctx.fail("invalid_provenance", "Smoke corpus_snapshot_id is missing or not a 64-character lowercase hex SHA-256.", file=filename, split=split)
    else:
        evidence.corpus_snapshot_id = snapshot

    per_run_limits = data.get("per_run_limits")
    if not isinstance(per_run_limits, dict):
        ctx.fail("budget_mismatch", "Smoke per_run_limits must be an object.", file=filename, split=split)
    else:
        evidence.per_run_limits = per_run_limits
        if not strict_json_equal(per_run_limits, ctx.profile.expected_smoke_per_run_limits):
            diffs = collect_diff_paths(ctx.profile.expected_smoke_per_run_limits, per_run_limits, "per_run_limits")
            ctx.fail("budget_mismatch", f"Smoke per_run_limits mismatch: {'; '.join(diffs)}.", file=filename, split=split)

    runs = data.get("runs")
    if not isinstance(runs, list):
        ctx.fail("invalid_schema", "Smoke report 'runs' must be a list.", file=filename, split=split)
        return evidence

    expected_keys = {(case.id, wf) for case in ctx.cases_by_split[split] for wf in ctx.profile.smoke_workflows}
    seen_keys: Counter[tuple[str, str]] = Counter()
    evidence.attempt_count = len(runs)

    for index, run in enumerate(runs):
        if not isinstance(run, dict):
            ctx.fail("invalid_schema", f"Smoke run entry at runs[{index}] must be an object.", file=filename, split=split)
            continue
        raw_case = run.get("case")
        raw_workflow = run.get("workflow")
        known_case = raw_case if isinstance(raw_case, str) and raw_case in ctx.cases_by_id else None
        known_workflow = raw_workflow if isinstance(raw_workflow, str) and raw_workflow in ctx.profile.smoke_workflows else None
        loc: dict[str, Any] = {"file": filename, "split": split, "case_id": known_case, "workflow": known_workflow}
        _check_dict_keys(ctx, run, EXPECTED_SMOKE_RUN_KEYS, f"Smoke run runs[{index}]", **loc)
        if not isinstance(raw_case, str) or not isinstance(raw_workflow, str):
            ctx.fail("invalid_schema", f"Smoke run at runs[{index}] must define string 'case' and 'workflow'.", **loc)
            continue
        if known_workflow is None:
            ctx.fail("unexpected_workflow", f"Unexpected smoke workflow at runs[{index}].", **loc)
            continue
        if known_case is None:
            ctx.fail("unexpected_case", f"Unexpected smoke case ID at runs[{index}].", **loc)
            continue

        case = ctx.cases_by_id[known_case]
        if run.get("split") != split or case.split != split:
            ctx.fail("wrong_split", f"Smoke run split mismatch (expected {split!r}, suite={case.split!r}).", **loc)
        key = (known_case, known_workflow)
        seen_keys[key] += 1
        if seen_keys[key] > 1:
            ctx.fail("duplicate_attempt_key", "Duplicate smoke attempt key (case_id, workflow).", **loc)
            continue
        if case.split == split:
            evidence.observed_cases.add(known_case)

        if run.get("fixture") != case.fixture:
            ctx.fail("fixture_mismatch", f"Smoke run fixture does not match suite fixture {case.fixture!r}.", **loc)
        if run.get("symptom") != case.symptom:
            ctx.fail("symptom_mismatch", "Smoke run symptom does not match suite manifest.", **loc)
        if not is_non_negative_finite(run.get("elapsed_seconds")):
            ctx.fail("invalid_schema", "Smoke run elapsed_seconds must be a finite non-negative number.", **loc)
        if not is_non_negative_int(run.get("fixture_setup_http_requests")):
            ctx.fail("invalid_schema", "Smoke run fixture_setup_http_requests must be a non-negative integer.", **loc)

        raw_inv = run.get("investigation")
        if not isinstance(raw_inv, dict):
            ctx.fail("invalid_schema", "Smoke run investigation must be an object.", **loc)
            continue
        try:
            report = InvestigationReport.model_validate(raw_inv)
        except ValidationError as error:
            ctx.fail("invalid_schema", f"Invalid smoke InvestigationReport: {_format_validation_locations(error)}.", **loc)
            continue
        expected_inv = report.model_dump(mode="json", exclude_none=True)
        if not strict_json_equal(raw_inv, expected_inv):
            diffs = collect_diff_paths(expected_inv, raw_inv, "investigation")
            ctx.fail("invalid_schema", f"Smoke investigation differs from strict schema dump: {'; '.join(diffs)}.", **loc)

        expected_stage = "isolated_trial" if report.status == "candidate_ready_for_review" else "investigation"
        if run.get("outcome") != report.status:
            ctx.fail("inconsistent_smoke_run", "Smoke run outcome does not match investigation.status.", **loc)
        if run.get("outcome_stage") != expected_stage:
            ctx.fail("inconsistent_smoke_run", f"Smoke run outcome_stage does not match expected {expected_stage!r}.", **loc)
        if not strict_json_equal(run.get("evidence_refs"), [item.evidence_ref for item in report.citations]):
            ctx.fail("inconsistent_smoke_run", "Smoke run evidence_refs do not match investigation citations.", **loc)
        if not strict_json_equal(run.get("trial_refs"), [item.trial_ref for item in report.trials]):
            ctx.fail("inconsistent_smoke_run", "Smoke run trial_refs do not match investigation trials.", **loc)

        check_investigation_execution(
            ctx, report, file=filename, split=split, case=case, workflow=known_workflow, trial=None,
            per_run_budgets=evidence.per_run_limits or ctx.profile.expected_smoke_per_run_limits,
            expected_snapshot=evidence.corpus_snapshot_id,
        )
        recomputed_grade = grade_suite(case, report)
        stored_grade = run.get("grade")
        if not strict_json_equal(stored_grade, recomputed_grade):
            evidence.grade_mismatches += 1
            diffs = collect_diff_paths(recomputed_grade, stored_grade, "grade")
            ctx.fail("smoke_grade_mismatch", f"Stored smoke grade does not match grade_suite(): {'; '.join(diffs)}.", **loc)
        evidence.outcome_matches_true += int(bool(recomputed_grade["outcome_matches"]))
        evidence.patch_matches_true += int(bool(recomputed_grade["patch_matches"]))
        evidence.observations_present_true += int(bool(recomputed_grade["observations_present"]))

    evidence.unique_key_count = len(seen_keys)
    for missing_case, missing_wf in sorted(expected_keys - set(seen_keys)):
        ctx.fail("missing_attempt_key", "Missing expected smoke attempt key (case_id, workflow).", file=filename, split=split, case_id=missing_case, workflow=missing_wf)
    return evidence


def _validate_matrix_report_header(
    ctx: CheckContext, report: EvaluationReport, *, file: str, split: Split, evidence: MatrixSplitEvidence,
) -> None:
    if report.schema_version != 1:
        ctx.fail("schema_version_mismatch", "Expected schema_version 1.", file=file, split=split)
    if report.suite_version != ctx.suite.suite_version:
        ctx.fail("suite_version_mismatch", f"Expected suite_version {ctx.suite.suite_version!r}.", file=file, split=split)
    if report.suite_fingerprint != ctx.suite_fingerprint:
        ctx.fail("suite_fingerprint_mismatch", "Report suite_fingerprint does not match current suite manifest.", file=file, split=split)
    if not is_hex_digest(report.corpus_snapshot_id, 64):
        ctx.fail("invalid_provenance", "Report corpus_snapshot_id is not a 64-character lowercase hex SHA-256.", file=file, split=split)
    else:
        evidence.corpus_snapshot_id = report.corpus_snapshot_id
        evidence.checkpoint_snapshot_id = report.corpus_snapshot_id

    evidence.model = report.model
    if not strict_json_equal(report.model, ctx.profile.expected_model):
        diffs = collect_diff_paths(ctx.profile.expected_model, report.model, "model")
        ctx.fail("invalid_model_identity", f"Report model metadata mismatch: {'; '.join(diffs)}.", file=file, split=split)
    if report.trial_count != ctx.profile.trial_count:
        ctx.fail("wrong_trial_count", f"Expected trial_count {ctx.profile.trial_count}, observed {report.trial_count}.", file=file, split=split)
    if report.apply_enabled is not ctx.profile.apply_enabled:
        ctx.fail("apply_mode_mismatch", f"Expected apply_enabled={ctx.profile.apply_enabled}, observed {report.apply_enabled}.", file=file, split=split)

    expected_max_runs = ctx.profile.expected_matrix_runs(split)
    actual_max_runs = report.budgets.get("max_runs")
    if not is_non_negative_int(actual_max_runs) or actual_max_runs != expected_max_runs:
        ctx.fail("run_cap_mismatch", f"Expected budgets.max_runs {expected_max_runs}.", file=file, split=split)
    else:
        evidence.max_runs = actual_max_runs
    per_run = {key: value for key, value in report.budgets.items() if key != "max_runs"}
    evidence.per_run_budgets = per_run
    if not strict_json_equal(per_run, ctx.profile.expected_per_run_budgets):
        diffs = collect_diff_paths(ctx.profile.expected_per_run_budgets, per_run, "budgets")
        ctx.fail("budget_mismatch", f"Report per-run budgets mismatch: {'; '.join(diffs)}.", file=file, split=split)

    validate_retrieval_report(ctx, report, file=file, split=split)


def _validate_benchmark_progress(
    ctx: CheckContext, report: EvaluationReport, *, file: str, split: Split,
    expected_keys: set[tuple[str, str, int]], evidence: MatrixSplitEvidence,
) -> None:
    progress = report.benchmark
    if progress is None:
        ctx.fail("missing_provenance", "Checkpoint is missing benchmark schedule and provenance block.", file=file, split=split)
        return
    identity = progress.identity
    evidence.identity = identity
    if not is_hex_digest(identity.get("git_revision"), 40):
        ctx.fail("invalid_provenance", "benchmark.identity.git_revision is missing or not a 40-character lowercase hex SHA.", file=file, split=split)
    for field_name in REQUIRED_IDENTITY_HEX64_FIELDS:
        if not is_hex_digest(identity.get(field_name), 64):
            ctx.fail("invalid_provenance", f"benchmark.identity.{field_name} is missing or not a 64-character lowercase hex SHA-256.", file=file, split=split)
    if is_hex_digest(identity.get("suite_manifest_sha256"), 64) and identity["suite_manifest_sha256"] != ctx.suite_manifest_sha256:
        ctx.fail("suite_fingerprint_mismatch", "benchmark.identity.suite_manifest_sha256 does not match current suite manifest file.", file=file, split=split)
    labels_sha = report.retrieval.get("labels_sha256")
    if isinstance(labels_sha, str) and is_hex_digest(identity.get("retrieval_labels_sha256"), 64) and labels_sha != identity["retrieval_labels_sha256"]:
        ctx.fail("retrieval_provenance_mismatch", "retrieval.labels_sha256 does not match benchmark.identity.retrieval_labels_sha256.", file=file, split=split)
    extra_id_keys = len(set(identity) - set(EXPECTED_IDENTITY_KEYS))
    if extra_id_keys:
        ctx.fail("invalid_provenance", f"benchmark.identity contains {extra_id_keys} unexpected key(s).", file=file, split=split)

    if progress.in_flight is not None:
        ctx.fail("in_flight_cell", "Benchmark still has an in-flight cell.", file=file, split=split, case_id=progress.in_flight.case_id, workflow=progress.in_flight.workflow, trial=progress.in_flight.trial)
    for interrupted in progress.interrupted:
        ctx.fail("interrupted_cell", "Benchmark contains an interrupted cell.", file=file, split=split, case_id=interrupted.case_id, workflow=interrupted.workflow, trial=interrupted.trial)
    if progress.live_blocker is not None:
        ctx.fail("live_blocker", "Benchmark recorded a live_blocker in stub integrity profile.", file=file, split=split)

    seen_cells: Counter[tuple[str, str, int]] = Counter()
    for idx, cell in enumerate(progress.cells):
        case = ctx.cases_by_id.get(cell.case_id)
        if case is None:
            ctx.fail("unexpected_case", f"Benchmark plan cell benchmark.cells[{idx}] references an unknown case ID.", file=file, split=split, trial=cell.trial)
            continue
        if cell.workflow not in ctx.profile.matrix_workflows:
            ctx.fail("unexpected_workflow", f"Benchmark plan cell benchmark.cells[{idx}] references an unexpected workflow.", file=file, split=split, case_id=cell.case_id, trial=cell.trial)
            continue
        if case.split != split:
            ctx.fail("wrong_split", f"Benchmark plan cell belongs to split {case.split!r}, not {split!r}.", file=file, split=split, case_id=cell.case_id, workflow=cell.workflow, trial=cell.trial)
            continue
        if cell.trial != ctx.profile.trial_count:
            ctx.fail("wrong_trial", f"Benchmark plan cell has trial {cell.trial}, expected {ctx.profile.trial_count}.", file=file, split=split, case_id=cell.case_id, workflow=cell.workflow, trial=cell.trial)
            continue
        seen_cells[cell.key] += 1
        if seen_cells[cell.key] > 1:
            ctx.fail("duplicate_planned_cell", "Duplicate planned cell (case_id, workflow, trial) in benchmark schedule.", file=file, split=split, case_id=cell.case_id, workflow=cell.workflow, trial=cell.trial)

    for missing_case, missing_wf, missing_trial in sorted(expected_keys - set(seen_cells)):
        ctx.fail("missing_planned_cell", "Expected cell (case_id, workflow, trial) is missing from benchmark schedule.", file=file, split=split, case_id=missing_case, workflow=missing_wf, trial=missing_trial)


def _validate_matrix_attempts(
    ctx: CheckContext, report: EvaluationReport, *, file: str, split: Split,
    expected_keys: set[tuple[str, str, int]], evidence: MatrixSplitEvidence,
) -> dict[str, Attempt]:
    seen_keys: Counter[tuple[str, str, int]] = Counter()
    attempts_by_id: dict[str, Attempt] = {}
    evidence.attempt_count = len(report.attempts)
    per_run = evidence.per_run_budgets or ctx.profile.expected_per_run_budgets

    for idx, attempt in enumerate(report.attempts):
        attempts_by_id[attempt.attempt_id] = attempt
        loc: dict[str, Any] = {
            "file": file, "split": split, "case_id": attempt.case_id,
            "workflow": attempt.workflow, "trial": attempt.trial,
        }
        prior_id_split = ctx.seen_attempt_ids.get(attempt.attempt_id)
        if prior_id_split is not None:
            ctx.fail(
                "duplicate_attempt_id",
                f"Duplicate attempt_id at attempts[{idx}] (first seen in split {prior_id_split!r}).",
                **loc,
            )
        else:
            ctx.seen_attempt_ids[attempt.attempt_id] = split

        prior_ref_split = ctx.seen_integration_refs.get(attempt.integration_ref)
        if prior_ref_split is not None:
            ctx.fail(
                "duplicate_integration_ref",
                f"Duplicate integration_ref at attempts[{idx}] (first seen in split {prior_ref_split!r}).",
                **loc,
            )
        else:
            ctx.seen_integration_refs[attempt.integration_ref] = split

        case = ctx.cases_by_id.get(attempt.case_id)
        if case is None:
            ctx.fail("unexpected_case", f"Attempt at attempts[{idx}] references an unknown case ID.", **loc)
            continue
        if attempt.workflow not in ctx.profile.matrix_workflows:
            ctx.fail("unexpected_workflow", f"Attempt at attempts[{idx}] references an unexpected workflow.", **loc)
            continue
        if attempt.split != split or case.split != split:
            ctx.fail("wrong_split", f"Attempt split mismatch (expected {split!r}, suite={case.split!r}).", **loc)
        if attempt.trial != ctx.profile.trial_count:
            ctx.fail("wrong_trial", f"Attempt trial is {attempt.trial}, expected {ctx.profile.trial_count}.", **loc)

        key = (attempt.case_id, attempt.workflow, attempt.trial)
        seen_keys[key] += 1
        if seen_keys[key] > 1:
            ctx.fail("duplicate_attempt_key", "Duplicate scored matrix attempt key (case_id, workflow, trial).", **loc)
            continue
        if case.split == split and attempt.trial == ctx.profile.trial_count:
            evidence.observed_cases.add(attempt.case_id)

        if attempt.category != case.category:
            ctx.fail("category_mismatch", f"Attempt category does not match suite category {case.category!r}.", **loc)
        if attempt.case_version != ctx.expected_case_versions[case.id]:
            ctx.fail("case_version_mismatch", "Attempt case_version does not match current suite manifest.", **loc)
        if attempt.fixture_version != ctx.expected_fixture_versions[case.id]:
            ctx.fail("fixture_version_mismatch", "Attempt fixture_version does not match current suite fixture recipe.", **loc)
        if attempt.state != "completed":
            ctx.fail("technical_failure", "Attempt state is not 'completed'.", **loc)
        if attempt.error is not None:
            ctx.fail("technical_failure", "Attempt recorded a non-null error code.", **loc)
        if not is_non_negative_finite(attempt.elapsed_seconds):
            ctx.fail("invalid_schema", "Attempt elapsed_seconds must be finite and non-negative.", **loc)
        for field_name in ("investigation_seconds", "apply_seconds"):
            value = getattr(attempt, field_name)
            if value is not None and not is_non_negative_finite(value):
                ctx.fail("invalid_schema", f"Attempt {field_name} must be finite and non-negative.", **loc)
        if attempt.fixture_setup_http_requests is not None and not is_non_negative_int(attempt.fixture_setup_http_requests):
            ctx.fail("invalid_schema", "Attempt fixture_setup_http_requests must be a non-negative integer.", **loc)

        inv = attempt.investigation
        if inv is None:
            ctx.fail("incomplete_execution", "Attempt is missing its investigation report.", **loc)
            continue
        if inv.context.integration_ref != attempt.integration_ref:
            ctx.fail("inconsistent_attempt_state", "Investigation context integration_ref does not match attempt.integration_ref.", **loc)

        check_investigation_execution(
            ctx, inv, file=file, split=split, case=case, workflow=attempt.workflow,
            trial=attempt.trial, per_run_budgets=per_run, expected_snapshot=evidence.corpus_snapshot_id,
        )
        _check_verification_accounting(ctx, attempt, per_run, file=file, split=split)

        if attempt.apply_state == "failed" or attempt.apply_reason == "execution_failed":
            ctx.fail("technical_failure", "Attempt recorded a failed apply state or execution_failed apply_reason.", **loc)
        elif report.apply_enabled:
            if inv.status == "candidate_ready_for_review":
                if (
                    attempt.apply_state != "completed" or attempt.apply_reason is not None
                    or attempt.apply is None or attempt.review_record is None or attempt.saved_revision is None
                ):
                    ctx.fail("inconsistent_attempt_state", "candidate_ready_for_review attempt requires completed apply, review_record, and saved_revision.", **loc)
            elif (
                attempt.apply_state != "skipped" or attempt.apply_reason != "no_eligible_candidate"
                or attempt.apply is not None or attempt.review_record is not None or attempt.saved_revision is None
            ):
                ctx.fail("inconsistent_attempt_state", "Non-candidate attempt requires skipped/no_eligible_candidate and saved_revision only.", **loc)

    evidence.unique_key_count = len(seen_keys)
    for missing_case, missing_wf, missing_trial in sorted(expected_keys - set(seen_keys)):
        ctx.fail("missing_attempt_key", "Missing expected matrix attempt key (case_id, workflow, trial).", file=file, split=split, case_id=missing_case, workflow=missing_wf, trial=missing_trial)
    if report.benchmark is not None and {cell.key for cell in report.benchmark.cells} != set(seen_keys):
        ctx.fail("benchmark_attempt_mismatch", "Recorded matrix attempt keys do not match benchmark.cells plan.", file=file, split=split)
    return attempts_by_id


def _compare_raw_evidence(
    ctx: CheckContext, ckpt_json: dict[str, Any], scored_raw_only: dict[str, Any], *,
    scored_file: str, split: Split,
) -> None:
    if strict_json_equal(ckpt_json, scored_raw_only):
        return
    known_fields = set(EvaluationReport.model_fields)
    mismatched_known = sorted(
        key for key in known_fields
        if (key in ckpt_json or key in scored_raw_only) and not strict_json_equal(ckpt_json.get(key), scored_raw_only.get(key))
    )
    extra_count = len((set(ckpt_json) | set(scored_raw_only)) - known_fields)
    if mismatched_known == ["attempts"] and not extra_count:
        left_list = ckpt_json.get("attempts", [])
        right_list = scored_raw_only.get("attempts", [])
        if isinstance(left_list, list) and isinstance(right_list, list) and len(left_list) == len(right_list):
            found = 0
            for index, (left, right) in enumerate(zip(left_list, right_list)):
                if not strict_json_equal(left, right):
                    found += 1
                    ref = left if isinstance(left, dict) else {}
                    ctx.fail(
                        "scored_raw_evidence_mismatch",
                        f"Scored report raw evidence differs from checkpoint at attempts[{index}].",
                        file=scored_file, split=split,
                        case_id=ref.get("case_id") if isinstance(ref.get("case_id"), str) else None,
                        workflow=ref.get("workflow") if isinstance(ref.get("workflow"), str) else None,
                        trial=ref.get("trial") if isinstance(ref.get("trial"), int) and not isinstance(ref.get("trial"), bool) else None,
                    )
                    if found >= 8:
                        break
            if found:
                return
    parts: list[str] = []
    if mismatched_known:
        parts.append(f"fields: {', '.join(mismatched_known)}")
    if extra_count:
        parts.append(f"{extra_count} unexpected key(s)")
    ctx.fail("scored_raw_evidence_mismatch", f"Scored report raw evidence differs from checkpoint ({'; '.join(parts)}).", file=scored_file, split=split)


def validate_matrix_split(ctx: CheckContext, artifacts_dir: Path, split: Split) -> MatrixSplitEvidence:
    ckpt_file, scored_file = f"{split}.checkpoint.json", f"{split}.scored.json"
    ckpt_path, scored_path = artifacts_dir / ckpt_file, artifacts_dir / scored_file
    evidence = MatrixSplitEvidence(split=split, checkpoint_file=ckpt_file, scored_file=scored_file)

    ckpt_json, ckpt_err = load_json_strict(ckpt_path)
    if ckpt_err is not None:
        ctx.failures.append(ckpt_err)
    scored_json, scored_err = load_json_strict(scored_path)
    if scored_err is not None:
        ctx.failures.append(scored_err)
    if ckpt_json is None:
        return evidence

    unexpected_derived = sorted(set(ckpt_json) & set(DERIVED_REPORT_FIELDS))
    if unexpected_derived:
        ctx.fail("invalid_schema", f"Raw checkpoint must not contain derived scoring fields: {', '.join(unexpected_derived)}.", file=ckpt_file, split=split)

    try:
        EvaluationReport.model_validate({k: v for k, v in ckpt_json.items() if k not in DERIVED_REPORT_FIELDS})
    except ValidationError as error:
        ctx.fail("invalid_schema", f"Invalid raw checkpoint schema: {_format_validation_locations(error)}.", file=ckpt_file, split=split)
        return evidence

    try:
        ckpt_report = load_report(ckpt_path)
    except (OSError, ValueError, ValidationError):
        ctx.fail("invalid_schema", "load_report() failed to validate raw checkpoint.", file=ckpt_file, split=split)
        return evidence

    if not unexpected_derived:
        expected_dump = ckpt_report.model_dump(mode="json")
        if not strict_json_equal(ckpt_json, expected_dump):
            diffs = collect_diff_paths(expected_dump, ckpt_json, "checkpoint")
            ctx.fail("invalid_schema", f"Raw checkpoint differs from strict schema dump: {'; '.join(diffs)}.", file=ckpt_file, split=split)

    expected_keys = {(case.id, wf, ctx.profile.trial_count) for case in ctx.cases_by_split[split] for wf in ctx.profile.matrix_workflows}
    _validate_matrix_report_header(ctx, ckpt_report, file=ckpt_file, split=split, evidence=evidence)
    _validate_benchmark_progress(ctx, ckpt_report, file=ckpt_file, split=split, expected_keys=expected_keys, evidence=evidence)
    attempts_by_id = _validate_matrix_attempts(ctx, ckpt_report, file=ckpt_file, split=split, expected_keys=expected_keys, evidence=evidence)

    if scored_json is None:
        return evidence
    for field_name in (f for f in DERIVED_REPORT_FIELDS if f not in scored_json):
        ctx.fail("missing_derived_field", f"Scored report is missing derived field {field_name!r}.", file=scored_file, split=split)

    scored_raw_only = {k: v for k, v in scored_json.items() if k not in DERIVED_REPORT_FIELDS}
    if is_hex_digest(scored_raw_only.get("corpus_snapshot_id"), 64):
        evidence.scored_snapshot_id = scored_raw_only["corpus_snapshot_id"]
    try:
        EvaluationReport.model_validate(scored_raw_only)
    except ValidationError as error:
        ctx.fail("invalid_schema", f"Invalid scored report raw schema: {_format_validation_locations(error)}.", file=scored_file, split=split)
        return evidence

    _compare_raw_evidence(ctx, ckpt_json, scored_raw_only, scored_file=scored_file, split=split)
    try:
        scored_loaded = load_report(scored_path)
    except (OSError, ValueError, ValidationError):
        ctx.fail("invalid_schema", "load_report() failed to validate scored report.", file=scored_file, split=split)
        return evidence
    if scored_loaded != ckpt_report:
        ctx.fail("scored_raw_evidence_mismatch", "load_report(scored) does not match load_report(checkpoint).", file=scored_file, split=split)

    try:
        recomputed = score_report(ctx.suite, ckpt_report)
    except (ValueError, ValidationError) as error:
        ctx.fail("score_recomputation_failed", f"score_report() rejected raw checkpoint: {type(error).__name__}.", file=ckpt_file, split=split)
        return evidence

    if "coverage" in scored_json and not strict_json_equal(scored_json["coverage"], recomputed.get("coverage")):
        diffs = collect_diff_paths(recomputed.get("coverage"), scored_json["coverage"], "coverage")
        ctx.fail("coverage_mismatch", f"Stored coverage differs from recomputed coverage: {'; '.join(diffs)}.", file=scored_file, split=split)

    if "per_attempt" in scored_json:
        stored_pa = scored_json["per_attempt"]
        expected_pa = recomputed["per_attempt"]
        if not isinstance(stored_pa, dict):
            ctx.fail("per_attempt_score_mismatch", "Stored per_attempt must be an object.", file=scored_file, split=split)
        elif not strict_json_equal(stored_pa, expected_pa):
            missing_ids = sorted(set(expected_pa) - set(stored_pa))
            extra_count = len(set(stored_pa) - set(expected_pa))
            for attempt_id in missing_ids[:8]:
                ref = attempts_by_id.get(attempt_id)
                ctx.fail(
                    "per_attempt_score_mismatch", "Missing recomputed per_attempt entry.",
                    file=scored_file, split=split,
                    case_id=ref.case_id if ref else None, workflow=ref.workflow if ref else None, trial=ref.trial if ref else None,
                )
            if extra_count:
                ctx.fail("per_attempt_score_mismatch", f"Stored per_attempt contains {extra_count} unexpected entr(y/ies).", file=scored_file, split=split)
            mismatched = 0
            for attempt_id in sorted(set(expected_pa) & set(stored_pa)):
                if not strict_json_equal(stored_pa[attempt_id], expected_pa[attempt_id]):
                    ref = attempts_by_id.get(attempt_id)
                    diffs = collect_diff_paths(expected_pa[attempt_id], stored_pa[attempt_id], "per_attempt")
                    ctx.fail(
                        "per_attempt_score_mismatch", f"Stored per_attempt score differs from recomputed result: {'; '.join(diffs)}.",
                        file=scored_file, split=split,
                        case_id=ref.case_id if ref else None, workflow=ref.workflow if ref else None, trial=ref.trial if ref else None,
                    )
                    mismatched += 1
                    if mismatched >= 8:
                        break

    if "summary" in scored_json and not strict_json_equal(scored_json["summary"], recomputed["summary"]):
        diffs = collect_diff_paths(recomputed["summary"], scored_json["summary"], "summary")
        ctx.fail("summary_score_mismatch", f"Stored summary differs from recomputed summary: {'; '.join(diffs)}.", file=scored_file, split=split)
    return evidence


def validate_cross_artifact_provenance(
    ctx: CheckContext,
    smoke_evidence: dict[Split, SmokeSplitEvidence],
    matrix_evidence: dict[Split, MatrixSplitEvidence],
) -> dict[str, Any]:
    snapshots: dict[str, str] = {}
    for split in SPLITS:
        if (snap := smoke_evidence[split].corpus_snapshot_id) is not None:
            snapshots[smoke_evidence[split].file] = snap
        if (snap := matrix_evidence[split].checkpoint_snapshot_id) is not None:
            snapshots[matrix_evidence[split].checkpoint_file] = snap
        if (snap := matrix_evidence[split].scored_snapshot_id) is not None:
            snapshots[matrix_evidence[split].scored_file] = snap

    unique_snapshots = sorted(set(snapshots.values()))
    if len(unique_snapshots) > 1:
        ctx.fail("corpus_snapshot_mismatch", f"Corpus snapshot IDs are inconsistent across artifacts ({len(unique_snapshots)} distinct values).")
    common_snapshot = unique_snapshots[0] if len(unique_snapshots) == 1 else None
    if ctx.expected_snapshot is not None:
        for file_label, value in sorted(snapshots.items()):
            if value != ctx.expected_snapshot:
                ctx.fail("corpus_snapshot_mismatch", "Artifact corpus_snapshot_id does not match --expected-snapshot.", file=file_label)

    identity_values: dict[Split, dict[str, Any]] = {
        split: ident for split in SPLITS if (ident := matrix_evidence[split].identity) is not None
    }
    common_identity: dict[str, str | None] = {key: None for key in EXPECTED_IDENTITY_KEYS}
    if identity_values:
        for key in EXPECTED_IDENTITY_KEYS:
            per_split = {split: identity_values[split].get(key) for split in identity_values}
            if len({json.dumps(val, sort_keys=True) for val in per_split.values()}) > 1:
                ctx.fail("provenance_mismatch", f"benchmark.identity.{key} is inconsistent across split checkpoints.")
            else:
                only_val = next(iter(per_split.values()))
                expected_len = 40 if key == "git_revision" else 64
                if is_hex_digest(only_val, expected_len):
                    common_identity[key] = only_val
        if any(set(ident) - set(EXPECTED_IDENTITY_KEYS) for ident in identity_values.values()):
            ctx.fail("provenance_mismatch", "benchmark.identity contains unexpected key(s) across split checkpoints.")
    if ctx.expected_revision is not None:
        for split, ident in sorted(identity_values.items()):
            if ident.get("git_revision") != ctx.expected_revision:
                ctx.fail("revision_mismatch", "Checkpoint benchmark.identity.git_revision does not match --expected-revision.", file=matrix_evidence[split].checkpoint_file, split=split)

    per_run_budgets_by_split: dict[Split, dict[str, Any]] = {
        split: b for split in SPLITS if (b := matrix_evidence[split].per_run_budgets) is not None
    }
    observed_per_run_budgets: dict[str, Any] | None = None
    if len(per_run_budgets_by_split) > 1:
        base_split, base_budget = next(iter(per_run_budgets_by_split.items()))
        for split, budget in per_run_budgets_by_split.items():
            if not strict_json_equal(base_budget, budget):
                ctx.fail("budget_mismatch", f"Per-run budgets differ between {base_split!r} and {split!r} checkpoints.", file=matrix_evidence[split].checkpoint_file, split=split)
    if len(per_run_budgets_by_split) == len(SPLITS):
        first_budget = per_run_budgets_by_split[SPLITS[0]]
        if (
            all(strict_json_equal(first_budget, per_run_budgets_by_split[s]) for s in SPLITS[1:])
            and strict_json_equal(first_budget, ctx.profile.expected_per_run_budgets)
        ):
            observed_per_run_budgets = dict(ctx.profile.expected_per_run_budgets)

    smoke_limits_by_split: dict[Split, dict[str, Any]] = {
        split: lim for split in SPLITS if (lim := smoke_evidence[split].per_run_limits) is not None
    }
    if len(smoke_limits_by_split) > 1:
        base_split, base_lim = next(iter(smoke_limits_by_split.items()))
        for split, lim in smoke_limits_by_split.items():
            if not strict_json_equal(base_lim, lim):
                ctx.fail("budget_mismatch", f"Smoke per_run_limits differ between {base_split!r} and {split!r}.", file=smoke_evidence[split].file, split=split)

    for split in SPLITS:
        sm_lim, mx_budget = smoke_evidence[split].per_run_limits, matrix_evidence[split].per_run_budgets
        if sm_lim is not None and mx_budget is not None:
            for key in sorted(set(ctx.profile.expected_smoke_per_run_limits) & set(sm_lim) & set(mx_budget)):
                if not strict_json_equal(sm_lim[key], mx_budget[key]):
                    ctx.fail("budget_mismatch", f"Shared per-run limit {key!r} differs between smoke and matrix reports.", file=smoke_evidence[split].file, split=split)

    models_by_split: dict[Split, dict[str, Any]] = {
        split: m for split in SPLITS if (m := matrix_evidence[split].model) is not None
    }
    if len(models_by_split) > 1:
        base_split, base_model = next(iter(models_by_split.items()))
        for split, model in models_by_split.items():
            if not strict_json_equal(base_model, model):
                ctx.fail("invalid_model_identity", f"Model metadata differs between {base_split!r} and {split!r} checkpoints.", file=matrix_evidence[split].checkpoint_file, split=split)

    expected_total_cases = sum(ctx.profile.split_case_counts.values())
    smoke_unique_cases = set().union(*(smoke_evidence[s].observed_cases for s in SPLITS))
    matrix_unique_cases = set().union(*(matrix_evidence[s].observed_cases for s in SPLITS))
    if len(smoke_unique_cases) != expected_total_cases:
        ctx.fail("incomplete_matrix", f"Expected {expected_total_cases} unique cases across smoke reports, observed {len(smoke_unique_cases)}.")
    if len(matrix_unique_cases) != expected_total_cases:
        ctx.fail("incomplete_matrix", f"Expected {expected_total_cases} unique cases across matrix reports, observed {len(matrix_unique_cases)}.")

    return common_identity | {
        "corpus_snapshot_id": common_snapshot,
        "expected_revision_checked": ctx.expected_revision is not None,
        "expected_snapshot_checked": ctx.expected_snapshot is not None,
        "mode": ctx.profile.mode,
        "model_id": ctx.profile.model_id,
        "apply_enabled": ctx.profile.apply_enabled,
        "trial_count": ctx.profile.trial_count,
        "smoke_max_runs": {split: smoke_evidence[split].max_runs for split in SPLITS},
        "matrix_max_runs": {split: matrix_evidence[split].max_runs for split in SPLITS},
        "per_run_budgets": observed_per_run_budgets,
        "expected_per_run_budgets": dict(ctx.profile.expected_per_run_budgets),
        "smoke_unavailable_metadata": list(SMOKE_UNAVAILABLE_METADATA),
    }


def _load_validated_suite(suite_path: Path, profile: MatrixProfile) -> tuple[EvaluationSuite | None, str | None, str | None, list[Failure]]:
    _, json_err = _load_json_value_strict(suite_path, missing_criterion="missing_suite")
    if json_err is not None:
        criterion = json_err.criterion if json_err.criterion == "missing_suite" else "invalid_suite"
        return None, None, None, [Failure(criterion, json_err.message, file=suite_path.name)]
    try:
        raw_bytes = suite_path.read_bytes()
        suite = load_suite(suite_path)
    except (OSError, ValueError, ValidationError):
        return None, None, None, [Failure("invalid_suite", "Evaluation suite failed schema validation.", file=suite_path.name)]
    failures: list[Failure] = []
    if suite.schema_version != 1:
        failures.append(Failure("schema_version_mismatch", "Unsupported suite schema_version.", file=suite_path.name))
    if dict(Counter(case.split for case in suite.cases)) != profile.split_case_counts:
        failures.append(Failure("suite_split_counts_mismatch", "Evaluation suite split counts do not match profile expectations.", file=suite_path.name))
    return suite, suite_fingerprint(suite), sha256(raw_bytes).hexdigest(), failures


def _load_validated_retrieval_labels(labels_path: Path) -> tuple[RetrievalManifest | None, list[Failure]]:
    parsed, json_err = _load_json_value_strict(labels_path, missing_criterion="missing_retrieval_labels")
    if json_err is not None:
        criterion = json_err.criterion if json_err.criterion == "missing_retrieval_labels" else "invalid_retrieval_labels"
        return None, [Failure(criterion, json_err.message, file=labels_path.name)]
    if not isinstance(parsed, list):
        return None, [Failure("invalid_retrieval_labels", "Retrieval labels manifest must be a JSON array.", file=labels_path.name)]
    try:
        raw_bytes = labels_path.read_bytes()
        labels = QUERY_LABELS_ADAPTER.validate_python(parsed)
    except (OSError, ValidationError):
        return None, [Failure("invalid_retrieval_labels", "Retrieval labels manifest failed schema validation.", file=labels_path.name)]
    if (
        len(labels) < 30 or len({item.id for item in labels}) != len(labels)
        or {item.category for item in labels} != {"exact", "paraphrase", "version_conflict", "unanswerable"}
        or any((item.category == "unanswerable") == bool(item.expected) for item in labels)
    ):
        return None, [Failure("invalid_retrieval_labels", "Retrieval labels manifest failed invariant checks.", file=labels_path.name)]
    return RetrievalManifest(
        labels=tuple(labels),
        labels_by_id={item.id: item for item in labels},
        answerable_ids=frozenset(item.id for item in labels if item.expected),
        unanswerable_ids=frozenset(item.id for item in labels if not item.expected),
        labels_sha256=sha256(raw_bytes).hexdigest(),
    ), []


def check_artifacts(
    artifacts_dir: Path, *, suite_path: Path = SUITE_PATH,
    retrieval_labels_path: Path = LABELS_PATH,
    profile_name: str = "stub-matrix", expected_revision: str | None = None,
    expected_snapshot: str | None = None,
) -> dict[str, Any]:
    profile = PROFILES[profile_name]
    expected_counts = {
        "splits": {
            split: {
                "cases": profile.split_case_counts[split],
                "smoke_attempts": profile.expected_smoke_runs(split),
                "matrix_attempts": profile.expected_matrix_runs(split),
            }
            for split in SPLITS
        },
        "total": {
            "unique_cases": sum(profile.split_case_counts.values()),
            "smoke_attempts": sum(profile.expected_smoke_runs(split) for split in SPLITS),
            "matrix_attempts": sum(profile.expected_matrix_runs(split) for split in SPLITS),
        },
    }
    base_result: dict[str, Any] = {
        "profile": profile.name,
        "scope": "integrity_completeness_reproducibility",
        "semantic_correctness_verified": False,
        "note": (
            "Stage 2.3A / 2.3A.1 verifies report integrity, completeness, provenance, accounting, "
            "retrieval evidence, and recomputed derived fields only; semantic repair correctness "
            "is deferred to Stage 2.3B."
        ),
        "artifacts_dir": str(artifacts_dir),
        "expected_counts": expected_counts,
    }
    suite, suite_fp, manifest_sha, suite_failures = _load_validated_suite(suite_path, profile)
    retrieval_manifest, label_failures = _load_validated_retrieval_labels(retrieval_labels_path)
    init_failures = [*suite_failures, *label_failures]
    if suite is None or suite_fp is None or manifest_sha is None or retrieval_manifest is None or init_failures:
        return base_result | {"status": "failed", "failures": [item.to_dict() for item in init_failures]}

    suite_info = {
        "suite_version": suite.suite_version, "schema_version": suite.schema_version,
        "suite_fingerprint": suite_fp, "suite_manifest_sha256": manifest_sha,
        "retrieval_labels_sha256": retrieval_manifest.labels_sha256,
    }
    ctx = CheckContext(
        profile=profile, suite=suite, suite_fingerprint=suite_fp, suite_manifest_sha256=manifest_sha,
        retrieval_manifest=retrieval_manifest, expected_revision=expected_revision,
        expected_snapshot=expected_snapshot, cases_by_id={case.id: case for case in suite.cases},
        cases_by_split={split: suite.select(split=split) for split in SPLITS},
        expected_case_versions={case.id: case_version(suite, case) for case in suite.cases},
        expected_fixture_versions={
            case.id: build_fixture(suite.fixtures[case.fixture], INTEGRATION, seed=SEEDS[INTEGRATION]).fixture_version
            for case in suite.cases
        },
    )
    if not artifacts_dir.exists() or not artifacts_dir.is_dir():
        ctx.fail("missing_artifacts_dir", "Artifacts directory does not exist or is not a directory.")
        return base_result | {"status": "failed", "suite": suite_info, "failures": [item.to_dict() for item in ctx.failures]}

    smoke_evidence: dict[Split, SmokeSplitEvidence] = {split: validate_smoke_split(ctx, artifacts_dir, split) for split in SPLITS}
    matrix_evidence: dict[Split, MatrixSplitEvidence] = {split: validate_matrix_split(ctx, artifacts_dir, split) for split in SPLITS}
    provenance = validate_cross_artifact_provenance(ctx, smoke_evidence, matrix_evidence)

    observed_counts = {
        "splits": {
            split: {
                "cases": len(smoke_evidence[split].observed_cases | matrix_evidence[split].observed_cases),
                "smoke_cases": len(smoke_evidence[split].observed_cases),
                "smoke_attempts": smoke_evidence[split].attempt_count,
                "smoke_unique_keys": smoke_evidence[split].unique_key_count,
                "matrix_cases": len(matrix_evidence[split].observed_cases),
                "matrix_attempts": matrix_evidence[split].attempt_count,
                "matrix_unique_keys": matrix_evidence[split].unique_key_count,
            }
            for split in SPLITS
        },
        "total": {
            "smoke_unique_cases": len(set().union(*(smoke_evidence[s].observed_cases for s in SPLITS))),
            "smoke_attempts": sum(smoke_evidence[s].attempt_count for s in SPLITS),
            "smoke_unique_keys": sum(smoke_evidence[s].unique_key_count for s in SPLITS),
            "matrix_unique_cases": len(set().union(*(matrix_evidence[s].observed_cases for s in SPLITS))),
            "matrix_attempts": sum(matrix_evidence[s].attempt_count for s in SPLITS),
            "matrix_unique_keys": sum(matrix_evidence[s].unique_key_count for s in SPLITS),
        },
    }
    smoke_grade_observations = {
        split: {
            "total": smoke_evidence[split].unique_key_count,
            "outcome_matches_true": smoke_evidence[split].outcome_matches_true,
            "patch_matches_true": smoke_evidence[split].patch_matches_true,
            "observations_present_true": smoke_evidence[split].observations_present_true,
            "grade_mismatches": smoke_evidence[split].grade_mismatches,
        }
        for split in SPLITS
    }
    return base_result | {
        "status": "passed" if not ctx.failures else "failed",
        "suite": suite_info, "observed_counts": observed_counts, "provenance": provenance,
        "recomputed_smoke_grade_counts": smoke_grade_observations,
        "failures": [item.to_dict() for item in ctx.failures],
    }


def _git_sha(value: str) -> str:
    if not GIT_SHA_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a 40-character lowercase hex Git SHA")
    return value


def _sha256(value: str) -> str:
    if not SHA256_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a 64-character lowercase hex SHA-256")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_eval.py",
        description=(
            "Validate offline evaluation report integrity, completeness, provenance, "
            "accounting, retrieval evidence, and recomputed derived scores against the "
            "versioned suite and retrieval manifests. Semantic repair correctness belongs "
            "to Stage 2.3B."
        ),
    )
    parser.add_argument("--artifacts-dir", type=Path, required=True, help="Directory containing {development,validation,held-out}.{smoke,checkpoint,scored}.json")
    parser.add_argument("--suite", type=Path, default=SUITE_PATH, help=f"Path to the versioned evaluation suite manifest (default: {SUITE_PATH.name})")
    parser.add_argument("--retrieval-labels", type=Path, default=LABELS_PATH, help=f"Path to the versioned retrieval query labels manifest (default: {LABELS_PATH.name})")
    parser.add_argument("--profile", choices=tuple(sorted(PROFILES)), default="stub-matrix", help="Validation profile (default: stub-matrix)")
    parser.add_argument("--expected-revision", type=_git_sha, default=None, help="Optional 40-character lowercase hex Git revision expected in checkpoint provenance")
    parser.add_argument("--expected-snapshot", type=_sha256, default=None, help="Optional 64-character lowercase hex corpus snapshot ID expected across all artifacts")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = check_artifacts(
            args.artifacts_dir, suite_path=args.suite, retrieval_labels_path=args.retrieval_labels,
            profile_name=args.profile, expected_revision=args.expected_revision,
            expected_snapshot=args.expected_snapshot,
        )
    except Exception:
        result = {
            "status": "failed",
            "failures": [{"criterion": "unexpected_checker_error", "message": "Checker aborted due to an unexpected internal error."}],
        }
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
