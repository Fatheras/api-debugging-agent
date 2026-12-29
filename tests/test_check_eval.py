"""Offline regression tests for scripts/check_eval.py.

Uses synthetic fixtures built in memory against the real Pydantic evaluation models,
retrieval query manifest, and scoring helpers. Does not depend on ignored Stage 2.2
artifacts, PostgreSQL, Docker, network access, cloud credentials, or paid inference.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Literal

from pydantic import TypeAdapter
import pytest

from api_debugger.corpus_retrieval import RESULT_LIMIT
from api_debugger.durable_execution import (
    ApplyOutcome, ApprovalRecord, OperationSummary, ReviewProposalView, VerificationRecord,
)
from api_debugger.evaluation_journal import BenchmarkProgress, Cell
from api_debugger.evaluation_run import EvaluationReport, new_report, score_report
from api_debugger.evaluation_scoring import WORKFLOWS, Attempt, SavedRevision, Workflow, case_version
from api_debugger.evaluation_suite import (
    SUITE_PATH, EvaluationCase, EvaluationSuite, Split, build_fixture, load_suite,
)
from api_debugger.investigation import (
    AskUser, Counters, DocumentCitation, Evidence, EvidenceReceipt, InvestigationReport,
    RunContext, TraceEntry,
)
from api_debugger.investigation_trial import AppliedChange, Proposal, RunChecks, TrialResult
from api_debugger.lab.cases import SEEDS, compute_revision, config_fingerprint
from api_debugger.lab.customer_client import EventSyncConfig
from api_debugger.phase4_smoke import INTEGRATION, WORKFLOWS as SMOKE_WORKFLOWS, grade_suite, smoke_settings
from api_debugger.retrieval_evaluation import LABELS_PATH, RECALL_TARGET, SCOPE, QueryLabel

pytestmark = pytest.mark.offline

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts" / "check_eval.py"
_SPEC = importlib.util.spec_from_file_location("check_eval", SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
checker = importlib.util.module_from_spec(_SPEC)
sys.modules["check_eval"] = checker
_SPEC.loader.exec_module(checker)

SYNTH_REVISION = "1" * 40
SYNTH_SNAPSHOT = "2" * 64
SYNTH_PYTHON_SHA = "3" * 64
SYNTH_PROMPT_SHA = "4" * 64
SYNTH_DB_SHA = "6" * 64
SYNTH_TIME = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
SPLITS: tuple[Split, ...] = ("development", "validation", "held-out")


def _passing_checks(*, is_event: bool, count: int = 5, http_responses: int = 3) -> RunChecks:
    return RunChecks(
        completed=True, response_shape=True, request_sequence=True, complete=True,
        unique=True, record_values=True,
        event_delivered=True if is_event else None, event_consumed=True if is_event else None,
        customer_count=count, expected_customers=count, http_responses=http_responses,
        received_topics=("customer.updated",) if is_event else (),
    )


def _failing_checks(*, is_event: bool, http_responses: int = 1) -> RunChecks:
    return RunChecks(
        completed=True, response_shape=True, request_sequence=True, complete=False,
        unique=True, record_values=False,
        event_delivered=False if is_event else None, event_consumed=False if is_event else None,
        customer_count=1, expected_customers=5, http_responses=http_responses,
        received_topics=("customer.created",) if is_event else (),
    )


def _build_retrieval_method(labels: list[QueryLabel], *, miss_id: str | None = None) -> dict[str, Any]:
    queries: list[dict[str, Any]] = []
    unanswerable_cases: list[dict[str, Any]] = []
    recall_misses: list[dict[str, Any]] = []
    top1_misses: list[str] = []
    recall = Fraction(0)
    ev_found = ev_total = answerable = 0

    for label in labels:
        returned_ids = [
            sha256(f"{label.id}-chunk-{idx}".encode()).hexdigest()
            for idx in range(RESULT_LIMIT)
        ]
        if not label.expected:
            queries.append({
                "id": label.id, "category": label.category, "api_version": label.api_version,
                "query": label.query, "returned_chunk_ids": returned_ids,
                "evidence_hits": 0, "evidence_total": 0,
            })
            unanswerable_cases.append({
                "id": label.id, "returned": len(returned_ids),
                "first_result": {
                    "source_path": "corpus/customers-v1.md",
                    "section_anchor": "#list-customers",
                    "api_version": "v1",
                },
            })
            continue

        answerable += 1
        total = len(label.expected)
        ev_total += total
        hits = total - 1 if label.id == miss_id else total
        ev_found += hits
        recall += Fraction(hits, total)
        if hits < total:
            missed_item = label.expected[-1].model_dump(mode="json")
            recall_misses.append({"id": label.id, "missing": [missed_item]})
        if hits == 0 or label.id == miss_id:
            top1_misses.append(label.id)
        queries.append({
            "id": label.id, "category": label.category, "api_version": label.api_version,
            "query": label.query, "returned_chunk_ids": returned_ids,
            "evidence_hits": hits, "evidence_total": total,
        })

    score = float(recall / answerable)
    hit1_count = answerable - len(top1_misses)
    return {
        "queries": queries,
        "answerable": answerable,
        "recall_at_5": score,
        "meets_recall_target": score >= RECALL_TARGET,
        "answerable_with_full_recall": answerable - len(recall_misses),
        "expected_evidence_found": ev_found,
        "expected_evidence_total": ev_total,
        "hit_at_1": hit1_count / answerable,
        "hit_at_1_count": hit1_count,
        "recall_misses": recall_misses,
        "top1_misses": top1_misses,
        "unanswerable": {
            "count": len(unanswerable_cases),
            "with_results": sum(c["returned"] > 0 for c in unanswerable_cases),
            "cases": unanswerable_cases,
        },
    }


def _build_synthetic_retrieval() -> tuple[dict[str, Any], str]:
    raw = LABELS_PATH.read_bytes()
    labels = TypeAdapter(list[QueryLabel]).validate_json(raw)
    labels_sha = sha256(raw).hexdigest()
    return {
        "snapshot_id": SYNTH_SNAPSHOT,
        "scopes": list(SCOPE),
        "limit": RESULT_LIMIT,
        "labels_sha256": labels_sha,
        "recall_target": RECALL_TARGET,
        "hybrid": _build_retrieval_method(labels),
        "keyword_only": _build_retrieval_method(labels, miss_id="pa-05"),
    }, labels_sha


def _build_investigation_and_apply(
    suite: EvaluationSuite, case: EvaluationCase, workflow: Workflow, *,
    attempt_id: str, integration_ref: str, snapshot_id: str, is_smoke: bool,
) -> tuple[
    InvestigationReport, Literal["skipped", "completed", "failed"], str | None,
    ApplyOutcome | None, ReviewProposalView | None, SavedRevision,
]:
    fixture = build_fixture(suite.fixtures[case.fixture], integration_ref, seed=SEEDS[INTEGRATION])
    recipe = suite.fixtures[case.fixture]
    is_event = recipe.family == "events"
    is_model = workflow in SMOKE_WORKFLOWS
    context = RunContext(
        integration_ref=integration_ref, corpus_snapshot_id=snapshot_id,
        model_id="scripted-gemini" if is_model else workflow, agent_backend="stub",
        run_ref=f"run-{attempt_id}", fixture=recipe.family, baseline_revision=fixture.revision,
        required_api_version=recipe.pagination.api_version, expected_event=case.intended_event,
    )

    doc_chunk_id = sha256(f"doc-{case.id}".encode()).hexdigest()
    evidence_items: list[Evidence] = []
    receipts: list[EvidenceReceipt] = []
    action_trace: list[TraceEntry] = []
    if is_smoke:
        for idx, obs in enumerate(case.expected.observed):
            if obs == "request":
                ref = f"{integration_ref}:request:0"
                evidence_items.append(Evidence(evidence_ref=ref, observed_via="get_request_details"))
                receipts.append(EvidenceReceipt(
                    tool="get_request_details", trace_index=idx,
                    observation={"status": "ok", "data": {}, "evidence_refs": [ref]}, first_model_attempt=1,
                ))
                action_trace.append(TraceEntry(action="get_request_details", outcome="passed", selected_by_model_attempt=1))
            elif obs == "delivery":
                ref = f"{integration_ref}:delivery:0"
                evidence_items.append(Evidence(evidence_ref=ref, observed_via="inspect_event_delivery"))
                receipts.append(EvidenceReceipt(
                    tool="inspect_event_delivery", trace_index=idx,
                    observation={"status": "ok", "data": {}, "evidence_refs": [ref]}, first_model_attempt=1,
                ))
                action_trace.append(TraceEntry(action="inspect_event_delivery", outcome="passed", selected_by_model_attempt=1))
            else:
                doc = DocumentCitation(
                    chunk_id=doc_chunk_id, snapshot_id=snapshot_id, api_version=recipe.pagination.api_version,
                    source_path=f"corpus/customers-{recipe.pagination.api_version}.md",
                    source_revision="doc-rev-1", section_anchor="#section",
                )
                evidence_items.append(Evidence(evidence_ref=doc_chunk_id, observed_via="search_docs", document=doc))
                receipts.append(EvidenceReceipt(
                    tool="search_docs", trace_index=idx,
                    observation={"status": "ok", "data": {"results": []}, "evidence_refs": [doc_chunk_id]},
                    first_model_attempt=1,
                ))
                action_trace.append(TraceEntry(action="search_docs", outcome="passed", selected_by_model_attempt=1))

    baseline_saved = SavedRevision(
        revision=fixture.revision, sequence=1, source_operation_id=None,
        config_fingerprint=config_fingerprint(fixture.config.model_dump(mode="json")),
    )
    def make_counters(
        *, lab_http: int = 0, trial_attempts: int = 0, trial_http: int = 0,
    ) -> Counters:
        if is_model:
            return Counters(
                logical_model_decisions=1, logical_tool_invocations=len(receipts),
                model_attempts=1, mcp_attempts=len(receipts),
                lab_http_attempts_reserved=lab_http, trial_attempts=trial_attempts,
                trial_http_attempts=trial_http, tokens_reserved=49024, tokens_charged=12000,
                estimated_cost_reserved_usd=Decimal("0.05312"),
                estimated_cost_charged_usd=Decimal("0.01500"),
            )
        return Counters(
            lab_http_attempts_reserved=lab_http, trial_attempts=trial_attempts,
            trial_http_attempts=trial_http,
        )

    if workflow == "blind" and case.category == "supported" and case.id.startswith("pg-"):
        report = InvestigationReport(
            status="partial", terminal_reason="insufficient_evidence", context=context,
            counters=Counters(lab_http_attempts_reserved=3, trial_attempts=0, trial_http_attempts=0),
            action_trace=action_trace, citations=evidence_items,
            summary="Synthetic blind baseline miss.", evidence_received=receipts if is_smoke else None,
        )
        return report, "skipped", "no_eligible_candidate", None, None, baseline_saved

    if case.expected.outcome == "candidate_ready_for_review":
        applied_changes = []
        updated_data = fixture.config.model_dump(mode="json")
        for change in case.expected.patch:
            if change.path == "/event_type":
                before, updated_data["event_type"] = updated_data["event_type"], change.value
            else:
                key = change.path.rsplit("/", 1)[-1]
                before, updated_data["pagination"][key] = updated_data["pagination"][key], change.value
            applied_changes.append(AppliedChange(path=change.path, before=before, after=change.value))
        candidate_fp = config_fingerprint(updated_data)
        applied_rev = compute_revision(
            integration_ref, fixture.fixture_version, fixture.seed,
            EventSyncConfig.model_validate(updated_data), seq=2,
        )
        proposal_ref = f"prop-{attempt_id}"
        proposal = Proposal(
            proposal_ref=proposal_ref, proposal_revision=1, run_ref=context.run_ref,
            integration_ref=integration_ref, corpus_snapshot_id=snapshot_id,
            baseline_revision=fixture.revision, fixture_version=fixture.fixture_version,
            candidate_fingerprint=candidate_fp, diff=tuple(applied_changes),
            evidence_refs=tuple(item.evidence_ref for item in evidence_items) or (f"{integration_ref}:request:0",),
            explanation="Synthetic valid candidate repair.", expected_effect="Restore expected synthetic behavior.",
        )
        fail_checks = _failing_checks(is_event=is_event, http_responses=1)
        pass_checks = _passing_checks(is_event=is_event, count=5, http_responses=3)
        reg_checks = _passing_checks(is_event=is_event, count=2, http_responses=3)
        trial = TrialResult(
            trial_ref=f"trial-{attempt_id}", proposal_ref=proposal_ref,
            candidate_fingerprint=candidate_fp, outcome="passed", http_attempts=8,
            baseline_reused=False, baseline=fail_checks, candidate=pass_checks,
            healthy_regression=reg_checks, repeat_baseline=fail_checks, reproduced=True,
        )
        action_trace.append(TraceEntry(action="propose_config_patch", outcome="accepted", selected_by_model_attempt=1))
        report = InvestigationReport(
            status="candidate_ready_for_review", terminal_reason="candidate_ready", context=context,
            counters=make_counters(lab_http=8, trial_attempts=1, trial_http=8),
            action_trace=action_trace, citations=evidence_items,
            summary="Synthetic candidate ready for review.", proposals=[proposal], trials=[trial],
            evidence_received=receipts if is_smoke else None,
        )
        if is_smoke:
            return report, "skipped", "no_eligible_candidate", None, None, baseline_saved

        proposal_fp = config_fingerprint({"proposal_ref": proposal_ref, "candidate": candidate_fp})
        op_id = f"op-{attempt_id}"
        ver_ref = f"verify-{attempt_id}"
        checks_map = {
            "saved": pass_checks.model_dump(mode="json") | {"passed": True},
            "healthy_regression": reg_checks.model_dump(mode="json") | {"passed": True},
        }
        approval = ApprovalRecord(
            approval_ref=f"appr-{attempt_id}", proposal_ref=proposal_ref, proposal_revision=1,
            proposal_fingerprint=proposal_fp, candidate_fingerprint=candidate_fp,
            baseline_revision=fixture.revision, integration_ref=integration_ref,
            authorized_scope=integration_ref, decision="approved", operator_id="evaluation-operator",
            decided_at=SYNTH_TIME, proposal_status="verified", run_status="resolved_verified",
        )
        operation = OperationSummary(
            operation_id=op_id, status="verified_resolved", previous_revision=fixture.revision,
            applied_revision=applied_rev, restore_status="not_needed",
            applied_at=SYNTH_TIME, completed_at=SYNTH_TIME,
        )
        verification = VerificationRecord(
            verification_ref=ver_ref, operation_id=op_id, verified_revision=applied_rev,
            fixture_version=fixture.fixture_version, passed=True, http_attempts=6,
            restore_outcome="not_needed", checks=checks_map, verified_at=SYNTH_TIME,
        )
        apply_outcome = ApplyOutcome(
            status="resolved_verified", operation_id=op_id, operation_status="verified_resolved",
            proposal_ref=proposal_ref, proposal_revision=1, proposal_fingerprint=proposal_fp,
            run_ref=context.run_ref, integration_ref=integration_ref, authorized_scope=integration_ref,
            baseline_revision=fixture.revision, candidate_fingerprint=candidate_fp,
            previous_revision=fixture.revision, applied_revision=applied_rev,
            verified_revision=applied_rev, restore_outcome="not_needed",
            verification_ref=ver_ref, http_attempts=6, checks=checks_map,
        )
        review_view = ReviewProposalView(
            proposal_ref=proposal_ref, proposal_revision=1, proposal_fingerprint=proposal_fp,
            run_ref=context.run_ref, integration_ref=integration_ref, authorized_scope=integration_ref,
            status="verified", run_status="resolved_verified", terminal_reason="candidate_ready",
            fixture=recipe.family, fixture_version=fixture.fixture_version,
            required_api_version=recipe.pagination.api_version, expected_event=case.intended_event,
            baseline_revision=fixture.revision, current_config_revision=applied_rev,
            baseline_matches_current=False, candidate_fingerprint=candidate_fp,
            diff=proposal.diff, explanation=proposal.explanation, expected_effect=proposal.expected_effect,
            evidence_refs=proposal.evidence_refs, citations=evidence_items,
            trial_ref=trial.trial_ref, trial_summary={"outcome": "passed"},
            approval=approval, latest_operation=operation, verification=verification,
        )
        saved_rev = SavedRevision(revision=applied_rev, sequence=2, source_operation_id=op_id, config_fingerprint=candidate_fp)
        return report, "completed", None, apply_outcome, review_view, saved_rev

    if case.expected.outcome == "clarification_required":
        clarification = AskUser(
            question="Which customer event topic should the integration consume?",
            missing_fact="Intended customer event topic",
            allowed_choices=["customer.created", "customer.updated"],
        )
        report = InvestigationReport(
            status="clarification_required", terminal_reason="clarification_requested", context=context,
            counters=make_counters(),
            action_trace=[*action_trace, TraceEntry(action="ask_user", outcome="accepted", selected_by_model_attempt=1)],
            citations=evidence_items, summary=clarification.question, clarification=clarification,
            evidence_received=receipts if is_smoke else None,
        )
        return report, "skipped", "no_eligible_candidate", None, None, baseline_saved

    if case.expected.outcome == "partial" or workflow == "blind":
        report = InvestigationReport(
            status="partial", terminal_reason="insufficient_evidence", context=context,
            counters=make_counters(), action_trace=action_trace, citations=evidence_items,
            summary="Synthetic insufficient evidence outcome.", evidence_received=receipts if is_smoke else None,
        )
        return report, "skipped", "no_eligible_candidate", None, None, baseline_saved

    report = InvestigationReport(
        status="diagnosed", terminal_reason="diagnosis_accepted", context=context,
        counters=make_counters(),
        action_trace=[*action_trace, TraceEntry(action="finish_investigation", outcome="accepted", selected_by_model_attempt=1)],
        citations=evidence_items, summary="Synthetic diagnosis accepted.",
        evidence_received=receipts if is_smoke else None,
    )
    return report, "skipped", "no_eligible_candidate", None, None, baseline_saved


def _build_synthetic_bundle() -> tuple[dict[str, dict[str, Any]], EvaluationSuite]:
    suite = load_suite(SUITE_PATH)
    settings = smoke_settings(live=False, suite=True)
    manifest_sha = sha256(SUITE_PATH.read_bytes()).hexdigest()
    retrieval, labels_sha = _build_synthetic_retrieval()
    identity = {
        "git_revision": SYNTH_REVISION, "python_source_sha256": SYNTH_PYTHON_SHA,
        "prompt_source_sha256": SYNTH_PROMPT_SHA, "suite_manifest_sha256": manifest_sha,
        "retrieval_labels_sha256": labels_sha, "evaluation_database": SYNTH_DB_SHA,
    }

    class _CorpusStub:
        snapshot_id = SYNTH_SNAPSHOT

    files: dict[str, dict[str, Any]] = {}
    for split in SPLITS:
        split_cases = suite.select(split=split)
        smoke_runs: list[dict[str, Any]] = []
        for case in split_cases:
            for workflow in SMOKE_WORKFLOWS:
                inv, *_ = _build_investigation_and_apply(
                    suite, case, workflow, attempt_id=f"smoke-{case.id}-{workflow}",
                    integration_ref=INTEGRATION, snapshot_id=SYNTH_SNAPSHOT, is_smoke=True,
                )
                smoke_runs.append({
                    "case": case.id, "workflow": workflow, "split": case.split,
                    "fixture": case.fixture, "symptom": case.symptom, "elapsed_seconds": 0.12,
                    "fixture_setup_http_requests": 1,
                    "evidence_refs": [item.evidence_ref for item in inv.citations],
                    "trial_refs": [item.trial_ref for item in inv.trials],
                    "outcome": inv.status,
                    "outcome_stage": "isolated_trial" if inv.status == "candidate_ready_for_review" else "investigation",
                    "investigation": inv.model_dump(mode="json", exclude_none=True),
                    "grade": grade_suite(case, inv),
                })

        files[f"{split}.smoke.json"] = {
            "status": "completed", "mode": "stub", "live_agent_behavior": "not_run",
            "suite_version": suite.suite_version, "max_runs": 2 * len(split_cases),
            "corpus_snapshot_id": SYNTH_SNAPSHOT,
            "per_run_limits": {
                "model_attempts": settings.max_model_turns, "mcp_attempts": settings.max_tool_calls,
                "lab_http_attempts": settings.max_lab_http_requests, "trials": settings.max_trials,
                "tokens": settings.max_run_tokens, "estimated_cost_usd": str(settings.max_estimated_run_cost),
                "active_seconds": settings.max_active_seconds, "transport_attempts_per_decision": 1,
            },
            "runs": smoke_runs,
        }

        cells = [Cell(case_id=case.id, workflow=wf, trial=1) for case in split_cases for wf in WORKFLOWS]
        attempts: list[Attempt] = []
        for case in split_cases:
            cv = case_version(suite, case)
            for workflow in WORKFLOWS:
                attempt_id = f"{split}-{case.id}-{workflow}-1"
                integration_ref = f"eval-{attempt_id}"
                fixture = build_fixture(suite.fixtures[case.fixture], integration_ref, seed=SEEDS[INTEGRATION])
                inv, apply_state, apply_reason, apply_out, review_rec, saved_rev = _build_investigation_and_apply(
                    suite, case, workflow, attempt_id=attempt_id,
                    integration_ref=integration_ref, snapshot_id=SYNTH_SNAPSHOT, is_smoke=False,
                )
                attempts.append(Attempt(
                    attempt_id=attempt_id, case_id=case.id, case_version=cv,
                    fixture_version=fixture.fixture_version, category=case.category,
                    split=case.split, workflow=workflow, trial=1, integration_ref=integration_ref,
                    state="completed", elapsed_seconds=0.25, investigation_seconds=0.2,
                    apply_seconds=0.05 if apply_state == "completed" else None,
                    fixture_setup_http_requests=1,
                    direct_retrieval_queries=1 if workflow in ("deterministic", "blind") else 0,
                    investigation=inv, apply_state=apply_state, apply_reason=apply_reason,
                    apply=apply_out, review_record=review_rec, saved_revision=saved_rev,
                ))

        progress = BenchmarkProgress(identity=identity, cells=cells)
        report = new_report(
            suite, _CorpusStub(), settings, live=False, apply=True,  # type: ignore[arg-type]
            max_runs=4 * len(split_cases), trials=1, progress=progress,
        ).model_copy(update={"attempts": attempts, "retrieval": deepcopy(retrieval)})
        files[f"{split}.checkpoint.json"] = report.model_dump(mode="json")
        files[f"{split}.scored.json"] = score_report(suite, report)
    return files, suite


@pytest.fixture(scope="module")
def synthetic_env() -> tuple[dict[str, dict[str, Any]], EvaluationSuite]:
    return _build_synthetic_bundle()


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _write_bundle(
    target: Path, bundle: dict[str, dict[str, Any]], *,
    suite: EvaluationSuite | None = None, rescore_splits: tuple[Split, ...] = (),
) -> dict[str, dict[str, Any]]:
    copied = deepcopy(bundle)
    if suite is not None:
        for split in rescore_splits:
            rep = EvaluationReport.model_validate(copied[f"{split}.checkpoint.json"])
            copied[f"{split}.scored.json"] = score_report(suite, rep)
    target.mkdir(parents=True, exist_ok=True)
    for name, payload in copied.items():
        _write_json(target / name, payload)
    return copied


def _rescore_and_write(
    target: Path, data: dict[str, dict[str, Any]], suite: EvaluationSuite, splits: tuple[Split, ...],
) -> None:
    for split in splits:
        rep = EvaluationReport.model_validate(data[f"{split}.checkpoint.json"])
        data[f"{split}.scored.json"] = score_report(suite, rep)
        _write_json(target / f"{split}.checkpoint.json", data[f"{split}.checkpoint.json"])
        _write_json(target / f"{split}.scored.json", data[f"{split}.scored.json"])


def _run_in_process(artifacts_dir: Path, *extra: str, expected_revision: str | None = None, expected_snapshot: str | None = None) -> dict[str, Any]:
    return checker.check_artifacts(
        artifacts_dir, suite_path=SUITE_PATH, retrieval_labels_path=LABELS_PATH,
        expected_revision=expected_revision, expected_snapshot=expected_snapshot,
    )


def _run_cli(artifacts_dir: Path, *extra_args: str) -> tuple[int, dict[str, Any], str]:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--artifacts-dir", str(artifacts_dir), "--suite", str(SUITE_PATH), *extra_args],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    return proc.returncode, json.loads(proc.stdout), proc.stderr


def _criteria(result: dict[str, Any]) -> set[str]:
    return {item["criterion"] for item in result["failures"]}


def test_valid_complete_bundle_passes_via_cli_and_reports_scope_honestly(tmp_path, synthetic_env):
    bundle, _ = synthetic_env
    _write_bundle(tmp_path, bundle)
    code, result, stderr = _run_cli(
        tmp_path, "--expected-revision", SYNTH_REVISION, "--expected-snapshot", SYNTH_SNAPSHOT,
    )
    assert code == 0, (result, stderr)
    assert stderr == ""
    assert result["status"] == "passed"
    assert result["semantic_correctness_verified"] is False
    assert "36/36" not in json.dumps(result)
    assert result["failures"] == []
    assert result["observed_counts"]["total"] == {
        "smoke_unique_cases": 36, "smoke_attempts": 72, "smoke_unique_keys": 72,
        "matrix_unique_cases": 36, "matrix_attempts": 144, "matrix_unique_keys": 144,
    }
    unavailable = result["provenance"]["smoke_unavailable_metadata"]
    assert {"schema_version", "suite_fingerprint", "benchmark.identity.git_revision"} <= set(unavailable)


@pytest.mark.parametrize("missing_name", [
    "development.smoke.json", "validation.checkpoint.json", "held-out.scored.json",
])
def test_missing_required_file_fails(tmp_path, synthetic_env, missing_name):
    bundle, _ = synthetic_env
    _write_bundle(tmp_path, bundle)
    (tmp_path / missing_name).unlink()
    result = _run_in_process(tmp_path)
    assert result["status"] == "failed"
    assert any(item["criterion"] == "missing_file" and item["file"] == missing_name for item in result["failures"])


def test_malformed_json_duplicate_keys_and_checkpoint_derived_field_fail(tmp_path, synthetic_env):
    bundle, _ = synthetic_env
    _write_bundle(tmp_path, bundle)
    canary = "CANARY_SECRET_TOKEN_987654"
    (tmp_path / "development.smoke.json").write_text(f'{{"broken": "{canary}"', encoding="utf-8")
    (tmp_path / "validation.checkpoint.json").write_text('{"schema_version": 1, "schema_version": 1}', encoding="utf-8")
    ckpt = deepcopy(bundle["held-out.checkpoint.json"])
    ckpt["summary"] = {"tampered": True}
    _write_json(tmp_path / "held-out.checkpoint.json", ckpt)

    code, result, stderr = _run_cli(tmp_path)
    assert code == 1
    assert canary not in json.dumps(result) and canary not in stderr
    assert {"malformed_json", "invalid_schema"} <= _criteria(result)


def test_missing_and_duplicate_attempts_fail(tmp_path, synthetic_env):
    bundle, suite = synthetic_env
    data = _write_bundle(tmp_path, bundle)
    smoke_runs = data["validation.smoke.json"]["runs"]
    dropped_smoke = (smoke_runs[0]["case"], smoke_runs[0]["workflow"])
    smoke_runs[0] = deepcopy(smoke_runs[1])
    _write_json(tmp_path / "validation.smoke.json", data["validation.smoke.json"])

    removed = data["held-out.checkpoint.json"]["attempts"].pop(0)
    _write_json(tmp_path / "held-out.checkpoint.json", data["held-out.checkpoint.json"])

    ckpt = data["development.checkpoint.json"]
    dup = deepcopy(ckpt["attempts"][1])
    dup["attempt_id"] = "dup-attempt-id"
    dup["integration_ref"] = "eval-dup-integration"
    ckpt["attempts"][0] = dup
    _rescore_and_write(tmp_path, data, suite, ("development",))

    result = _run_in_process(tmp_path)
    assert result["status"] == "failed"
    assert any(item["criterion"] == "duplicate_attempt_key" and item["file"] == "validation.smoke.json" for item in result["failures"])
    assert any(item["criterion"] == "missing_attempt_key" and (item.get("case_id"), item.get("workflow")) == dropped_smoke for item in result["failures"])
    assert any(item["criterion"] == "duplicate_attempt_key" and item["file"] == "development.checkpoint.json" for item in result["failures"])
    assert any(item["criterion"] == "missing_attempt_key" and item.get("case_id") == removed["case_id"] for item in result["failures"])


def test_unexpected_case_workflow_wrong_split_and_wrong_trial_fail(tmp_path, synthetic_env):
    bundle, _ = synthetic_env
    data = _write_bundle(tmp_path, bundle)
    data["validation.smoke.json"]["runs"][0]["workflow"] = "deterministic"
    data["validation.smoke.json"]["runs"][1]["case"] = "nonexistent-case"
    dev_case = data["development.smoke.json"]["runs"][0]["case"]
    data["validation.smoke.json"]["runs"][2]["case"] = dev_case
    data["validation.smoke.json"]["runs"][2]["split"] = "validation"
    _write_json(tmp_path / "validation.smoke.json", data["validation.smoke.json"])

    data["held-out.checkpoint.json"]["attempts"][0]["trial"] = 2
    _write_json(tmp_path / "held-out.checkpoint.json", data["held-out.checkpoint.json"])

    result = _run_in_process(tmp_path)
    assert result["status"] == "failed"
    assert {"unexpected_workflow", "unexpected_case", "wrong_split", "wrong_trial"} <= _criteria(result)


def test_interrupted_in_flight_and_live_blocker_fail(tmp_path, synthetic_env):
    bundle, suite = synthetic_env
    data = _write_bundle(tmp_path, bundle)
    bench = data["development.checkpoint.json"]["benchmark"]
    bench["in_flight"] = deepcopy(bench["cells"][0])
    bench["interrupted"] = [deepcopy(bench["cells"][1])]
    bench["live_blocker"] = "provider_http_429"
    _rescore_and_write(tmp_path, data, suite, ("development",))

    result = _run_in_process(tmp_path)
    assert result["status"] == "failed"
    assert {"in_flight_cell", "interrupted_cell", "live_blocker"} <= _criteria(result)


@pytest.mark.parametrize(("defect", "expected_criterion"), [
    ("attempt_failed", "technical_failure"),
    ("model_failed", "technical_failure"),
    ("budget_exhausted", "budget_exhausted"),
    ("counter_over_budget", "budget_exhausted"),
    ("trial_lab_failed", "technical_failure"),
    ("inconsistent_apply", "inconsistent_attempt_state"),
    ("charged_tokens_over_budget", "budget_exhausted"),
    ("charged_tokens_over_reserved", "accounting_inconsistency"),
    ("charged_cost_over_budget", "budget_exhausted"),
    ("charged_cost_over_reserved", "accounting_inconsistency"),
    ("apply_http_over_budget", "budget_exhausted"),
    ("verification_http_mismatch", "accounting_inconsistency"),
    ("verification_http_under_checks", "accounting_inconsistency"),
    ("trial_http_over_budget", "budget_exhausted"),
    ("trial_http_counter_mismatch", "accounting_inconsistency"),
    ("baseline_model_usage", "accounting_inconsistency"),
    ("model_missing_charged_accounting", "accounting_inconsistency"),
    ("model_zero_reservation", "accounting_inconsistency"),
    ("model_zero_charged_with_valid_reservation", "accounting_inconsistency"),
    ("deterministic_provider_usage", "accounting_inconsistency"),
    ("blind_provider_usage", "accounting_inconsistency"),
])
def test_accounting_technical_and_state_defects_fail_even_when_rescored(
    tmp_path, synthetic_env, defect, expected_criterion,
):
    bundle, suite = synthetic_env
    data = _write_bundle(tmp_path, bundle)
    ckpt = data["development.checkpoint.json"]
    attempt = next(
        a for a in ckpt["attempts"]
        if a["workflow"] == "adaptive" and a["investigation"]["status"] == "candidate_ready_for_review"
    )
    if defect == "attempt_failed":
        attempt["state"] = "failed"
        attempt["error"] = "EVALUATION_ATTEMPT_FAILED"
    elif defect == "model_failed":
        attempt["investigation"]["status"] = "partial"
        attempt["investigation"]["terminal_reason"] = "model_failed"
        attempt["investigation"]["model_error"] = "provider_http_500"
    elif defect == "budget_exhausted":
        attempt["investigation"]["status"] = "partial"
        attempt["investigation"]["terminal_reason"] = "budget_exhausted"
    elif defect == "counter_over_budget":
        attempt["investigation"]["counters"]["model_attempts"] = 99
    elif defect == "trial_lab_failed":
        attempt["investigation"]["trials"][0]["outcome"] = "lab_failed"
    elif defect == "inconsistent_apply":
        attempt["apply_state"] = "skipped"
        attempt["apply_reason"] = "no_eligible_candidate"
        attempt["apply"] = None
        attempt["review_record"] = None
    elif defect == "charged_tokens_over_budget":
        attempt["investigation"]["counters"]["tokens_charged"] = 999999
    elif defect == "charged_tokens_over_reserved":
        attempt["investigation"]["counters"]["tokens_charged"] = 60000
    elif defect == "charged_cost_over_budget":
        attempt["investigation"]["counters"]["estimated_cost_charged_usd"] = "999.00"
    elif defect == "charged_cost_over_reserved":
        attempt["investigation"]["counters"]["estimated_cost_charged_usd"] = "0.10"
    elif defect == "apply_http_over_budget":
        attempt["apply"]["http_attempts"] = 999
        attempt["review_record"]["verification"]["http_attempts"] = 999
    elif defect == "verification_http_mismatch":
        attempt["apply"]["http_attempts"] = 5
    elif defect == "verification_http_under_checks":
        attempt["apply"]["http_attempts"] = 1
        attempt["review_record"]["verification"]["http_attempts"] = 1
    elif defect == "trial_http_over_budget":
        attempt["investigation"]["trials"][0]["http_attempts"] = 999
        attempt["investigation"]["counters"]["trial_http_attempts"] = 999
    elif defect == "trial_http_counter_mismatch":
        attempt["investigation"]["counters"]["trial_http_attempts"] = 7
    elif defect == "model_missing_charged_accounting":
        attempt["investigation"]["counters"]["tokens_charged"] = None
        attempt["investigation"]["counters"]["estimated_cost_charged_usd"] = None
    elif defect == "model_zero_reservation":
        c = attempt["investigation"]["counters"]
        c["tokens_reserved"] = 0
        c["tokens_charged"] = 0
        c["estimated_cost_reserved_usd"] = "0"
        c["estimated_cost_charged_usd"] = "0"
    elif defect == "model_zero_charged_with_valid_reservation":
        c = attempt["investigation"]["counters"]
        c["tokens_charged"] = 0
        c["estimated_cost_charged_usd"] = "0"
    elif defect == "deterministic_provider_usage":
        baseline = next(a for a in ckpt["attempts"] if a["workflow"] == "deterministic")
        baseline["investigation"]["counters"]["provider_usage"] = {"responses": 1, "total_token_count": 9999999}
        attempt = baseline
    elif defect == "blind_provider_usage":
        baseline = next(a for a in ckpt["attempts"] if a["workflow"] == "blind")
        baseline["investigation"]["counters"]["provider_usage"] = {"responses": 1, "total_token_count": 9999999}
        attempt = baseline
    else:
        baseline = next(a for a in ckpt["attempts"] if a["workflow"] == "deterministic")
        baseline["investigation"]["counters"]["tokens_charged"] = 100
        attempt = baseline

    _rescore_and_write(tmp_path, data, suite, ("development",))
    result = _run_in_process(tmp_path)
    assert result["status"] == "failed"
    assert any(
        item["criterion"] == expected_criterion
        and item.get("case_id") == attempt["case_id"]
        and item.get("workflow") == attempt["workflow"]
        for item in result["failures"]
    )


def test_smoke_trial_and_charged_overruns_fail(tmp_path, synthetic_env):
    bundle, _ = synthetic_env
    data = _write_bundle(tmp_path, bundle)
    runs = data["development.smoke.json"]["runs"]
    trial_run = next(r for r in runs if r["investigation"]["trials"])
    trial_run["investigation"]["trials"][0]["http_attempts"] = 999
    trial_run["investigation"]["counters"]["tokens_charged"] = 999999
    trial_run["investigation"]["counters"]["estimated_cost_charged_usd"] = "999.00"
    zero_run = next(r for r in runs if r is not trial_run and r["investigation"]["counters"]["model_attempts"] > 0)
    zero_run["investigation"]["counters"]["tokens_reserved"] = 0
    zero_run["investigation"]["counters"]["tokens_charged"] = None
    zero_run["investigation"]["counters"]["estimated_cost_reserved_usd"] = "0"
    zero_run["investigation"]["counters"]["estimated_cost_charged_usd"] = None
    _write_json(tmp_path / "development.smoke.json", data["development.smoke.json"])

    result = _run_in_process(tmp_path)
    assert result["status"] == "failed"
    assert {"budget_exhausted", "accounting_inconsistency"} <= _criteria(result)


def test_identical_cross_split_provenance_and_budget_canaries_are_redacted(tmp_path, synthetic_env):
    bundle, suite = synthetic_env
    data = _write_bundle(tmp_path, bundle)
    canaries = (
        "SECRET_DB_CANARY_ALPHA",
        "SECRET_BUDGET_CANARY_BETA",
        "SECRET_NESTED_BUDGET_CANARY_GAMMA",
        "SECRET_REV_CANARY_DELTA",
    )
    for split in SPLITS:
        ckpt = data[f"{split}.checkpoint.json"]
        ckpt["benchmark"]["identity"]["evaluation_database"] = "postgresql://user:SECRET_DB_CANARY_ALPHA@localhost/db"
        ckpt["benchmark"]["identity"]["git_revision"] = "SECRET_REV_CANARY_DELTA"
        ckpt["budgets"]["extra"] = "SECRET_BUDGET_CANARY_BETA"
        ckpt["budgets"]["verification"]["nested_secret"] = "SECRET_NESTED_BUDGET_CANARY_GAMMA"
    _rescore_and_write(tmp_path, data, suite, SPLITS)

    code, result, stderr = _run_cli(tmp_path)
    assert code == 1
    assert stderr == ""
    serialized = json.dumps(result)
    for canary in canaries:
        assert canary not in serialized, f"Leaked {canary} in CLI stdout"
        assert canary not in stderr, f"Leaked {canary} in CLI stderr"
    assert result["provenance"]["evaluation_database"] is None
    assert result["provenance"]["git_revision"] is None
    assert result["provenance"]["per_run_budgets"] is None
    assert result["provenance"]["expected_per_run_budgets"]["lab_http_attempts"] == 18
    assert {"invalid_provenance", "budget_mismatch"} <= _criteria(result)


def test_valid_full_reservation_and_partial_settlement_both_pass(tmp_path, synthetic_env):
    bundle, suite = synthetic_env
    data = _write_bundle(tmp_path, bundle)
    # Switch one model-backed attempt to full (unsettled) reservation with provider_usage=None,
    # keeping all other model-backed attempts at valid partial settlement (charged < reserved).
    ckpt = data["development.checkpoint.json"]
    attempt = next(a for a in ckpt["attempts"] if a["workflow"] == "adaptive")
    c = attempt["investigation"]["counters"]
    c["tokens_charged"] = c["tokens_reserved"]
    c["estimated_cost_charged_usd"] = c["estimated_cost_reserved_usd"]
    c["provider_usage"] = None
    _rescore_and_write(tmp_path, data, suite, ("development",))

    result = _run_in_process(tmp_path)
    assert result["status"] == "passed", result["failures"]


@pytest.mark.parametrize(("defect", "expected_criterion"), [
    ("empty_methods", "retrieval_incomplete"),
    ("missing_labels_sha256", "retrieval_provenance_mismatch"),
    ("wrong_labels_sha256", "retrieval_provenance_mismatch"),
    ("missing_query", "retrieval_missing_query"),
    ("duplicate_query", "retrieval_duplicate_query"),
    ("wrong_recall_metric", "retrieval_metric_mismatch"),
    ("wrong_hit1_metric", "retrieval_metric_mismatch"),
    ("wrong_unanswerable_count", "retrieval_metric_mismatch"),
    ("wrong_limit", "retrieval_invalid"),
    ("wrong_scopes", "retrieval_invalid"),
])
def test_retrieval_defects_fail_even_when_rescored(tmp_path, synthetic_env, defect, expected_criterion):
    bundle, suite = synthetic_env
    data = _write_bundle(tmp_path, bundle)
    ret = data["development.checkpoint.json"]["retrieval"]
    if defect == "empty_methods":
        ret["hybrid"] = {}
        ret["keyword_only"] = {}
    elif defect == "missing_labels_sha256":
        ret.pop("labels_sha256")
    elif defect == "wrong_labels_sha256":
        ret["labels_sha256"] = "0" * 64
    elif defect == "missing_query":
        ret["hybrid"]["queries"].pop(0)
    elif defect == "duplicate_query":
        ret["hybrid"]["queries"][0] = deepcopy(ret["hybrid"]["queries"][1])
    elif defect == "wrong_recall_metric":
        ret["hybrid"]["recall_at_5"] = 0.5
    elif defect == "wrong_hit1_metric":
        ret["keyword_only"]["hit_at_1_count"] = 28
    elif defect == "wrong_unanswerable_count":
        ret["hybrid"]["unanswerable"]["with_results"] = 0
    elif defect == "wrong_limit":
        ret["limit"] = 10
    else:
        ret["scopes"] = ["internal"]

    _rescore_and_write(tmp_path, data, suite, ("development",))
    result = _run_in_process(tmp_path)
    assert result["status"] == "failed"
    assert expected_criterion in _criteria(result)


def test_cross_split_duplicate_attempt_id_and_integration_ref_fail_even_when_rescored(tmp_path, synthetic_env):
    bundle, suite = synthetic_env
    data = _write_bundle(tmp_path, bundle)
    dev_a0 = data["development.checkpoint.json"]["attempts"][0]
    val_a0 = data["validation.checkpoint.json"]["attempts"][0]
    val_a0["attempt_id"] = dev_a0["attempt_id"]
    val_a0["integration_ref"] = dev_a0["integration_ref"]
    val_a0["investigation"]["context"]["integration_ref"] = dev_a0["integration_ref"]
    if val_a0["apply"] is not None:
        val_a0["apply"]["integration_ref"] = dev_a0["integration_ref"]
        val_a0["review_record"]["integration_ref"] = dev_a0["integration_ref"]
    _rescore_and_write(tmp_path, data, suite, ("validation",))

    result = _run_in_process(tmp_path)
    assert result["status"] == "failed"
    assert {"duplicate_attempt_id", "duplicate_integration_ref"} <= _criteria(result)


def test_mode_model_suite_snapshot_revision_and_budget_mismatches_fail(tmp_path, synthetic_env):
    bundle, _ = synthetic_env
    data = _write_bundle(tmp_path, bundle)
    data["development.smoke.json"]["mode"] = "live"
    data["development.smoke.json"]["live_agent_behavior"] = "passed"
    data["development.smoke.json"]["max_runs"] = 35
    data["development.smoke.json"]["per_run_limits"]["model_attempts"] = 4
    _write_json(tmp_path / "development.smoke.json", data["development.smoke.json"])

    data["validation.smoke.json"]["corpus_snapshot_id"] = "a" * 64
    _write_json(tmp_path / "validation.smoke.json", data["validation.smoke.json"])

    ckpt = data["held-out.checkpoint.json"]
    ckpt["suite_fingerprint"] = "f" * 64
    ckpt["suite_version"] = "investigations-v999"
    ckpt["benchmark"]["identity"]["suite_manifest_sha256"] = "e" * 64
    ckpt["benchmark"]["identity"]["git_revision"] = "9" * 40
    ckpt["model"]["mode"] = "live"
    ckpt["model"]["id"] = "gemini-custom"
    ckpt["budgets"]["max_runs"] = 47
    ckpt["budgets"]["verification"]["lab_http_attempts"] = 99
    ckpt["trial_count"] = 2
    ckpt["apply_enabled"] = False
    _write_json(tmp_path / "held-out.checkpoint.json", ckpt)

    result = _run_in_process(tmp_path, expected_revision=SYNTH_REVISION, expected_snapshot=SYNTH_SNAPSHOT)
    assert result["status"] == "failed"
    assert {
        "invalid_mode", "invalid_model_identity", "suite_fingerprint_mismatch",
        "suite_version_mismatch", "corpus_snapshot_mismatch", "provenance_mismatch",
        "revision_mismatch", "run_cap_mismatch", "budget_mismatch",
        "wrong_trial_count", "apply_mode_mismatch",
    } <= _criteria(result)


def test_modified_scored_raw_evidence_and_tampered_derived_fields_fail(tmp_path, synthetic_env):
    bundle, _ = synthetic_env
    data = _write_bundle(tmp_path, bundle)
    canary = "RAW_PROVIDER_PAYLOAD_CANARY_4242"
    scored = data["development.scored.json"]
    scored["attempts"][0]["investigation"]["summary"] = canary
    scored["summary"]["adaptive"]["all"]["completed"] = True
    attempt_id = scored["attempts"][0]["attempt_id"]
    scored["per_attempt"][attempt_id]["false_resolution"] = True
    scored["coverage"]["planned"] = 999
    _write_json(tmp_path / "development.scored.json", scored)
    del data["validation.scored.json"]["summary"]
    _write_json(tmp_path / "validation.scored.json", data["validation.scored.json"])

    result = _run_in_process(tmp_path)
    assert result["status"] == "failed"
    assert canary not in json.dumps(result)
    assert {
        "scored_raw_evidence_mismatch", "summary_score_mismatch",
        "per_attempt_score_mismatch", "coverage_mismatch", "missing_derived_field",
    } <= _criteria(result)


def test_tampered_smoke_grade_and_bool_coercion_fail(tmp_path, synthetic_env):
    bundle, _ = synthetic_env
    data = _write_bundle(tmp_path, bundle)
    run0, run1 = data["development.smoke.json"]["runs"][:2]
    run0["grade"]["outcome_matches"] = not run0["grade"]["outcome_matches"]
    run1["grade"]["patch_matches"] = 1 if run1["grade"]["patch_matches"] is True else 0
    _write_json(tmp_path / "development.smoke.json", data["development.smoke.json"])

    result = _run_in_process(tmp_path)
    grade_failures = [item for item in result["failures"] if item["criterion"] == "smoke_grade_mismatch"]
    assert len(grade_failures) == 2


def test_credential_canaries_in_untrusted_identifiers_and_keys_are_redacted(tmp_path, synthetic_env):
    bundle, _ = synthetic_env
    data = _write_bundle(tmp_path, bundle)
    canaries = [
        "CANARY_SMOKE_CASE_111", "CANARY_SMOKE_WF_222", "CANARY_TOP_KEY_333",
        "CANARY_RUN_KEY_444", "CANARY_MATRIX_CASE_555", "CANARY_MATRIX_WF_666",
        "CANARY_ID_KEY_777", "CANARY_RET_KEY_888", "CANARY_QUERY_ID_999",
        "CANARY_PA_KEY_000", "CANARY_CKPT_EXTRA_121",
    ]
    smoke = data["development.smoke.json"]
    smoke["CANARY_TOP_KEY_333"] = 1
    smoke["runs"][0]["case"] = "CANARY_SMOKE_CASE_111"
    smoke["runs"][1]["workflow"] = "CANARY_SMOKE_WF_222"
    smoke["runs"][2]["CANARY_RUN_KEY_444"] = 1
    _write_json(tmp_path / "development.smoke.json", smoke)

    dev_ckpt = data["development.checkpoint.json"]
    dev_ckpt["benchmark"]["identity"]["CANARY_ID_KEY_777"] = "secret"
    dev_ckpt["retrieval"]["CANARY_RET_KEY_888"] = "secret"
    dev_ckpt["retrieval"]["hybrid"]["queries"][0]["id"] = "CANARY_QUERY_ID_999"
    dev_ckpt["attempts"][0]["case_id"] = "CANARY_MATRIX_CASE_555"
    _write_json(tmp_path / "development.checkpoint.json", dev_ckpt)

    held_ckpt = data["held-out.checkpoint.json"]
    held_ckpt["CANARY_CKPT_EXTRA_121"] = 1
    held_ckpt["attempts"][1]["workflow"] = "CANARY_MATRIX_WF_666"
    _write_json(tmp_path / "held-out.checkpoint.json", held_ckpt)

    val_scored = data["validation.scored.json"]
    val_scored["per_attempt"]["CANARY_PA_KEY_000"] = {"false_resolution": False}
    _write_json(tmp_path / "validation.scored.json", val_scored)

    code, result, stderr = _run_cli(tmp_path)
    assert code == 1
    assert stderr == ""
    serialized = json.dumps(result)
    for canary in canaries:
        assert canary not in serialized, f"Leaked {canary}"
        assert canary not in stderr, f"Leaked {canary} to stderr"
    assert {
        "unexpected_case", "unexpected_workflow", "retrieval_unexpected_query",
        "per_attempt_score_mismatch", "invalid_schema",
    } <= _criteria(result)


def test_missing_artifacts_dir_and_bad_cli_args_exit_nonzero(tmp_path):
    code, result, _ = _run_cli(tmp_path / "does-not-exist")
    assert code == 1
    assert "missing_artifacts_dir" in _criteria(result)

    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--artifacts-dir", str(tmp_path), "--expected-revision", "not-a-sha"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 2
