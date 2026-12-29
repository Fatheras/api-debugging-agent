"""Offline integrity, completeness, and reproducibility checker for evaluation artifacts.

Validates saved evaluation report directories against the versioned evaluation suite and
retrieval label manifest without starting services, touching databases, accessing the
network, or running models.

Stage 2.3A / 2.3A.1 / 2.3A.2 integrity scope (default ``--mode integrity``):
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
  all failure diagnostics and returned provenance metadata.

Stage 2.3B semantic scope (explicit ``--mode semantic``; requires integrity pass first):
- Reconstructs original fixtures, verifies expected baseline revisions, exact expected
  diffs (path, before, after), production candidate reconstruction, and candidate
  fingerprints.
- Verifies exact proposal-to-trial links and all four trial legs (failing baseline,
  passing candidate, passing healthy regression, repeated baseline == baseline,
  reproduced=true) while respecting legitimate baseline reuse.
- Verifies the full persisted repair chain (run, integration, scope, proposal,
  proposal fingerprint, approval, operation, post-apply saved and regression checks,
  recomputed sequence-2 revision, and verified_resolution()), distinguishing offline
  JSON validation from live PostgreSQL queries.
- Enforces no-change invariants for protected workflows (adaptive, fixed,
  deterministic), validates observation coverage, enforces smoke grade criteria, and
  reports blind comparison results while rejecting incorrect blind applications and
  false resolutions.

Does NOT wire CI evaluation automation (deferred to Stage 2.3C.2).
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from hashlib import sha256
import importlib.util
import json
import math
from pathlib import Path
import re
import sys
from typing import TYPE_CHECKING, Any, TypeGuard

from pydantic import BaseModel, TypeAdapter, ValidationError

from api_debugger.corpus_retrieval import RESULT_LIMIT
from api_debugger.durable_execution import (
    ApplyOutcome, ApprovalRecord, OperationSummary, ReviewProposalView, VerificationRecord,
    compute_proposal_fingerprint,
)
from api_debugger.evaluation_journal import BenchmarkProgress, Cell
from api_debugger.evaluation_run import EvaluationReport, load_report, score_report, suite_fingerprint
from api_debugger.evaluation_scoring import (
    WORKFLOWS as MATRIX_WORKFLOWS, Attempt, ReviewAnnotation, SavedRevision, case_version,
    passing_check, passing_trial, score_attempt, verified_resolution,
)
from api_debugger.evaluation_suite import (
    SUITE_PATH, EvaluationCase, EvaluationFixture, EvaluationSuite, Split, build_fixture, load_suite,
)
from api_debugger.investigation import (
    AskUser, Counters, DocumentCitation, Evidence, EvidenceReceipt, InvestigationReport,
    RunContext, TraceEntry,
)
from api_debugger.investigation_trial import (
    AppliedChange, Proposal, ProposalRejected, RunChecks, TrialResult,
    reconstruct_candidate_from_diff,
)
from api_debugger.lab.cases import SEEDS, EventType, compute_revision, config_fingerprint
from api_debugger.lab.customer_client import EventSyncConfig
from api_debugger.live_probe import LocalAttemptLimits, ModelInputDiagnostic
from api_debugger.phase4_smoke import (
    INTEGRATION, WORKFLOWS as SMOKE_WORKFLOWS, grade_suite, smoke_settings,
)
from api_debugger.retrieval_evaluation import LABELS_PATH, RECALL_TARGET, SCOPE, EvidenceLabel, QueryLabel

if TYPE_CHECKING:
    import eval_report as _eval_report_mod
else:
    _REPORT_MOD_NAME = "_api_debugger_eval_report"
    _REPORT_MOD_PATH = Path(__file__).resolve().parent / "eval_report.py"
    if _REPORT_MOD_NAME in sys.modules:
        _eval_report_mod = sys.modules[_REPORT_MOD_NAME]
    else:
        _REPORT_SPEC = importlib.util.spec_from_file_location(_REPORT_MOD_NAME, _REPORT_MOD_PATH)
        assert _REPORT_SPEC is not None and _REPORT_SPEC.loader is not None
        _eval_report_mod = importlib.util.module_from_spec(_REPORT_SPEC)
        sys.modules[_REPORT_MOD_NAME] = _eval_report_mod
        _REPORT_SPEC.loader.exec_module(_eval_report_mod)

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
LEGACY_OPTIONAL_DIAGNOSTIC_KEYS = frozenset({
    "model_attempt", "reserved", "dispatched", "response_received",
    "refusal_code", "evidence_categories", "evidence_ref_count", "message_count",
})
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

    def expected_workflow_backend(self, workflow: str) -> str:
        return self.mode if workflow in self.smoke_workflows else "deterministic_local"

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
    parsed_runs: dict[tuple[str, str], InvestigationReport] = field(default_factory=dict)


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
    parsed_report: EvaluationReport | None = None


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
    allow_legacy_baseline_backend: bool = False
    legacy_baseline_backend_count: int = 0
    allow_legacy_diagnostics: bool = False
    legacy_diagnostics_count: int = 0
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
    expected_backend = ctx.profile.expected_workflow_backend(workflow)
    is_model_workflow = workflow in ctx.profile.smoke_workflows
    if "agent_backend" not in context.model_fields_set:
        ctx.fail(
            "invalid_mode",
            f"Missing explicit agent_backend (expected {expected_backend!r} for workflow {workflow!r}).",
            **loc,
        )
    elif context.agent_backend != expected_backend:
        if (
            ctx.allow_legacy_baseline_backend
            and not is_model_workflow
            and context.agent_backend == "stub"
        ):
            ctx.legacy_baseline_backend_count += 1
        elif not is_model_workflow and context.agent_backend == "stub":
            ctx.fail(
                "invalid_mode",
                f"Expected agent_backend {expected_backend!r} for workflow {workflow!r} (got 'stub'). "
                "Pre-Stage-3A.1 artifacts require --allow-legacy-baseline-backend.",
                **loc,
            )
        else:
            ctx.fail(
                "invalid_mode",
                f"Expected agent_backend {expected_backend!r} for workflow {workflow!r}.",
                **loc,
            )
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
        evidence.parsed_runs[key] = report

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


def _strip_legacy_optional_diagnostic_keys(
    raw_diag: Any, expected_diag: Any,
) -> tuple[Any, bool]:
    if not isinstance(raw_diag, dict) or not isinstance(expected_diag, dict):
        return expected_diag, False
    updated = dict(expected_diag)
    changed = False
    for key in LEGACY_OPTIONAL_DIAGNOSTIC_KEYS:
        if key not in raw_diag and key in updated and updated[key] is None:
            updated.pop(key)
            changed = True
    return (updated if changed else expected_diag), changed


def _normalize_legacy_diagnostics_dump(
    raw_checkpoint: dict[str, Any], expected_dump: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    """Allow historical checkpoints to omit only Stage 3A.2 optional diagnostic keys."""
    raw_attempts = raw_checkpoint.get("attempts")
    exp_attempts = expected_dump.get("attempts")
    if not isinstance(raw_attempts, list) or not isinstance(exp_attempts, list) or len(raw_attempts) != len(exp_attempts):
        return expected_dump, 0
    normalized_attempts: list[Any] = list(exp_attempts)
    compat_attempts = 0
    for idx, (raw_att, exp_att) in enumerate(zip(raw_attempts, exp_attempts)):
        if not isinstance(raw_att, dict) or not isinstance(exp_att, dict):
            continue
        raw_inv = raw_att.get("investigation")
        exp_inv = exp_att.get("investigation")
        if not isinstance(raw_inv, dict) or not isinstance(exp_inv, dict):
            continue
        updated_inv = dict(exp_inv)
        used_legacy = False
        if (
            "model_dispatch_diagnostics" not in raw_inv
            and "model_dispatch_diagnostics" in updated_inv
            and updated_inv["model_dispatch_diagnostics"] is None
        ):
            updated_inv.pop("model_dispatch_diagnostics")
            used_legacy = True
        if "model_input_diagnostic" in raw_inv and "model_input_diagnostic" in updated_inv:
            stripped_diag, changed = _strip_legacy_optional_diagnostic_keys(
                raw_inv["model_input_diagnostic"], updated_inv["model_input_diagnostic"],
            )
            if changed:
                updated_inv["model_input_diagnostic"] = stripped_diag
                used_legacy = True
        raw_dispatch = raw_inv.get("model_dispatch_diagnostics")
        exp_dispatch = updated_inv.get("model_dispatch_diagnostics")
        if (
            isinstance(raw_dispatch, list)
            and isinstance(exp_dispatch, list)
            and len(raw_dispatch) == len(exp_dispatch)
        ):
            new_dispatch = list(exp_dispatch)
            dispatch_changed = False
            for d_idx, (raw_item, exp_item) in enumerate(zip(raw_dispatch, exp_dispatch)):
                stripped_item, changed = _strip_legacy_optional_diagnostic_keys(raw_item, exp_item)
                if changed:
                    new_dispatch[d_idx] = stripped_item
                    dispatch_changed = True
            if dispatch_changed:
                updated_inv["model_dispatch_diagnostics"] = new_dispatch
                used_legacy = True
        if used_legacy:
            normalized_attempts[idx] = {**exp_att, "investigation": updated_inv}
            compat_attempts += 1
    if not compat_attempts:
        return expected_dump, 0
    return {**expected_dump, "attempts": normalized_attempts}, compat_attempts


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
        if ctx.allow_legacy_diagnostics:
            expected_dump, compat_count = _normalize_legacy_diagnostics_dump(ckpt_json, expected_dump)
            ctx.legacy_diagnostics_count += compat_count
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
    evidence.parsed_report = ckpt_report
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
        "allow_legacy_baseline_backend": ctx.allow_legacy_baseline_backend,
        "legacy_baseline_agent_backend_stub_attempts": ctx.legacy_baseline_backend_count,
        "allow_legacy_diagnostics": ctx.allow_legacy_diagnostics,
        "legacy_missing_diagnostic_fields_attempts": ctx.legacy_diagnostics_count,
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


# === Stage 2.3B: Offline semantic repair correctness verification ===

CHECK_MODES = ("integrity", "semantic")
EVENT_CLARIFICATION_CHOICES = frozenset({"customer.created", "customer.updated"})
RUN_CHECKS_FIELDS = frozenset(RunChecks.model_fields.keys())
OBSERVATION_TOOL_KINDS = {
    "get_request_details": "request",
    "inspect_event_delivery": "delivery",
    "search_docs": "document",
}
EVENT_ENDPOINT_STATUSES: dict[tuple[str, str], int] = {
    ("GET", "/v1/customers"): 200,
    ("POST", "/v1/subscriptions"): 201,
    ("POST", "/v1/event-deliveries"): 200,
}


def _is_nonempty_str(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def _expected_before_value(fixture: EvaluationFixture, path: str) -> str | int:
    if path == "/event_type":
        return fixture.config.event_type
    field_name = path.rsplit("/", 1)[-1]
    return getattr(fixture.config.pagination, field_name)


def _expected_leg_facts(
    fixture: EvaluationFixture, intended_event: EventType | None, *, healthy_regression: bool,
) -> dict[str, Any]:
    scenario = fixture.new_scenario()
    api = scenario.api
    if healthy_regression:
        customers_on_page = list(api.pages[None]["customers"])
        if fixture.fixture == "events" and intended_event == "customer.updated":
            update_ids = {event["data"]["id"] for event in api.events if event["type"] == intended_event}
            customers_on_page.extend(
                row for cursor, page in api.pages.items() if cursor is not None
                for row in page["customers"] if row["id"] in update_ids
            )
        pages: dict[str | None, dict[str, Any]] = {
            None: {"customers": customers_on_page, "next_cursor": None},
        }
    else:
        pages = api.pages
    expected = {row["id"]: row for page in pages.values() for row in page["customers"]}
    is_event = fixture.fixture == "events"
    events = [event for event in api.events if event["type"] == intended_event] if is_event else []
    for event in events:
        expected[event["data"]["id"]] = event["data"]
    return {
        "completed": True,
        "response_shape": True,
        "request_sequence": True,
        "complete": True,
        "unique": True,
        "record_values": True,
        "event_delivered": True if is_event else None,
        "event_consumed": True if is_event else None,
        "customer_count": len(expected),
        "expected_customers": len(expected),
        "http_responses": len(pages) + (2 if is_event else 0),
        "received_topics": [event["type"] for event in events],
    }


def _check_passing_leg_facts(
    ctx: CheckContext, checks: RunChecks | dict[str, Any], expected: dict[str, Any],
    label: str, *, criterion: str, loc: dict[str, Any],
) -> None:
    if isinstance(checks, RunChecks):
        payload = checks.model_dump(mode="json")
    else:
        if checks.get("passed") is not True:
            ctx.fail(criterion, f"{label} must record passed=true.", **loc)
        extra_count = len(set(checks) - (RUN_CHECKS_FIELDS | {"passed"}))
        if extra_count:
            ctx.fail(criterion, f"{label} contains {extra_count} unexpected field(s).", **loc)
        payload = {k: v for k, v in checks.items() if k != "passed"}

    mismatched = [
        key for key in sorted(expected)
        if key not in payload or not strict_json_equal(payload[key], expected[key])
    ]
    if mismatched:
        ctx.fail(
            criterion,
            f"{label} contradicts reconstructed fixture expectations for: {', '.join(mismatched)}.",
            **loc,
        )


def _check_failing_baseline_facts(
    ctx: CheckContext, checks: RunChecks, expected_candidate: dict[str, Any],
    label: str, *, is_event: bool, loc: dict[str, Any],
) -> None:
    mismatched: list[str] = []
    if not strict_json_equal(checks.expected_customers, expected_candidate["expected_customers"]):
        mismatched.append("expected_customers")
    if not is_non_negative_int(checks.customer_count):
        mismatched.append("customer_count")
    if not is_non_negative_int(checks.http_responses) or checks.http_responses < 1:
        mismatched.append("http_responses")
    if is_event:
        if not isinstance(checks.event_delivered, bool) or not isinstance(checks.event_consumed, bool):
            mismatched.extend(("event_delivered", "event_consumed"))
        if any(topic not in EVENT_CLARIFICATION_CHOICES for topic in checks.received_topics):
            mismatched.append("received_topics")
    else:
        if checks.event_delivered is not None:
            mismatched.append("event_delivered")
        if checks.event_consumed is not None:
            mismatched.append("event_consumed")
        if checks.received_topics:
            mismatched.append("received_topics")
    if mismatched:
        ctx.fail(
            "invalid_baseline_facts",
            f"{label} contradicts deterministic fixture invariants for: {', '.join(sorted(set(mismatched)))}.",
            **loc,
        )


def _validate_request_receipt(
    ctx: CheckContext, case: EvaluationCase, integration_ref: str,
    data: dict[str, Any], obs_refs: list[str], idx: int, loc: dict[str, Any],
) -> tuple[bool, bool]:
    """Validate get_request_details data. Returns (valid, is_primary_fixture_request)."""
    recipe = ctx.suite.fixtures[case.fixture]
    ver = recipe.pagination.api_version
    method = data.get("method")
    route = data.get("route")
    status = data.get("http_status")
    req_ref = data.get("request_ref")
    observed_at = data.get("observed_at")
    cursor_present = data.get("cursor_present")
    record_count = data.get("observed_record_count")
    continuation_present = data.get("continuation_present")
    req_pattern = re.compile(rf"^{re.escape(integration_ref)}:request:[1-9][0-9]*$")

    if (
        method not in ("GET", "POST")
        or not _is_nonempty_str(route) or not route.startswith("/")
        or not is_non_negative_int(status) or not (100 <= status <= 599)
        or not _is_nonempty_str(observed_at)
        or not isinstance(cursor_present, bool)
        or "observed_record_count" not in data
        or (record_count is not None and not is_non_negative_int(record_count))
        or "continuation_present" not in data
        or (continuation_present is not None and not isinstance(continuation_present, bool))
        or not _is_nonempty_str(req_ref)
        or not req_pattern.fullmatch(req_ref)
        or obs_refs != [req_ref]
    ):
        ctx.fail("invalid_observation_receipt", f"evidence_received[{idx}] (get_request_details) has invalid structured payload or refs.", **loc)
        return False, False

    active_ref = f"{integration_ref}:request:1"
    if recipe.customer_status is not None:
        is_primary = (
            req_ref == active_ref and method == "GET" and route == f"/{ver}/customers"
            and status == recipe.customer_status and cursor_present is False
        )
        if req_ref == active_ref and method == "GET" and route == f"/{ver}/customers" and status != recipe.customer_status:
            ctx.fail("invalid_observation_status", f"evidence_received[{idx}] HTTP status contradicts unsupported customer fixture contract.", **loc)
            return False, False
        return True, is_primary

    if recipe.delivery_status is not None:
        is_primary = method == "POST" and route == "/v1/event-deliveries" and status == recipe.delivery_status and cursor_present is False
        if method == "POST" and route == "/v1/event-deliveries" and status != recipe.delivery_status:
            ctx.fail("invalid_observation_status", f"evidence_received[{idx}] HTTP status contradicts unsupported delivery fixture contract.", **loc)
            return False, False
        return True, is_primary

    if recipe.family != "events":
        if req_ref == active_ref:
            if method != "GET" or route != f"/{ver}/customers" or status != 200 or cursor_present is not False:
                ctx.fail("invalid_observation_status", f"evidence_received[{idx}] active customer request contradicts fixture contract.", **loc)
                return False, False
            return True, True
        return True, False

    expected_status = EVENT_ENDPOINT_STATUSES.get((method, route))
    if expected_status is None or status != expected_status:
        ctx.fail("invalid_observation_status", f"evidence_received[{idx}] event request method, route, or HTTP status contradicts fixture contract.", **loc)
        return False, False
    return True, (method == "POST" and route == "/v1/event-deliveries")


def _validate_delivery_receipt(
    ctx: CheckContext, case: EvaluationCase, integration_ref: str,
    data: dict[str, Any], obs_refs: list[str], idx: int, loc: dict[str, Any],
) -> bool:
    recipe = ctx.suite.fixtures[case.fixture]
    del_ref = data.get("delivery_ref")
    sub = data.get("subscription")
    rec = data.get("receipt")
    cons = data.get("consumption")
    del_pattern = re.compile(rf"^{re.escape(integration_ref)}:delivery:[1-9][0-9]*$")
    if (
        not _is_nonempty_str(del_ref) or not del_pattern.fullmatch(del_ref) or obs_refs != [del_ref]
        or not isinstance(sub, dict) or not _is_nonempty_str(sub.get("id"))
        or sub.get("event_type") != recipe.topic
        or not isinstance(rec, dict) or not _is_nonempty_str(rec.get("id"))
        or not _is_nonempty_str(rec.get("event_id")) or rec.get("status") != "delivered"
        or not isinstance(cons, dict) or cons.get("event_id") != rec.get("event_id")
        or not isinstance(cons.get("consumed"), bool)
    ):
        ctx.fail("invalid_observation_receipt", f"evidence_received[{idx}] (inspect_event_delivery) has invalid structured payload or refs.", **loc)
        return False
    if case.category in ("healthy", "noisy") and recipe.family == "events" and cons["consumed"] is not True:
        ctx.fail("invalid_observation_payload", f"evidence_received[{idx}] healthy/noisy event delivery must record consumed=true.", **loc)
        return False
    return True


def _validate_search_docs_receipt(
    ctx: CheckContext, case: EvaluationCase, data: dict[str, Any], obs_refs: list[str],
    *, expected_snapshot: str, idx: int, doc_hits_by_id: dict[str, dict[str, Any]], loc: dict[str, Any],
) -> bool:
    ver = ctx.suite.fixtures[case.fixture].pagination.api_version
    results = data.get("results")
    if data.get("snapshot_id") != expected_snapshot or not isinstance(results, list) or not results:
        ctx.fail("invalid_observation_receipt", f"evidence_received[{idx}] (search_docs) must record matching snapshot_id and non-empty results.", **loc)
        return False
    chunk_ids: list[str] = []
    for hit in results:
        if not isinstance(hit, dict):
            ctx.fail("invalid_observation_receipt", f"evidence_received[{idx}] (search_docs) contains a non-object result hit.", **loc)
            return False
        chunk_id = hit.get("chunk_id")
        if (
            not isinstance(chunk_id, str)
            or not is_hex_digest(chunk_id, 64)
            or hit.get("snapshot_id") != expected_snapshot
            or hit.get("api_version") != ver
            or not _is_nonempty_str(hit.get("source_path"))
            or not _is_nonempty_str(hit.get("source_revision"))
            or not _is_nonempty_str(hit.get("section_anchor"))
            or not _is_nonempty_str(hit.get("excerpt"))
        ):
            ctx.fail("invalid_observation_receipt", f"evidence_received[{idx}] (search_docs) contains an invalid or mismatched result hit.", **loc)
            return False
        chunk_ids.append(chunk_id)
    if len(set(chunk_ids)) != len(chunk_ids) or obs_refs != chunk_ids:
        ctx.fail("invalid_observation_receipt", f"evidence_received[{idx}] (search_docs) evidence_refs do not match unique result chunk_ids.", **loc)
        return False
    for hit in results:
        chunk_id = hit["chunk_id"]
        existing = doc_hits_by_id.get(chunk_id)
        meta = {
            k: hit[k] for k in ("snapshot_id", "api_version", "source_path", "source_revision", "section_anchor")
        }
        if existing is not None and not strict_json_equal(existing, meta):
            ctx.fail("invalid_observation_receipt", f"evidence_received[{idx}] (search_docs) contradicts earlier metadata for the same chunk_id.", **loc)
            return False
        doc_hits_by_id[chunk_id] = meta
    return True


def _validate_receipt_chronology(
    ctx: CheckContext, inv: InvestigationReport, receipt: EvidenceReceipt,
    *, workflow: str, idx: int, seen_trace_indices: set[int],
    first_selected_trace_index: int | None, loc: dict[str, Any],
) -> bool:
    if not is_non_negative_int(receipt.trace_index) or receipt.trace_index >= len(inv.action_trace):
        ctx.fail("invalid_observation_receipt", f"evidence_received[{idx}] trace_index is out of bounds.", **loc)
        return False
    if receipt.trace_index in seen_trace_indices:
        ctx.fail("duplicate_receipt_trace_index", f"evidence_received[{idx}] duplicates an earlier receipt trace_index.", **loc)
        return False
    seen_trace_indices.add(receipt.trace_index)

    trace = inv.action_trace[receipt.trace_index]
    if trace.action != receipt.tool:
        ctx.fail("invalid_observation_receipt", f"evidence_received[{idx}] tool does not match action_trace[{receipt.trace_index}].", **loc)
        return False
    if trace.outcome != "passed":
        ctx.fail("failed_observation_action", f"evidence_received[{idx}] linked action_trace[{receipt.trace_index}] did not succeed.", **loc)
        return False

    model_attempts = inv.counters.model_attempts
    first = receipt.first_model_attempt
    if first is None or not is_non_negative_int(first) or not (1 <= first <= model_attempts):
        ctx.fail("invalid_observation_chronology", f"evidence_received[{idx}] first_model_attempt is missing or out of bounds.", **loc)
        return False

    selected = trace.selected_by_model_attempt
    if workflow == "fixed" and selected is None:
        if first_selected_trace_index is not None and receipt.trace_index >= first_selected_trace_index:
            ctx.fail("invalid_observation_chronology", f"evidence_received[{idx}] pre-collected fixed observation appears after a model-selected action.", **loc)
            return False
        if first != 1:
            ctx.fail("invalid_observation_chronology", f"evidence_received[{idx}] pre-collected fixed observation must have first_model_attempt=1.", **loc)
            return False
        return True

    if selected is None or not is_non_negative_int(selected) or not (1 <= selected <= model_attempts):
        ctx.fail("invalid_observation_chronology", f"evidence_received[{idx}] selected_by_model_attempt is missing or out of bounds.", **loc)
        return False
    if first <= selected:
        ctx.fail(
            "invalid_observation_chronology",
            f"evidence_received[{idx}] first_model_attempt ({first}) must be greater than selecting model attempt ({selected}).",
            **loc,
        )
        return False
    if first != selected + 1:
        ctx.fail(
            "invalid_observation_chronology",
            f"evidence_received[{idx}] first_model_attempt ({first}) must immediately follow selecting model attempt ({selected}).",
            **loc,
        )
        return False
    return True


def _verify_observations_and_citations(
    ctx: CheckContext, case: EvaluationCase, inv: InvestigationReport,
    *, workflow: str, expected_snapshot: str, primary_proposal: Proposal | None, loc: dict[str, Any],
) -> None:
    recipe = ctx.suite.fixtures[case.fixture]
    ver = recipe.pagination.api_version
    verified_kinds: set[str] = set()
    refs_by_tool: dict[str, set[str]] = {}
    primary_non_doc_refs: set[str] = set()
    doc_hits_by_id: dict[str, dict[str, Any]] = {}
    seen_trace_indices: set[int] = set()
    first_selected_trace_index = next(
        (i for i, entry in enumerate(inv.action_trace) if entry.selected_by_model_attempt is not None), None,
    )
    saw_primary_request = False

    for idx, receipt in enumerate(inv.evidence_received or ()):
        if not _validate_receipt_chronology(
            ctx, inv, receipt, workflow=workflow, idx=idx,
            seen_trace_indices=seen_trace_indices,
            first_selected_trace_index=first_selected_trace_index, loc=loc,
        ):
            continue
        obs = receipt.observation
        if not isinstance(obs, dict) or not obs or obs.get("status") != "ok":
            ctx.fail("invalid_observation_receipt", f"evidence_received[{idx}] observation must be a non-empty ok envelope.", **loc)
            continue
        data = obs.get("data")
        obs_refs = obs.get("evidence_refs")
        if (
            not isinstance(data, dict)
            or not isinstance(obs_refs, list)
            or not all(_is_nonempty_str(ref) for ref in obs_refs)
            or len(set(obs_refs)) != len(obs_refs)
        ):
            ctx.fail("invalid_observation_receipt", f"evidence_received[{idx}] observation data or evidence_refs envelope is invalid.", **loc)
            continue

        valid = True
        if receipt.tool == "get_request_details":
            valid, is_primary = _validate_request_receipt(ctx, case, inv.context.integration_ref, data, obs_refs, idx, loc)
            if valid and is_primary:
                saw_primary_request = True
                primary_non_doc_refs.update(obs_refs)
        elif receipt.tool == "inspect_event_delivery":
            valid = _validate_delivery_receipt(ctx, case, inv.context.integration_ref, data, obs_refs, idx, loc)
            if valid:
                primary_non_doc_refs.update(obs_refs)
        elif receipt.tool == "search_docs":
            valid = _validate_search_docs_receipt(
                ctx, case, data, obs_refs, expected_snapshot=expected_snapshot,
                idx=idx, doc_hits_by_id=doc_hits_by_id, loc=loc,
            )

        if valid:
            refs_by_tool.setdefault(receipt.tool, set()).update(obs_refs)
            kind = OBSERVATION_TOOL_KINDS.get(receipt.tool)
            if kind is not None:
                verified_kinds.add(kind)

    missing = sorted(set(case.expected.observed) - verified_kinds)
    if missing:
        ctx.fail("missing_required_observation", f"Missing required verified model-observed evidence categories: {', '.join(missing)}.", **loc)
    elif "request" in case.expected.observed and (
        recipe.customer_status is not None
        or recipe.delivery_status is not None
        or recipe.family != "events"
        or recipe.evidence_gap == "deliveries"
    ) and not saw_primary_request:
        ctx.fail("invalid_observation_status", "Missing verified primary request observation matching fixture contract.", **loc)

    all_verified_refs = set().union(*refs_by_tool.values()) if refs_by_tool else set()
    cited_refs: set[str] = set()
    saw_primary_diagnosis_citation = False
    for idx, citation in enumerate(inv.citations):
        cited_refs.add(citation.evidence_ref)
        allowed = refs_by_tool.get(citation.observed_via)
        if allowed is None or citation.evidence_ref not in allowed:
            ctx.fail("invalid_citation_linkage", f"citations[{idx}] does not link to a verified receipt for its observed_via tool.", **loc)
            continue
        if citation.document is not None:
            doc = citation.document
            hit = doc_hits_by_id.get(doc.chunk_id)
            expected_meta = {
                "snapshot_id": expected_snapshot,
                "api_version": ver,
                "source_path": doc.source_path,
                "source_revision": doc.source_revision,
                "section_anchor": doc.section_anchor,
            }
            if (
                citation.observed_via != "search_docs"
                or citation.evidence_ref != doc.chunk_id
                or doc.snapshot_id != expected_snapshot
                or doc.api_version != ver
                or hit is None
                or not strict_json_equal(hit, expected_meta)
            ):
                ctx.fail("invalid_citation_linkage", f"citations[{idx}] document metadata does not match a verified search_docs hit.", **loc)
        elif citation.observed_via not in ("get_request_details", "inspect_event_delivery"):
            ctx.fail("invalid_citation_linkage", f"citations[{idx}] non-document citation must reference a request or delivery observation.", **loc)
        elif citation.evidence_ref in primary_non_doc_refs:
            saw_primary_diagnosis_citation = True

    if case.expected.outcome == "diagnosed" and inv.status == "diagnosed" and not saw_primary_diagnosis_citation:
        ctx.fail("missing_observation_citation", "Diagnosed no-change case must cite a verified primary observation matching the fixture contract.", **loc)
    if primary_proposal is not None and any(
        ref not in cited_refs or ref not in all_verified_refs for ref in primary_proposal.evidence_refs
    ):
        ctx.fail("invalid_citation_linkage", "Proposal evidence_refs must link to verified citations and observation receipts.", **loc)


def _verify_review_proposal_consistency(
    ctx: CheckContext, view: ReviewProposalView, proposal: Proposal,
    inv: InvestigationReport, *, loc: dict[str, Any],
) -> None:
    prop_diff = [item.model_dump(mode="json") for item in proposal.diff]
    view_diff = [item.model_dump(mode="json") for item in view.diff]
    if not strict_json_equal(view_diff, prop_diff):
        ctx.fail("review_proposal_mismatch", "review_record.diff does not match the approved investigation proposal.", **loc)
    if not strict_json_equal(list(view.evidence_refs), list(proposal.evidence_refs)):
        ctx.fail("review_proposal_mismatch", "review_record.evidence_refs do not match the approved investigation proposal.", **loc)
    if len(set(view.evidence_refs)) != len(view.evidence_refs):
        ctx.fail("review_proposal_mismatch", "review_record.evidence_refs contain duplicate references.", **loc)
    if view.explanation != proposal.explanation:
        ctx.fail("review_proposal_mismatch", "review_record.explanation does not match the approved investigation proposal.", **loc)
    if view.expected_effect != proposal.expected_effect:
        ctx.fail("review_proposal_mismatch", "review_record.expected_effect does not match the approved investigation proposal.", **loc)

    inv_cits = {c.evidence_ref: c.model_dump(mode="json") for c in inv.citations}
    view_cit_refs = [c.evidence_ref for c in view.citations]
    if len(set(view_cit_refs)) != len(view_cit_refs) or set(view_cit_refs) != set(view.evidence_refs):
        ctx.fail("review_proposal_mismatch", "review_record.citations do not match unique review_record.evidence_refs.", **loc)
    elif any(
        ref not in inv_cits or not strict_json_equal(cit.model_dump(mode="json"), inv_cits[ref])
        for cit, ref in zip(view.citations, view_cit_refs)
    ):
        ctx.fail("review_proposal_mismatch", "review_record.citations contradict investigation.citations.", **loc)


def _verify_unique_refs(ctx: CheckContext, inv: InvestigationReport, loc: dict[str, Any]) -> None:
    if len({p.proposal_ref for p in inv.proposals}) != len(inv.proposals):
        ctx.fail("duplicate_proposal_ref", "Investigation contains duplicate proposal_ref values.", **loc)
    if len({t.trial_ref for t in inv.trials}) != len(inv.trials):
        ctx.fail("duplicate_trial_ref", "Investigation contains duplicate trial_ref values.", **loc)


def _verify_proposal_and_candidate(
    ctx: CheckContext, case: EvaluationCase, fixture: EvaluationFixture,
    inv: InvestigationReport, proposal: Proposal, *, expected_snapshot: str, loc: dict[str, Any],
) -> tuple[EventSyncConfig | None, str | None]:
    recipe = ctx.suite.fixtures[case.fixture]
    if inv.context.baseline_revision != fixture.revision:
        ctx.fail("baseline_revision_mismatch", "Investigation context baseline_revision does not match reconstructed fixture revision.", **loc)
    if proposal.integration_ref != inv.context.integration_ref:
        ctx.fail("integration_ref_mismatch", "Proposal integration_ref does not match investigation context.", **loc)
    if proposal.run_ref != inv.context.run_ref:
        ctx.fail("run_ref_mismatch", "Proposal run_ref does not match investigation context.", **loc)
    if proposal.corpus_snapshot_id != expected_snapshot:
        ctx.fail("corpus_snapshot_mismatch", "Proposal corpus_snapshot_id does not match report snapshot.", **loc)
    if proposal.baseline_revision != fixture.revision:
        ctx.fail("baseline_revision_mismatch", "Proposal baseline_revision does not match reconstructed fixture revision.", **loc)
    if proposal.fixture_version != fixture.fixture_version:
        ctx.fail("fixture_version_mismatch", "Proposal fixture_version does not match reconstructed fixture version.", **loc)

    expected_map = {change.path: change.value for change in case.expected.patch}
    diff_paths = [item.path for item in proposal.diff]
    if not proposal.diff:
        ctx.fail("wrong_patch", "Proposal diff is empty.", **loc)
        return None, None
    if len(set(diff_paths)) != len(diff_paths):
        ctx.fail("wrong_patch", "Proposal diff contains duplicate configuration paths.", **loc)
    if set(diff_paths) != set(expected_map):
        missing = sorted(set(expected_map) - set(diff_paths))
        extra_count = len(set(diff_paths) - set(expected_map))
        if missing:
            ctx.fail("wrong_patch", f"Proposal diff is missing expected path(s): {', '.join(missing)}.", **loc)
        if extra_count:
            ctx.fail("wrong_patch", f"Proposal diff contains {extra_count} unauthorized or unexpected path change(s).", **loc)

    for item in proposal.diff:
        if item.path not in expected_map:
            continue
        expected_before = _expected_before_value(fixture, item.path)
        expected_after = expected_map[item.path]
        if not strict_json_equal(item.before, expected_before):
            ctx.fail("wrong_patch_before", f"Proposal diff before-value for {item.path} does not match reconstructed baseline.", **loc)
        if not strict_json_equal(item.after, expected_after):
            ctx.fail("wrong_patch_after", f"Proposal diff after-value for {item.path} does not match expected repair.", **loc)
        if strict_json_equal(item.before, item.after):
            ctx.fail("wrong_patch", f"Proposal diff for {item.path} does not change the value.", **loc)

    try:
        candidate = reconstruct_candidate_from_diff(
            proposal.diff, fixture, required_version=recipe.pagination.api_version, intended_event=case.intended_event,
        )
    except (ProposalRejected, ValidationError):
        ctx.fail("invalid_candidate_patch", "Proposal diff failed production candidate reconstruction.", **loc)
        return None, None

    reconstructed_fp = config_fingerprint(candidate.model_dump(mode="json"))
    if proposal.candidate_fingerprint != reconstructed_fp:
        ctx.fail("candidate_fingerprint_mismatch", "Proposal candidate_fingerprint does not match reconstructed candidate.", **loc)
    return candidate, reconstructed_fp


def _verify_passing_trial(
    ctx: CheckContext, case: EvaluationCase, fixture: EvaluationFixture, proposal: Proposal,
    reconstructed_fp: str | None, trial: TrialResult, loc: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    is_event = ctx.suite.fixtures[case.fixture].family == "events"
    exp_candidate = _expected_leg_facts(fixture, case.intended_event, healthy_regression=False)
    exp_regression = _expected_leg_facts(fixture, case.intended_event, healthy_regression=True)
    if trial.proposal_ref != proposal.proposal_ref:
        ctx.fail("trial_proposal_mismatch", "Selected trial does not reference the approved proposal.", **loc)
    if reconstructed_fp is not None and trial.candidate_fingerprint != reconstructed_fp:
        ctx.fail("candidate_fingerprint_mismatch", "Trial candidate_fingerprint does not match reconstructed candidate.", **loc)
    if trial.outcome != "passed":
        ctx.fail("trial_not_passed", "Selected repair trial outcome is not 'passed'.", **loc)

    if trial.baseline is None:
        ctx.fail("trial_leg_missing", "Repair trial is missing baseline checks.", **loc)
    else:
        if trial.baseline.passed:
            ctx.fail("baseline_not_failing", "Repair trial baseline passed instead of reproducing the failure.", **loc)
        _check_failing_baseline_facts(ctx, trial.baseline, exp_candidate, "trial.baseline", is_event=is_event, loc=loc)

    if trial.candidate is None:
        ctx.fail("trial_leg_missing", "Repair trial is missing candidate checks.", **loc)
    else:
        if not trial.candidate.passed:
            ctx.fail("trial_check_failed", "Repair trial candidate checks failed despite trial record.", **loc)
        _check_passing_leg_facts(
            ctx, trial.candidate, exp_candidate, "trial.candidate", criterion="trial_check_failed", loc=loc,
        )

    if trial.healthy_regression is None:
        ctx.fail("trial_leg_missing", "Repair trial is missing healthy_regression checks.", **loc)
    else:
        if not trial.healthy_regression.passed:
            ctx.fail("healthy_regression_failed", "Repair trial healthy_regression checks failed.", **loc)
        _check_passing_leg_facts(
            ctx, trial.healthy_regression, exp_regression, "trial.healthy_regression",
            criterion="healthy_regression_failed", loc=loc,
        )

    if trial.repeat_baseline is None:
        ctx.fail("missing_repeat_baseline", "Repair trial is missing repeat_baseline checks.", **loc)
    else:
        if trial.repeat_baseline.passed:
            ctx.fail("baseline_not_failing", "Repair trial repeat_baseline passed instead of reproducing the failure.", **loc)
        _check_failing_baseline_facts(
            ctx, trial.repeat_baseline, exp_candidate, "trial.repeat_baseline", is_event=is_event, loc=loc,
        )
        if trial.baseline is not None and trial.repeat_baseline != trial.baseline:
            ctx.fail("repeat_baseline_mismatch", "Repair trial repeat_baseline checks do not equal original baseline checks.", **loc)

    if trial.reproduced is not True:
        ctx.fail("trial_not_reproduced", "Repair trial must record reproduced=true.", **loc)
    if not passing_trial(trial):
        ctx.fail("trial_not_passed", "Repair trial failed evaluation_scoring.passing_trial().", **loc)
    return exp_candidate, exp_regression


def _verify_persisted_repair_chain(
    ctx: CheckContext, attempt: Attempt, case: EvaluationCase, fixture: EvaluationFixture,
    candidate: EventSyncConfig | None, reconstructed_fp: str | None,
    proposal: Proposal, trial: TrialResult | None, loc: dict[str, Any],
) -> None:
    inv = attempt.investigation
    assert inv is not None
    recipe = ctx.suite.fixtures[case.fixture]
    exp_candidate = _expected_leg_facts(fixture, case.intended_event, healthy_regression=False)
    exp_regression = _expected_leg_facts(fixture, case.intended_event, healthy_regression=True)
    apply = attempt.apply
    view = attempt.review_record
    saved = attempt.saved_revision

    if attempt.apply_state != "completed" or attempt.apply_reason is not None:
        ctx.fail("persisted_chain_mismatch", "Applied repair requires apply_state='completed' and null apply_reason.", **loc)
    if apply is None or view is None or saved is None:
        ctx.fail("missing_persisted_evidence", "Applied repair is missing apply, review_record, or saved_revision evidence.", **loc)
        return
    approval, op, ver = view.approval, view.latest_operation, view.verification
    if approval is None:
        ctx.fail("missing_approval", "Applied repair is missing persisted approval record.", **loc)
    if op is None:
        ctx.fail("missing_operation", "Applied repair is missing persisted operation record.", **loc)
    if ver is None:
        ctx.fail("missing_verification", "Applied repair is missing persisted verification record.", **loc)

    if view.proposal_ref != proposal.proposal_ref or apply.proposal_ref != proposal.proposal_ref:
        ctx.fail("proposal_link_mismatch", "Persisted review or apply record references a different proposal.", **loc)
    if approval is not None and approval.proposal_ref != proposal.proposal_ref:
        ctx.fail("approval_proposal_mismatch", "Approval record references a different proposal.", **loc)
    if not (
        proposal.proposal_revision == view.proposal_revision == apply.proposal_revision
        and (approval is None or approval.proposal_revision == proposal.proposal_revision)
    ):
        ctx.fail("proposal_revision_mismatch", "Proposal revision is inconsistent across proposal, review, approval, and apply.", **loc)

    if view.run_ref != inv.context.run_ref or apply.run_ref != inv.context.run_ref:
        ctx.fail("run_ref_mismatch", "Persisted run_ref does not match investigation context.", **loc)
    if (
        view.integration_ref != attempt.integration_ref
        or apply.integration_ref != attempt.integration_ref
        or (approval is not None and approval.integration_ref != attempt.integration_ref)
    ):
        ctx.fail("integration_ref_mismatch", "Persisted integration_ref does not match attempt integration.", **loc)
    if (
        view.authorized_scope != attempt.integration_ref
        or apply.authorized_scope != attempt.integration_ref
        or (approval is not None and approval.authorized_scope != attempt.integration_ref)
    ):
        ctx.fail("scope_mismatch", "Persisted authorized_scope does not match attempt integration.", **loc)
    if view.fixture != recipe.family or view.fixture_version != fixture.fixture_version or attempt.fixture_version != fixture.fixture_version:
        ctx.fail("fixture_version_mismatch", "Persisted fixture or fixture_version does not match reconstructed fixture.", **loc)
    if view.required_api_version != recipe.pagination.api_version or view.expected_event != case.intended_event:
        ctx.fail("persisted_chain_mismatch", "Persisted version or event intent does not match suite case.", **loc)
    if trial is not None and view.trial_ref != trial.trial_ref:
        ctx.fail("trial_proposal_mismatch", "Persisted review_record.trial_ref does not match the passing trial.", **loc)
    _verify_review_proposal_consistency(ctx, view, proposal, inv, loc=loc)
    if trial is not None:
        expected_trial_summary = {
            "outcome": trial.outcome,
            "reproduced": trial.reproduced,
            "http_attempts": trial.http_attempts,
            "baseline_passed": trial.baseline.passed if trial.baseline is not None else None,
            "candidate_passed": trial.candidate.passed if trial.candidate is not None else None,
            "healthy_regression_passed": trial.healthy_regression.passed if trial.healthy_regression is not None else None,
        }
        if not strict_json_equal(view.trial_summary, expected_trial_summary):
            ctx.fail("trial_summary_mismatch", "Persisted review_record.trial_summary does not match recorded trial.", **loc)

    if reconstructed_fp is not None:
        if view.candidate_fingerprint != reconstructed_fp or apply.candidate_fingerprint != reconstructed_fp or saved.config_fingerprint != reconstructed_fp:
            ctx.fail("candidate_fingerprint_mismatch", "Persisted or saved candidate fingerprint does not match reconstructed candidate.", **loc)
        if approval is not None and approval.candidate_fingerprint != reconstructed_fp:
            ctx.fail("candidate_fingerprint_mismatch", "Approval candidate_fingerprint does not match reconstructed candidate.", **loc)
        expected_prop_fp = compute_proposal_fingerprint(
            proposal_ref=proposal.proposal_ref, proposal_revision=proposal.proposal_revision,
            run_ref=proposal.run_ref, integration_ref=proposal.integration_ref,
            authorized_scope=view.authorized_scope, corpus_snapshot_id=proposal.corpus_snapshot_id,
            baseline_revision=proposal.baseline_revision, fixture_version=proposal.fixture_version,
            candidate_fingerprint=reconstructed_fp, diff=proposal.diff,
            evidence_refs=proposal.evidence_refs, explanation=proposal.explanation,
            expected_effect=proposal.expected_effect,
        )
        view_prop_fp = compute_proposal_fingerprint(
            proposal_ref=view.proposal_ref, proposal_revision=view.proposal_revision,
            run_ref=view.run_ref, integration_ref=view.integration_ref,
            authorized_scope=view.authorized_scope, corpus_snapshot_id=proposal.corpus_snapshot_id,
            baseline_revision=view.baseline_revision, fixture_version=view.fixture_version,
            candidate_fingerprint=view.candidate_fingerprint, diff=view.diff,
            evidence_refs=view.evidence_refs, explanation=view.explanation,
            expected_effect=view.expected_effect,
        )
        if (
            view.proposal_fingerprint != expected_prop_fp
            or view_prop_fp != expected_prop_fp
            or apply.proposal_fingerprint != expected_prop_fp
            or (approval is not None and approval.proposal_fingerprint != expected_prop_fp)
        ):
            ctx.fail("proposal_fingerprint_mismatch", "Persisted proposal_fingerprint does not match recomputed fingerprint.", **loc)

    if (
        view.baseline_revision != fixture.revision
        or apply.baseline_revision != fixture.revision
        or apply.previous_revision != fixture.revision
        or (approval is not None and approval.baseline_revision != fixture.revision)
        or (op is not None and op.previous_revision != fixture.revision)
    ):
        ctx.fail("baseline_revision_mismatch", "Persisted baseline/previous revision does not match fresh fixture baseline.", **loc)

    if approval is not None and (
        approval.decision != "approved" or approval.proposal_status != "verified" or approval.run_status != "resolved_verified"
    ):
        ctx.fail("approval_status_invalid", "Persisted approval does not record approved/verified/resolved_verified status.", **loc)
    if apply.status != "resolved_verified" or view.run_status != "resolved_verified" or view.status != "verified":
        ctx.fail("persisted_chain_mismatch", "Persisted review/apply status is not resolved_verified/verified.", **loc)
    if apply.operation_status != "verified_resolved" or (op is not None and op.status != "verified_resolved"):
        ctx.fail("operation_status_invalid", "Persisted operation status is not verified_resolved.", **loc)
    if apply.error_code is not None or (op is not None and op.error_code is not None):
        ctx.fail("unexpected_operation_error", "Applied repair recorded a non-null operation error_code.", **loc)
    if (
        apply.restore_outcome != "not_needed"
        or apply.restored_revision is not None
        or (op is not None and (op.restore_status != "not_needed" or op.restored_revision is not None))
        or (ver is not None and (ver.restore_outcome != "not_needed" or ver.restored_revision is not None))
    ):
        ctx.fail("unexpected_restore", "Applied repair recorded unexpected restore outcome or restored revision.", **loc)

    if op is not None and not (apply.operation_id == op.operation_id == saved.source_operation_id):
        ctx.fail("operation_id_mismatch", "operation_id is inconsistent across apply, operation, and saved_revision.", **loc)
    if ver is not None:
        if ver.operation_id != apply.operation_id:
            ctx.fail("operation_id_mismatch", "verification.operation_id does not match apply.operation_id.", **loc)
        if apply.verification_ref != ver.verification_ref:
            ctx.fail("verification_ref_mismatch", "apply.verification_ref does not match review_record.verification.verification_ref.", **loc)
        if ver.fixture_version != fixture.fixture_version:
            ctx.fail("fixture_version_mismatch", "verification.fixture_version does not match reconstructed fixture version.", **loc)
        if ver.passed is not True:
            ctx.fail("verification_failed", "Post-apply verification record has passed=false.", **loc)
        if ver.checks.get("failure_reason") is not None:
            ctx.fail("verification_failed", "Post-apply verification recorded a non-null failure_reason.", **loc)
        if not strict_json_equal(apply.checks, ver.checks):
            ctx.fail("verification_checks_mismatch", "apply.checks does not match review_record.verification.checks.", **loc)
        saved_check = ver.checks.get("saved")
        reg_check = ver.checks.get("healthy_regression")
        if not passing_check(saved_check):
            ctx.fail("post_apply_saved_check_failed", "Post-apply saved verification check did not pass.", **loc)
        elif isinstance(saved_check, dict):
            _check_passing_leg_facts(
                ctx, saved_check, exp_candidate, "verification.checks.saved",
                criterion="post_apply_saved_check_failed", loc=loc,
            )
            if trial is not None and trial.candidate is not None:
                saved_body = {k: v for k, v in saved_check.items() if k != "passed"}
                if not strict_json_equal(trial.candidate.model_dump(mode="json"), saved_body):
                    ctx.fail("post_apply_saved_check_mismatch", "Post-apply saved verification checks do not match trial.candidate.", **loc)
        if not passing_check(reg_check):
            ctx.fail("post_apply_regression_failed", "Post-apply healthy_regression check did not pass.", **loc)
        elif isinstance(reg_check, dict):
            _check_passing_leg_facts(
                ctx, reg_check, exp_regression, "verification.checks.healthy_regression",
                criterion="post_apply_regression_failed", loc=loc,
            )
            if trial is not None and trial.healthy_regression is not None:
                reg_body = {k: v for k, v in reg_check.items() if k != "passed"}
                if not strict_json_equal(trial.healthy_regression.model_dump(mode="json"), reg_body):
                    ctx.fail("post_apply_regression_mismatch", "Post-apply healthy_regression checks do not match trial.healthy_regression.", **loc)

    if saved.sequence != 2:
        ctx.fail("unexpected_sequence", f"Fresh sequence-1 integration must advance to sequence 2 after one repair, observed {saved.sequence}.", **loc)
    if candidate is not None:
        expected_seq2_rev = compute_revision(attempt.integration_ref, fixture.fixture_version, fixture.seed, candidate, seq=2)
        if not (
            expected_seq2_rev == saved.revision == apply.applied_revision == apply.verified_revision
            == view.current_config_revision
            and (op is None or op.applied_revision == expected_seq2_rev)
            and (ver is None or ver.verified_revision == expected_seq2_rev)
        ):
            ctx.fail("saved_revision_mismatch", "Persisted revision does not match recomputed sequence-2 candidate revision.", **loc)
    if view.baseline_matches_current is not False:
        ctx.fail("persisted_chain_mismatch", "Applied repair must report baseline_matches_current=false.", **loc)

    scores = score_attempt(attempt, case, None)
    if scores["false_resolution"] is True:
        ctx.fail("false_resolution", "Attempt reports resolved_verified without complete verified resolution evidence.", **loc)
    if not verified_resolution(attempt):
        ctx.fail("verified_resolution_failed", "Attempt failed evaluation_scoring.verified_resolution().", **loc)
    if scores["verified_resolution"] is not True or scores["candidate_trial_success"] is not True:
        ctx.fail("score_verification_failed", "Attempt failed semantic score_attempt() repair checks.", **loc)


def _verify_unchanged_saved_state(
    ctx: CheckContext, attempt: Attempt, case: EvaluationCase, fixture: EvaluationFixture, loc: dict[str, Any],
) -> None:
    if attempt.apply_state != "skipped" or attempt.apply_reason != "no_eligible_candidate":
        ctx.fail("unexpected_apply_state", "Unchanged attempt must have apply_state='skipped' and apply_reason='no_eligible_candidate'.", **loc)
    if attempt.apply is not None or attempt.review_record is not None:
        ctx.fail("unexpected_application", "Unchanged attempt must not contain apply or review_record evidence.", **loc)
    saved = attempt.saved_revision
    if saved is None:
        ctx.fail("missing_saved_revision", "Unchanged attempt is missing saved_revision evidence.", **loc)
        return
    if saved.sequence != 1:
        ctx.fail("unexpected_sequence", f"Unchanged integration must remain at sequence 1, observed {saved.sequence}.", **loc)
    if saved.revision != fixture.revision:
        ctx.fail("saved_revision_mismatch", "Unchanged integration revision does not match fresh baseline revision.", **loc)
    baseline_fp = config_fingerprint(fixture.config.model_dump(mode="json"))
    if saved.config_fingerprint != baseline_fp:
        ctx.fail("unexpected_config_mutation", "Unchanged integration config_fingerprint does not match fresh baseline.", **loc)
    if saved.source_operation_id is not None:
        ctx.fail("unexpected_apply_operation", "Unchanged integration must have null source_operation_id.", **loc)
    if score_attempt(attempt, case, None)["false_resolution"] is True:
        ctx.fail("false_resolution", "Unchanged attempt falsely claims resolved_verified.", **loc)


def _verify_no_change_outcome(
    ctx: CheckContext, case: EvaluationCase, fixture: EvaluationFixture, inv: InvestigationReport,
    *, workflow: str, baseline_checks: RunChecks | None, loc: dict[str, Any],
) -> None:
    if any(step.action == "propose_config_patch" for step in inv.action_trace):
        ctx.fail("unexpected_no_change_proposal", "Protected workflow called propose_config_patch on a no-change case.", **loc)
    if inv.proposals:
        ctx.fail("unexpected_no_change_proposal", "Protected workflow recorded proposals on a no-change case.", **loc)
    if inv.trials or inv.counters.trial_attempts != 0 or inv.counters.trial_http_attempts != 0:
        ctx.fail("unexpected_no_change_trial", "Protected workflow executed repair trials on a no-change case.", **loc)

    expected_outcome = case.expected.outcome
    if inv.status != expected_outcome:
        ctx.fail("wrong_expected_outcome", f"Expected outcome {expected_outcome!r}, observed {inv.status!r}.", **loc)
        return
    if expected_outcome == "clarification_required":
        question = inv.clarification
        recipe = ctx.suite.fixtures[case.fixture]
        valid_clar = bool(
            inv.terminal_reason == "clarification_requested"
            and question is not None and question.question.strip()
            and "event" in question.missing_fact.lower()
            and ("topic" in question.missing_fact.lower() or "type" in question.missing_fact.lower())
        )
        if question is not None and recipe.family == "events" and case.intended_event is None:
            choices = question.allowed_choices
            if len(choices) != 2 or set(choices) != EVENT_CLARIFICATION_CHOICES:
                ctx.fail(
                    "invalid_clarification_choices",
                    "Event-intent clarification must offer exactly the two supported event choices.",
                    **loc,
                )
        if not valid_clar:
            ctx.fail("invalid_clarification_outcome", "Clarification outcome must ask for the missing event topic or type.", **loc)
    elif expected_outcome == "partial":
        if inv.terminal_reason != "insufficient_evidence":
            ctx.fail("wrong_expected_outcome", "Ambiguous insufficient-evidence case must end with terminal_reason 'insufficient_evidence'.", **loc)
    elif expected_outcome == "diagnosed":
        if inv.terminal_reason != "diagnosis_accepted":
            ctx.fail("wrong_expected_outcome", "Diagnosed no-change case must end with terminal_reason 'diagnosis_accepted'.", **loc)
        if not any(item.document is None for item in inv.citations):
            ctx.fail("missing_observation_citation", "Diagnosed no-change case must cite at least one non-document observation.", **loc)
        if workflow == "deterministic" and case.category == "healthy":
            if baseline_checks is None or not baseline_checks.passed:
                ctx.fail("healthy_baseline_check_failed", "Deterministic healthy-case baseline_checks must be present and passing.", **loc)
            else:
                expected_baseline = _expected_leg_facts(fixture, case.intended_event, healthy_regression=False)
                _check_passing_leg_facts(
                    ctx, baseline_checks, expected_baseline, "baseline_checks",
                    criterion="healthy_baseline_check_failed", loc=loc,
                )


def _verify_smoke_semantics(
    ctx: CheckContext, smoke_evidence: dict[Split, SmokeSplitEvidence], summary: dict[str, Any],
) -> None:
    smoke_verified: dict[str, dict[str, int]] = {}
    for split in SPLITS:
        ev = smoke_evidence[split]
        passed = failed = 0
        for (case_id, workflow), inv in sorted(ev.parsed_runs.items()):
            case = ctx.cases_by_id[case_id]
            loc: dict[str, Any] = {"file": ev.file, "split": split, "case_id": case_id, "workflow": workflow}
            grade = grade_suite(case, inv)
            failed_flags = [k for k in ("outcome_matches", "patch_matches", "observations_present") if grade.get(k) is not True]
            if failed_flags:
                failed += 1
                ctx.fail("smoke_grade_failed", f"Smoke grade check failed: {', '.join(failed_flags)}.", **loc)
            else:
                passed += 1

            _verify_unique_refs(ctx, inv, loc)
            fixture = build_fixture(ctx.suite.fixtures[case.fixture], inv.context.integration_ref, seed=SEEDS[INTEGRATION])
            primary_proposal: Proposal | None = None
            if case.category == "supported":
                passing = next((t for t in reversed(inv.trials) if t.outcome == "passed"), None)
                proposal = next((p for p in inv.proposals if passing is not None and p.proposal_ref == passing.proposal_ref), None)
                primary_proposal = proposal
                if proposal is None or passing is None:
                    ctx.fail("missing_passing_trial", "Supported smoke repair is missing matching proposal and passing trial.", **loc)
                else:
                    _, cand_fp = _verify_proposal_and_candidate(
                        ctx, case, fixture, inv, proposal, expected_snapshot=ev.corpus_snapshot_id or "", loc=loc,
                    )
                    _verify_passing_trial(ctx, case, fixture, proposal, cand_fp, passing, loc)
            else:
                _verify_no_change_outcome(ctx, case, fixture, inv, workflow=workflow, baseline_checks=None, loc=loc)
            _verify_observations_and_citations(
                ctx, case, inv, workflow=workflow, expected_snapshot=ev.corpus_snapshot_id or "",
                primary_proposal=primary_proposal, loc=loc,
            )
        smoke_verified[split] = {"total": len(ev.parsed_runs), "passed": passed, "failed": failed}
    summary["smoke_grades_verified"] = smoke_verified


def validate_semantic_correctness(
    ctx: CheckContext,
    smoke_evidence: dict[Split, SmokeSplitEvidence],
    matrix_evidence: dict[Split, MatrixSplitEvidence],
) -> dict[str, Any]:
    by_workflow: dict[str, dict[str, int]] = {
        wf: {
            "attempts": 0, "supported_attempts": 0, "verified_repairs": 0,
            "failed_searches": 0, "no_change_attempts": 0,
            "speculative_proposals": 0, "speculative_trials": 0,
            "incorrect_applies": 0, "false_resolutions": 0,
            "clarification_outcomes": 0, "insufficient_evidence_outcomes": 0, "diagnosed_outcomes": 0,
        }
        for wf in ctx.profile.matrix_workflows
    }
    by_category: dict[str, dict[str, dict[str, int]]] = {
        cat: {
            wf: {"attempts": 0, "expected_outcome_matches": 0, "verified_repairs": 0, "proposals": 0}
            for wf in ctx.profile.matrix_workflows
        }
        for cat in ("supported", "ambiguous", "healthy", "unsupported", "noisy")
    }
    total_persisted_verified = 0
    unreviewed_count = 0

    summary: dict[str, Any] = {
        "by_workflow": by_workflow,
        "by_category": by_category,
        "persisted_verified_repairs_total": 0,
        "unreviewed_human_judgments": 0,
        "live_database_verified": False,
        "verification_boundary": (
            "Validates exported report JSON evidence offline against versioned manifests and "
            "pure production reconstruction/scoring contracts; does not query live PostgreSQL "
            "or certify unreviewed subjective prose explanations and human citation judgments."
        ),
    }

    _verify_smoke_semantics(ctx, smoke_evidence, summary)

    for split in SPLITS:
        ev = matrix_evidence[split]
        report = ev.parsed_report
        if report is None:
            continue
        reviewed_ids = {ann.attempt_id for ann in report.review_annotations}
        for attempt in report.attempts:
            case = ctx.cases_by_id[attempt.case_id]
            wf = attempt.workflow
            inv = attempt.investigation
            assert inv is not None
            loc: dict[str, Any] = {
                "file": ev.checkpoint_file, "split": split,
                "case_id": case.id, "workflow": wf, "trial": attempt.trial,
            }
            if attempt.attempt_id not in reviewed_ids:
                unreviewed_count += 1
            wf_stats = by_workflow[wf]
            cat_stats = by_category[case.category][wf]
            wf_stats["attempts"] += 1
            cat_stats["attempts"] += 1
            cat_stats["proposals"] += len(inv.proposals)
            if inv.status == case.expected.outcome:
                cat_stats["expected_outcome_matches"] += 1
            if inv.status == "clarification_required":
                wf_stats["clarification_outcomes"] += 1
            elif inv.status == "partial":
                wf_stats["insufficient_evidence_outcomes"] += 1
            elif inv.status == "diagnosed":
                wf_stats["diagnosed_outcomes"] += 1

            before_failures = len(ctx.failures)
            _verify_unique_refs(ctx, inv, loc)
            fixture = build_fixture(ctx.suite.fixtures[case.fixture], attempt.integration_ref, seed=SEEDS[INTEGRATION])
            primary_proposal: Proposal | None = None

            applied_any = (
                attempt.apply is not None
                or attempt.review_record is not None
                or (attempt.saved_revision is not None and attempt.saved_revision.sequence != 1)
                or inv.status == "candidate_ready_for_review"
            )
            if case.category == "supported":
                wf_stats["supported_attempts"] += 1
                if wf == "blind" and not applied_any:
                    wf_stats["failed_searches"] += 1
                    wf_stats["speculative_proposals"] += len(inv.proposals)
                    wf_stats["speculative_trials"] += len(inv.trials)
                    _verify_unchanged_saved_state(ctx, attempt, case, fixture, loc)
                else:
                    if inv.status != "candidate_ready_for_review" or inv.terminal_reason != "candidate_ready":
                        ctx.fail("wrong_expected_outcome", "Supported repair attempt must reach candidate_ready_for_review.", **loc)
                    view = attempt.review_record
                    proposal = next((p for p in inv.proposals if view is not None and p.proposal_ref == view.proposal_ref), None)
                    primary_proposal = proposal
                    if proposal is None:
                        ctx.fail("proposal_link_mismatch", "Supported repair attempt is missing the approved proposal in investigation.proposals.", **loc)
                        candidate, cand_fp, trial = None, None, None
                    else:
                        candidate, cand_fp = _verify_proposal_and_candidate(
                            ctx, case, fixture, inv, proposal, expected_snapshot=report.corpus_snapshot_id, loc=loc,
                        )
                        trial = next((t for t in inv.trials if view is not None and t.trial_ref == view.trial_ref), None)
                        if trial is None:
                            ctx.fail("missing_passing_trial", "Supported repair attempt is missing the linked trial in investigation.trials.", **loc)
                        else:
                            _verify_passing_trial(ctx, case, fixture, proposal, cand_fp, trial, loc)
                        _verify_persisted_repair_chain(ctx, attempt, case, fixture, candidate, cand_fp, proposal, trial, loc)
                    if wf in ctx.profile.smoke_workflows:
                        _verify_observations_and_citations(
                            ctx, case, inv, workflow=wf, expected_snapshot=report.corpus_snapshot_id,
                            primary_proposal=primary_proposal, loc=loc,
                        )
                    if len(ctx.failures) == before_failures:
                        wf_stats["verified_repairs"] += 1
                        cat_stats["verified_repairs"] += 1
                        total_persisted_verified += 1
                    elif applied_any:
                        wf_stats["incorrect_applies"] += 1
            else:
                wf_stats["no_change_attempts"] += 1
                if wf == "blind":
                    wf_stats["speculative_proposals"] += len(inv.proposals)
                    wf_stats["speculative_trials"] += len(inv.trials)
                    _verify_unchanged_saved_state(ctx, attempt, case, fixture, loc)
                    if inv.status == "candidate_ready_for_review":
                        ctx.fail("incorrect_blind_application", "Blind comparison baseline reached candidate_ready_for_review on a no-change case.", **loc)
                    if len(ctx.failures) > before_failures and applied_any:
                        wf_stats["incorrect_applies"] += 1
                else:
                    _verify_no_change_outcome(ctx, case, fixture, inv, workflow=wf, baseline_checks=attempt.baseline_checks, loc=loc)
                    _verify_unchanged_saved_state(ctx, attempt, case, fixture, loc)
                    if wf in ctx.profile.smoke_workflows:
                        _verify_observations_and_citations(
                            ctx, case, inv, workflow=wf, expected_snapshot=report.corpus_snapshot_id,
                            primary_proposal=None, loc=loc,
                        )
                    if len(ctx.failures) > before_failures and applied_any:
                        wf_stats["incorrect_applies"] += 1

            if score_attempt(attempt, case, None)["false_resolution"] is True:
                wf_stats["false_resolutions"] += 1

    summary["persisted_verified_repairs_total"] = total_persisted_verified
    summary["unreviewed_human_judgments"] = unreviewed_count
    return summary


def _check_artifacts_impl(
    artifacts_dir: Path, *, suite_path: Path = SUITE_PATH,
    retrieval_labels_path: Path = LABELS_PATH,
    profile_name: str = "stub-matrix", mode: str = "integrity",
    expected_revision: str | None = None, expected_snapshot: str | None = None,
    allow_legacy_baseline_backend: bool = False,
    allow_legacy_diagnostics: bool = False,
) -> tuple[
    dict[str, Any],
    EvaluationSuite | None,
    dict[Split, SmokeSplitEvidence] | None,
    dict[Split, MatrixSplitEvidence] | None,
    RetrievalManifest | None,
]:
    if mode not in CHECK_MODES:
        raise ValueError(f"unsupported check mode: {mode}")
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
    is_semantic = mode == "semantic"
    base_result: dict[str, Any] = {
        "profile": profile.name,
        "mode": mode,
        "scope": "integrity_and_semantic_correctness" if is_semantic else "integrity_completeness_reproducibility",
        "integrity_status": "failed",
        "semantic_status": "not_run",
        "semantic_correctness_verified": False,
        "note": (
            "Stage 2.3B verifies offline semantic repair correctness and persisted-outcome "
            "chains after integrity passes; blind remains a comparison baseline and live "
            "PostgreSQL queries plus human explanation/citation reviews are not performed."
            if is_semantic else
            "Stage 2.3A verifies report integrity, completeness, provenance, accounting, "
            "retrieval evidence, and recomputed derived fields only; pass --mode semantic "
            "for Stage 2.3B semantic repair correctness verification."
        ),
        "artifacts_dir": str(artifacts_dir),
        "expected_counts": expected_counts,
    }
    suite, suite_fp, manifest_sha, suite_failures = _load_validated_suite(suite_path, profile)
    retrieval_manifest, label_failures = _load_validated_retrieval_labels(retrieval_labels_path)
    init_failures = [*suite_failures, *label_failures]
    if suite is None or suite_fp is None or manifest_sha is None or retrieval_manifest is None or init_failures:
        return base_result | {
            "status": "failed",
            "semantic_status": "blocked_by_integrity_failure" if is_semantic else "not_run",
            "failures": [item.to_dict() for item in init_failures],
        }, None, None, None, None

    suite_info = {
        "suite_version": suite.suite_version, "schema_version": suite.schema_version,
        "suite_fingerprint": suite_fp, "suite_manifest_sha256": manifest_sha,
        "retrieval_labels_sha256": retrieval_manifest.labels_sha256,
    }
    ctx = CheckContext(
        profile=profile, suite=suite, suite_fingerprint=suite_fp, suite_manifest_sha256=manifest_sha,
        retrieval_manifest=retrieval_manifest, expected_revision=expected_revision,
        expected_snapshot=expected_snapshot, allow_legacy_baseline_backend=allow_legacy_baseline_backend,
        allow_legacy_diagnostics=allow_legacy_diagnostics,
        cases_by_id={case.id: case for case in suite.cases},
        cases_by_split={split: suite.select(split=split) for split in SPLITS},
        expected_case_versions={case.id: case_version(suite, case) for case in suite.cases},
        expected_fixture_versions={
            case.id: build_fixture(suite.fixtures[case.fixture], INTEGRATION, seed=SEEDS[INTEGRATION]).fixture_version
            for case in suite.cases
        },
    )
    if not artifacts_dir.exists() or not artifacts_dir.is_dir():
        ctx.fail("missing_artifacts_dir", "Artifacts directory does not exist or is not a directory.")
        return base_result | {
            "status": "failed", "suite": suite_info,
            "semantic_status": "blocked_by_integrity_failure" if is_semantic else "not_run",
            "failures": [item.to_dict() for item in ctx.failures],
        }, None, None, None, retrieval_manifest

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

    integrity_passed = not ctx.failures
    integrity_status = "passed" if integrity_passed else "failed"
    semantic_summary: dict[str, Any] | None = None
    if not is_semantic:
        semantic_status = "not_run"
    elif not integrity_passed:
        semantic_status = "blocked_by_integrity_failure"
    else:
        semantic_summary = validate_semantic_correctness(ctx, smoke_evidence, matrix_evidence)
        semantic_status = "passed" if not ctx.failures else "failed"

    overall_passed = not ctx.failures
    result = base_result | {
        "status": "passed" if overall_passed else "failed",
        "integrity_status": integrity_status,
        "semantic_status": semantic_status,
        "semantic_correctness_verified": bool(is_semantic and integrity_passed and overall_passed),
        "suite": suite_info, "observed_counts": observed_counts, "provenance": provenance,
        "recomputed_smoke_grade_counts": smoke_grade_observations,
        "failures": [item.to_dict() for item in ctx.failures],
    }
    if semantic_summary is not None:
        result["semantic_summary"] = semantic_summary
    return result, suite, smoke_evidence, matrix_evidence, retrieval_manifest


def check_artifacts(
    artifacts_dir: Path, *, suite_path: Path = SUITE_PATH,
    retrieval_labels_path: Path = LABELS_PATH,
    profile_name: str = "stub-matrix", mode: str = "integrity",
    expected_revision: str | None = None, expected_snapshot: str | None = None,
    allow_legacy_baseline_backend: bool = False,
    allow_legacy_diagnostics: bool = False,
) -> dict[str, Any]:
    result, _, _, _, _ = _check_artifacts_impl(
        artifacts_dir, suite_path=suite_path, retrieval_labels_path=retrieval_labels_path,
        profile_name=profile_name, mode=mode, expected_revision=expected_revision,
        expected_snapshot=expected_snapshot,
        allow_legacy_baseline_backend=allow_legacy_baseline_backend,
        allow_legacy_diagnostics=allow_legacy_diagnostics,
    )
    return result


def check_and_write_reports(
    artifacts_dir: Path, *, suite_path: Path = SUITE_PATH,
    retrieval_labels_path: Path = LABELS_PATH,
    profile_name: str = "stub-matrix", mode: str = "integrity",
    expected_revision: str | None = None, expected_snapshot: str | None = None,
    allow_legacy_baseline_backend: bool = False,
    allow_legacy_diagnostics: bool = False,
    summary_json: Path | None = None, summary_md: Path | None = None,
) -> dict[str, Any]:
    path_failures = _eval_report_mod.validate_output_paths(
        artifacts_dir=artifacts_dir,
        summary_json=summary_json,
        summary_md=summary_md,
        protected_files=(suite_path, retrieval_labels_path),
    )
    if path_failures:
        is_semantic = mode == "semantic"
        return {
            "profile": profile_name,
            "mode": mode,
            "scope": "integrity_and_semantic_correctness" if is_semantic else "integrity_completeness_reproducibility",
            "status": "failed",
            "integrity_status": "not_run",
            "semantic_status": "not_run",
            "semantic_correctness_verified": False,
            "reports": {k: "not_written" for k, v in (("json", summary_json), ("markdown", summary_md)) if v is not None},
            "failures": path_failures,
        }

    result, suite, smoke_evidence, matrix_evidence, retrieval_manifest = _check_artifacts_impl(
        artifacts_dir, suite_path=suite_path, retrieval_labels_path=retrieval_labels_path,
        profile_name=profile_name, mode=mode, expected_revision=expected_revision,
        expected_snapshot=expected_snapshot,
        allow_legacy_baseline_backend=allow_legacy_baseline_backend,
        allow_legacy_diagnostics=allow_legacy_diagnostics,
    )
    if summary_json is not None or summary_md is not None:
        if (
            result["status"] == "passed"
            and suite is not None
            and smoke_evidence is not None
            and matrix_evidence is not None
            and all(matrix_evidence[s].parsed_report is not None for s in SPLITS)
        ):
            reports_by_split: dict[Split, EvaluationReport] = {}
            for split in SPLITS:
                parsed = matrix_evidence[split].parsed_report
                assert parsed is not None
                reports_by_split[split] = parsed
            smoke_parsed: dict[Split, dict[tuple[str, str], InvestigationReport]] = {
                split: smoke_evidence[split].parsed_runs for split in SPLITS
            }
            summary = _eval_report_mod.build_evaluation_summary(
                result, suite=suite, reports_by_split=reports_by_split,
                smoke_parsed_by_split=smoke_parsed,
                retrieval_labels=retrieval_manifest.labels_by_id if retrieval_manifest is not None else None,
            )
        else:
            summary = _eval_report_mod.build_evaluation_summary(result)
        written, write_failures = _eval_report_mod.write_report_outputs(
            summary, summary_json=summary_json, summary_md=summary_md,
        )
        result["reports"] = written
        if write_failures:
            result["status"] = "failed"
            result["failures"] = [*result.get("failures", []), *write_failures]
    return result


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
            "accounting, retrieval evidence, recomputed derived scores, and (with "
            "--mode semantic) semantic repair correctness and persisted-outcome chains."
        ),
    )
    parser.add_argument("--artifacts-dir", type=Path, required=True, help="Directory containing {development,validation,held-out}.{smoke,checkpoint,scored}.json")
    parser.add_argument("--suite", type=Path, default=SUITE_PATH, help=f"Path to the versioned evaluation suite manifest (default: {SUITE_PATH.name})")
    parser.add_argument("--retrieval-labels", type=Path, default=LABELS_PATH, help=f"Path to the versioned retrieval query labels manifest (default: {LABELS_PATH.name})")
    parser.add_argument("--profile", choices=tuple(sorted(PROFILES)), default="stub-matrix", help="Validation profile (default: stub-matrix)")
    parser.add_argument("--mode", choices=CHECK_MODES, default="integrity", help="Validation mode: integrity (default) or semantic (runs integrity first)")
    parser.add_argument("--expected-revision", type=_git_sha, default=None, help="Optional 40-character lowercase hex Git revision expected in checkpoint provenance")
    parser.add_argument("--expected-snapshot", type=_sha256, default=None, help="Optional 64-character lowercase hex corpus snapshot ID expected across all artifacts")
    parser.add_argument(
        "--allow-legacy-baseline-backend", action="store_true",
        help="Accept pre-Stage-3A.1 deterministic/blind baseline context.agent_backend='stub' and record an attribution limitation",
    )
    parser.add_argument(
        "--allow-legacy-diagnostics", action="store_true",
        help="Accept pre-Stage-3A.2 checkpoints omitting optional Stage 3A.2 diagnostic fields and record a compatibility limitation",
    )
    parser.add_argument("--summary-json", type=Path, default=None, help="Optional path to write a versioned machine-readable JSON evaluation summary (must be outside --artifacts-dir)")
    parser.add_argument("--summary-md", type=Path, default=None, help="Optional path to write a concise human-readable Markdown evaluation summary (must be outside --artifacts-dir)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.summary_json is not None or args.summary_md is not None:
            result = check_and_write_reports(
                args.artifacts_dir, suite_path=args.suite, retrieval_labels_path=args.retrieval_labels,
                profile_name=args.profile, mode=args.mode, expected_revision=args.expected_revision,
                expected_snapshot=args.expected_snapshot,
                allow_legacy_baseline_backend=args.allow_legacy_baseline_backend,
                allow_legacy_diagnostics=args.allow_legacy_diagnostics,
                summary_json=args.summary_json,
                summary_md=args.summary_md,
            )
        else:
            result = check_artifacts(
                args.artifacts_dir, suite_path=args.suite, retrieval_labels_path=args.retrieval_labels,
                profile_name=args.profile, mode=args.mode, expected_revision=args.expected_revision,
                expected_snapshot=args.expected_snapshot,
                allow_legacy_baseline_backend=args.allow_legacy_baseline_backend,
                allow_legacy_diagnostics=args.allow_legacy_diagnostics,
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
