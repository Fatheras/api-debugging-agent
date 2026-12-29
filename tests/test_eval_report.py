"""Offline regression tests for scripts/eval_report.py and check_eval.py reporting flags.

Reuses the synthetic in-memory fixtures from tests/test_check_eval.py. Does not require
ignored historical artifacts, PostgreSQL, Docker, network access, cloud credentials, or
paid inference.
"""

from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import pytest

from api_debugger.durable_execution import compute_proposal_fingerprint
from api_debugger.evaluation_run import EvaluationReport, score_report
from api_debugger.evaluation_scoring import ReviewAnnotation, SavedRevision
from api_debugger.evaluation_suite import SUITE_PATH, EvaluationSuite, build_fixture
from api_debugger.investigation_trial import AppliedChange
from api_debugger.lab.cases import SEEDS, config_fingerprint
from api_debugger.phase4_smoke import INTEGRATION
from api_debugger.retrieval_evaluation import LABELS_PATH

import test_check_eval as tce

pytestmark = pytest.mark.offline

ROOT = Path(__file__).resolve().parents[1]
REPORT_SCRIPT_PATH = ROOT / "scripts" / "eval_report.py"
_SPEC = importlib.util.spec_from_file_location("eval_report", REPORT_SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
eval_report = importlib.util.module_from_spec(_SPEC)
sys.modules["eval_report"] = eval_report
_SPEC.loader.exec_module(eval_report)

checker = tce.checker


@pytest.fixture(scope="module")
def synthetic_env() -> tuple[dict[str, dict[str, Any]], EvaluationSuite]:
    return tce._build_synthetic_bundle()


def _dir_hashes(directory: Path) -> dict[str, str]:
    return {
        p.name: sha256(p.read_bytes()).hexdigest()
        for p in sorted(directory.iterdir())
        if p.is_file()
    }


def _set_mcp_direct_retrieval_none(data: dict[str, dict[str, Any]], suite: EvaluationSuite) -> None:
    for split in tce.SPLITS:
        ckpt = data[f"{split}.checkpoint.json"]
        for att in ckpt["attempts"]:
            if att["workflow"] in ("adaptive", "fixed"):
                att["direct_retrieval_queries"] = None
        data[f"{split}.scored.json"] = score_report(suite, EvaluationReport.model_validate(ckpt))


def _add_blind_speculative_outcomes(
    data: dict[str, dict[str, Any]], suite: EvaluationSuite,
) -> int:
    """Mutate synthetic blind no-change attempts into unapplied speculative searches."""
    no_change_spec_target = {"uns-upstream-503", "noise-v1-old-v2-probe"}
    added = 0
    for split in tce.SPLITS:
        ckpt = data[f"{split}.checkpoint.json"]
        changed = False
        for att in ckpt["attempts"]:
            if att["workflow"] != "blind" or att["case_id"] not in no_change_spec_target:
                continue
            changed = True
            case = next(c for c in suite.cases if c.id == att["case_id"])
            fixture = build_fixture(suite.fixtures[case.fixture], att["integration_ref"], seed=SEEDS[INTEGRATION])
            inv = att["investigation"]
            prop = {
                "proposal_ref": f"spec-prop-{att['attempt_id']}",
                "proposal_revision": 1,
                "run_ref": inv["context"]["run_ref"],
                "integration_ref": att["integration_ref"],
                "corpus_snapshot_id": tce.SYNTH_SNAPSHOT,
                "baseline_revision": fixture.revision,
                "fixture_version": fixture.fixture_version,
                "candidate_fingerprint": sha256(f"spec-{att['case_id']}".encode()).hexdigest(),
                "diff": [{"path": "/pagination/max_requests", "before": 3, "after": 2}],
                "evidence_refs": [f"{att['integration_ref']}:request:1"],
                "explanation": "Speculative blind proposal.",
                "expected_effect": "Test alternative pagination setting.",
            }
            trial = {
                "trial_ref": f"spec-trial-{att['attempt_id']}",
                "proposal_ref": prop["proposal_ref"],
                "candidate_fingerprint": prop["candidate_fingerprint"],
                "outcome": "failed",
                "reproduced": False,
                "baseline_reused": False,
                "http_attempts": 2,
                "baseline": tce._failing_checks(is_event=False, http_responses=1).model_dump(mode="json"),
                "candidate": tce._failing_checks(is_event=False, http_responses=1).model_dump(mode="json"),
                "healthy_regression": None,
                "repeat_baseline": None,
            }
            inv["status"] = "partial"
            inv["terminal_reason"] = "insufficient_evidence"
            inv["proposals"] = [prop]
            inv["trials"] = [trial]
            inv["action_trace"] = [
                {"action": "propose_config_patch", "outcome": "passed", "selected_by_model_attempt": None},
                {"action": "finish_investigation", "outcome": "passed", "selected_by_model_attempt": None},
            ]
            inv["counters"]["trial_attempts"] = 1
            inv["counters"]["lab_http_attempts_reserved"] = 2
            inv["counters"]["trial_http_attempts"] = 2
            att["apply_state"] = "skipped"
            att["apply_reason"] = "no_eligible_candidate"
            att["apply"] = None
            att["review_record"] = None
            att["apply_seconds"] = None
            att["direct_retrieval_queries"] = 1
            att["saved_revision"] = SavedRevision(
                revision=fixture.revision,
                sequence=1,
                source_operation_id=None,
                config_fingerprint=config_fingerprint(fixture.config.model_dump(mode="json")),
            ).model_dump(mode="json")
            added += 1
        if changed:
            data[f"{split}.scored.json"] = score_report(suite, EvaluationReport.model_validate(ckpt))
    return added


def test_valid_json_and_markdown_generation_and_consistency(
    tmp_path: Path, synthetic_env: tuple[dict[str, dict[str, Any]], EvaluationSuite],
) -> None:
    bundle, suite = synthetic_env
    data = deepcopy(bundle)
    _set_mcp_direct_retrieval_none(data, suite)
    art_dir = tmp_path / "artifacts"
    tce._write_bundle(art_dir, data)
    before_hashes = _dir_hashes(art_dir)
    out_json = tmp_path / "preview" / "summary.json"
    out_md = tmp_path / "preview" / "summary.md"

    result = checker.check_and_write_reports(
        art_dir, mode="semantic", expected_revision=tce.SYNTH_REVISION,
        expected_snapshot=tce.SYNTH_SNAPSHOT, summary_json=out_json, summary_md=out_md,
    )
    assert result["status"] == "passed"
    assert result["semantic_correctness_verified"] is True
    assert result["reports"] == {"json": "written", "markdown": "written"}
    assert _dir_hashes(art_dir) == before_hashes

    json_text = out_json.read_text(encoding="utf-8")
    summary = json.loads(json_text)
    md = out_md.read_text(encoding="utf-8")

    # Versioned schema & provenance
    assert summary["schema_version"] == 1
    assert summary["report_type"] == "evaluation_summary"
    assert summary["status"] == "passed"
    prov = summary["provenance"]
    assert prov["git_revision"] == tce.SYNTH_REVISION
    assert prov["corpus_snapshot_id"] == tce.SYNTH_SNAPSHOT
    assert prov["suite_version"] == suite.suite_version
    assert prov["suite_fingerprint"] == checker.suite_fingerprint(suite)
    assert prov["evaluation_profile"] == "stub-matrix"
    assert prov["backend"] == "stub"
    assert prov["execution_kind"] == "scripted_stub_offline"
    assert prov["approval_mode"] == "simulated_operator"
    assert prov["model"]["id"] == "scripted-gemini"
    assert "evaluation_database" not in prov
    assert "project_fingerprint" not in prov["model"]
    assert str(art_dir) not in json_text
    assert str(art_dir) not in md

    # Scripted vs baseline separation & counts
    assert summary["workflow_groups"]["scripted_model_workflows"] == ["adaptive", "fixed"]
    assert summary["workflow_groups"]["comparison_baselines"] == ["deterministic", "blind"]
    for wf in ("deterministic", "blind"):
        assert summary["workflows"][wf]["resources"]["model_attempts"] == 0
        assert summary["workflows"][wf]["resources"]["mcp_attempts"] == 0
        assert summary["workflows"][wf]["resources"]["provider_usage_status"] == "not_applicable"
        assert summary["workflows"][wf]["no_change"]["structured_diagnostic_checks"]["observations_complete"]["status"] == "not_applicable"

    counts = summary["counts"]
    assert counts["unique_cases"] == 36
    assert counts["smoke_attempts"] == 72
    assert counts["scored_attempts"] == 144
    assert counts["verification_status"] == "semantic_verified_offline"
    assert counts["total_persisted_verified_repairs"] == 66
    assert counts["total_structural_verified_resolution_matches"] == 66

    # Split and category aggregation match overall workflow totals
    for wf in ("adaptive", "fixed", "deterministic", "blind"):
        wf_all = summary["workflows"][wf]
        assert sum(summary["splits"][s]["by_workflow"][wf]["attempts"] for s in tce.SPLITS) == wf_all["attempts"]
        assert sum(
            summary["splits"][s]["by_workflow"][wf]["supported_repairs"]["persisted_approved_repairs"]["numerator"]
            for s in tce.SPLITS
        ) == wf_all["supported_repairs"]["persisted_approved_repairs"]["numerator"]
        assert sum(summary["categories"][c]["by_workflow"][wf]["attempts"] for c in summary["categories"]) == wf_all["attempts"]

    # Legitimate safe patch values stay intact and useful
    fanout = summary["examples"]["evt-missing-update-fanout"]
    assert fanout["page_sizes"] == [1, 1, 3]
    assert fanout["by_workflow"]["adaptive"]["actual_patch"] == [{
        "path": "/event_type", "before": "customer.created", "after": "customer.updated",
        "path_status": "allowed", "before_status": "allowed", "after_status": "allowed", "status": "allowed",
    }]
    assert fanout["by_workflow"]["adaptive"]["verified_resolution"] is True
    assert fanout["by_workflow"]["adaptive"]["structural_verified_resolution"] is True
    assert fanout["by_workflow"]["adaptive"]["healthy_regression_checks"]["customer_count"] == 3
    assert fanout["by_workflow"]["adaptive"]["post_apply_saved_checks"]["customer_count"] == 5

    # Human review & deduplicated retrieval
    assert summary["human_review_coverage"]["reviewed_attempts"] == 0
    assert summary["human_review_coverage"]["unreviewed_attempts"] == 144
    assert summary["retrieval"]["distinct_configurations"] == 1
    assert summary["retrieval"]["configurations"][0]["total_queries"] == 34

    # Readability: clear headings, no ambiguous abbreviations, split resource tables
    assert md.startswith("# Evaluation Summary\n")
    assert "FAILED" not in md.splitlines()[0]
    for heading in (
        "## Workflow Comparison",
        "## Supported Repair Correctness",
        "## No-Change Behavior",
        "## Category Outcomes",
        "## Split Coverage (Smoke vs Scored Matrix)",
        "## Resource Usage (Scored Matrix)",
        "### Execution and HTTP Calls",
        "### Accounting Reservations and Timing",
        "## Retrieval Performance",
        "## Focused Example: `evt-missing-update-fanout`",
        "## Appendix: Per-Case Results",
    ):
        assert heading in md
    for abbrev in ("Clar / Esc", "Unnec. Healthy Change", "False Res."):
        assert abbrev not in md
    assert "Clarification or Escalation" in md
    assert "Unnecessary Healthy Changes" in md
    assert "False Resolutions" in md

    for wf in ("adaptive", "fixed", "deterministic", "blind"):
        w = summary["workflows"][wf]
        ver_ratio = (
            f"{w['supported_repairs']['persisted_approved_repairs']['numerator']}"
            f"/{w['supported_repairs']['persisted_approved_repairs']['denominator']}"
        )
        model_n = w["resources"]["model_attempts"]
        mcp_n = w["resources"]["mcp_attempts"]
        spec_n = w["speculative_proposals"]["total_speculative_proposals"]
        pattern = (
            rf"\|\s*`{wf}`\s*\|[^|]*\|\s*{re.escape(ver_ratio)}\s*\|[^|]*\|[^|]*"
            rf"\|[^|]*\|[^|]*\|\s*{spec_n}\s*\|\s*{model_n}\s*\|\s*{mcp_n}\s*\|"
        )
        assert re.search(pattern, md), f"Markdown row mismatch for {wf}"

    # Zero vs unavailable vs not_applicable distinction
    assert summary["workflows"]["adaptive"]["resources"]["direct_retrieval_queries"]["status"] == "not_applicable"
    assert summary["workflows"]["adaptive"]["resources"]["provider_usage_status"] == "unavailable"
    assert summary["workflows"]["deterministic"]["resources"]["direct_retrieval_queries"]["value"] == 36
    assert summary["categories"]["healthy"]["by_workflow"]["adaptive"]["resources"]["apply_seconds"]["status"] == "not_applicable"
    assert summary["categories"]["healthy"]["by_workflow"]["adaptive"]["supported_repairs"]["incorrect_applications"]["status"] == "not_applicable"
    assert summary["categories"]["healthy"]["by_workflow"]["adaptive"]["supported_repairs"]["persisted_approved_repairs"]["status"] == "not_applicable"


def test_blind_speculative_search_accounting_and_partial_human_review(
    tmp_path: Path, synthetic_env: tuple[dict[str, dict[str, Any]], EvaluationSuite],
) -> None:
    bundle, suite = synthetic_env
    data = deepcopy(bundle)
    assert _add_blind_speculative_outcomes(data, suite) == 2

    dev_ckpt = data["development.checkpoint.json"]
    supp_att = next(a for a in dev_ckpt["attempts"] if a["workflow"] == "adaptive" and a["category"] == "supported")
    healthy_att = next(a for a in dev_ckpt["attempts"] if a["workflow"] == "adaptive" and a["category"] == "healthy")
    dev_ckpt["review_annotations"] = [
        ReviewAnnotation(
            attempt_id=supp_att["attempt_id"], reviewer="reviewer-a",
            diagnosis_correct=True, citations_supported=True, notes="verified",
        ).model_dump(mode="json"),
        ReviewAnnotation(
            attempt_id=healthy_att["attempt_id"], reviewer="reviewer-a",
            diagnosis_correct=True, citations_supported=False, notes="weak cite",
        ).model_dump(mode="json"),
    ]
    data["development.scored.json"] = score_report(suite, EvaluationReport.model_validate(dev_ckpt))

    art_dir = tmp_path / "artifacts"
    tce._write_bundle(art_dir, data)
    out_json = tmp_path / "out" / "summary.json"
    out_md = tmp_path / "out" / "summary.md"

    result = checker.check_and_write_reports(
        art_dir, mode="semantic", summary_json=out_json, summary_md=out_md,
    )
    assert result["status"] == "passed"
    summary = json.loads(out_json.read_text(encoding="utf-8"))
    blind = summary["workflows"]["blind"]
    assert blind["supported_repairs"]["failed_searches"] == 6
    assert blind["supported_repairs"]["persisted_approved_repairs"]["numerator"] == 12
    assert blind["speculative_proposals"]["on_failed_supported_searches"] == 6
    assert blind["speculative_proposals"]["on_no_change_cases"] == 3
    assert blind["speculative_proposals"]["total_speculative_proposals"] == 9
    assert blind["speculative_proposals"]["incorrect_persisted_applications"] == {"status": "measured", "value": 0}
    assert blind["no_change"]["unexpected_persisted_changes"] == 0

    # Legitimate speculative blind proposal patch remains allowed (not redacted)
    ok_case = next(c for c in summary["cases"] if c["case_id"] == "ok-single-page")
    assert ok_case["scored"]["blind"][0]["actual_patch"][0]["status"] == "allowed"
    assert ok_case["scored"]["blind"][0]["actual_patch"][0]["after"] == 2

    # Partial review coverage
    assert summary["human_review_coverage"]["reviewed_attempts"] == 2
    assert summary["human_review_coverage"]["coverage_status"] == "partial_review"
    adaptive_rm = summary["workflows"]["adaptive"]["review_metrics"]
    assert (adaptive_rm["diagnosis_correct"]["numerator"], adaptive_rm["diagnosis_correct"]["denominator"]) == (2, 2)
    assert (adaptive_rm["citation_support"]["numerator"], adaptive_rm["citation_support"]["denominator"]) == (1, 2)
    assert (adaptive_rm["joint_repair_quality"]["numerator"], adaptive_rm["joint_repair_quality"]["denominator"]) == (1, 1)

    md = out_md.read_text(encoding="utf-8")
    assert "reviewer-a" not in md
    assert "weak cite" not in md
    assert "| `blind` | 6 | 3 | 9 | 0 |" in md


def test_credential_in_blind_speculative_proposal_is_redacted_in_json_and_md(
    tmp_path: Path, synthetic_env: tuple[dict[str, dict[str, Any]], EvaluationSuite],
) -> None:
    bundle, suite = synthetic_env
    data = deepcopy(bundle)
    ckpt = data["development.checkpoint.json"]
    target = next(
        a for a in ckpt["attempts"]
        if a["workflow"] == "blind" and a["category"] == "healthy" and a["investigation"]["proposals"]
    )
    canary = "postgresql://user:BLIND_CRED_CANARY@db.internal/prod"
    target["investigation"]["proposals"][0]["diff"][0]["after"] = canary
    art_dir = tmp_path / "artifacts"
    tce._write_bundle(art_dir, data, suite=suite, rescore_splits=("development",))
    out_json = tmp_path / "out" / "summary.json"
    out_md = tmp_path / "out" / "summary.md"

    res = checker.check_and_write_reports(art_dir, mode="semantic", summary_json=out_json, summary_md=out_md)
    assert res["status"] == "passed"
    json_text = out_json.read_text(encoding="utf-8")
    md_text = out_md.read_text(encoding="utf-8")
    assert "BLIND_CRED_CANARY" not in json_text
    assert "BLIND_CRED_CANARY" not in md_text
    assert "BLIND_CRED_CANARY" not in json.dumps(res)

    summary = json.loads(json_text)
    case_entry = next(c for c in summary["cases"] if c["case_id"] == target["case_id"])
    patch_item = case_entry["scored"]["blind"][0]["actual_patch"][0]
    assert patch_item["after"] is None
    assert patch_item["after_status"] == "redacted"
    assert patch_item["status"] == "redacted"
    # Blind speculative proposal is still counted accurately, not dropped or treated as approved
    assert summary["workflows"]["blind"]["speculative_proposals"]["on_no_change_cases"] == 1
    assert case_entry["scored"]["blind"][0]["verified_resolution"] is None


def test_sensitive_integrity_only_patch_topics_and_nested_checks_are_redacted(
    tmp_path: Path, synthetic_env: tuple[dict[str, dict[str, Any]], EvaluationSuite],
) -> None:
    bundle, suite = synthetic_env
    patch_canary = "CANARY_PATCH_IDENTIFIER_TOKEN"
    path_canary = "/home/alice/private-key.pem"
    topic_canary = "CANARY_EVENT_TOPIC_SECRET"
    nested_canary = "CANARY_NESTED_VER_SECRET"

    # Verify _compact_checks drops arbitrary nested keys and refuses invalid scalar types.
    compact = eval_report._compact_checks({
        "passed": True,
        "completed": True,
        "complete": True,
        "unique": True,
        "record_values": True,
        "event_delivered": True,
        "event_consumed": True,
        "customer_count": 5,
        "expected_customers": 5,
        "http_responses": 5,
        "received_topics": ["customer.updated", topic_canary],
        "extra_secret": nested_canary,
        "nested": {"secret": nested_canary},
    })
    assert compact is not None
    assert compact["received_topics"] == ["customer.updated"]
    assert compact["redacted_topic_count"] == 1
    assert nested_canary not in json.dumps(compact)
    assert topic_canary not in json.dumps(compact)

    bad_compact = eval_report._compact_checks({
        "passed": "LEAK_BOOL_CANARY",
        "customer_count": True,
        "http_responses": -5,
        "received_topics": nested_canary,
    })
    assert bad_compact is not None
    assert bad_compact["passed"] is None
    assert bad_compact["customer_count"] is None
    assert bad_compact["http_responses"] is None
    assert bad_compact["received_topics"] == []
    assert bad_compact["redacted_topic_count"] == 1
    assert "LEAK_BOOL_CANARY" not in json.dumps(bad_compact)
    assert nested_canary not in json.dumps(bad_compact)

    # Run integrity-only export on patch + topic + nested verification.checks mutations.
    data2 = deepcopy(bundle)
    ckpt2 = data2["development.checkpoint.json"]
    fan2 = next(
        a for a in ckpt2["attempts"]
        if a["workflow"] == "adaptive" and a["case_id"] == "evt-missing-update-fanout"
    )
    fan2["investigation"]["proposals"][0]["diff"][0]["after"] = patch_canary
    fan2["investigation"]["proposals"][0]["diff"][0]["before"] = path_canary
    fan2["investigation"]["trials"][0]["candidate"]["received_topics"] = ["customer.updated", topic_canary]
    fan2["review_record"]["verification"]["checks"]["extra_nested"] = {"token": nested_canary}
    fan2["apply"]["checks"]["extra_nested"] = {"token": nested_canary}
    art_dir2 = tmp_path / "artifacts2"
    tce._write_bundle(art_dir2, data2, suite=suite, rescore_splits=("development",))
    out_json = tmp_path / "out" / "integrity.json"
    out_md = tmp_path / "out" / "integrity.md"
    res = checker.check_and_write_reports(art_dir2, mode="integrity", summary_json=out_json, summary_md=out_md)
    assert res["status"] == "passed"
    json_text = out_json.read_text(encoding="utf-8")
    md_text = out_md.read_text(encoding="utf-8")
    for canary in (patch_canary, path_canary, topic_canary, nested_canary):
        assert canary not in json_text
        assert canary not in md_text
        assert canary not in json.dumps(res)
    summary = json.loads(json_text)
    fan_adaptive = summary["examples"]["evt-missing-update-fanout"]["by_workflow"]["adaptive"]
    assert fan_adaptive["actual_patch"][0]["before"] is None
    assert fan_adaptive["actual_patch"][0]["after"] is None
    assert fan_adaptive["actual_patch"][0]["before_status"] == "redacted"
    assert fan_adaptive["actual_patch"][0]["after_status"] == "redacted"
    assert fan_adaptive["candidate_checks"]["received_topics"] == ["customer.updated"]
    assert fan_adaptive["candidate_checks"]["redacted_topic_count"] == 1
    assert "\\<redacted\\>" in md_text
    assert "\\<redacted x1\\>" in md_text


def test_integrity_only_sequence_3_is_never_labeled_verified(
    tmp_path: Path, synthetic_env: tuple[dict[str, dict[str, Any]], EvaluationSuite],
) -> None:
    bundle, suite = synthetic_env
    data = deepcopy(bundle)
    ckpt = data["development.checkpoint.json"]
    fan = next(
        a for a in ckpt["attempts"]
        if a["workflow"] == "adaptive" and a["case_id"] == "evt-missing-update-fanout"
    )
    fan["saved_revision"]["sequence"] = 3
    art_dir = tmp_path / "artifacts"
    tce._write_bundle(art_dir, data, suite=suite, rescore_splits=("development",))
    out_json = tmp_path / "out" / "integrity.json"
    out_md = tmp_path / "out" / "integrity.md"

    result = checker.check_and_write_reports(
        art_dir, mode="integrity", summary_json=out_json, summary_md=out_md,
    )
    assert result["status"] == "passed"
    assert result["semantic_correctness_verified"] is False
    summary = json.loads(out_json.read_text(encoding="utf-8"))
    md = out_md.read_text(encoding="utf-8")

    # Counts distinguish structural matches from semantic verification
    assert summary["counts"]["verification_status"] == "integrity_only_semantic_not_run"
    assert summary["counts"]["total_persisted_verified_repairs"] is None
    assert summary["counts"]["total_structural_verified_resolution_matches"] == 66

    # Workflow, split, category, fanout, and case sections keep semantic metrics not_run
    adaptive_sr = summary["workflows"]["adaptive"]["supported_repairs"]
    assert adaptive_sr["verification_status"] == "semantic_not_run"
    assert adaptive_sr["structural_verified_resolution_matches"] == {"numerator": 18, "denominator": 18, "status": "measured"}
    assert adaptive_sr["persisted_approved_repairs"]["status"] == "not_run"
    assert adaptive_sr["persisted_approved_repairs"]["numerator"] is None
    assert adaptive_sr["correct_candidate_changes"]["status"] == "not_run"
    assert adaptive_sr["post_apply_verification_success"]["status"] == "not_run"
    assert adaptive_sr["passing_trials"]["status"] == "not_run"
    assert adaptive_sr["first_candidate_success"]["status"] == "not_run"
    assert adaptive_sr["incorrect_applications"]["status"] == "not_run"
    assert adaptive_sr["incorrect_applications"]["value"] is None
    assert summary["splits"]["development"]["by_workflow"]["adaptive"]["supported_repairs"]["persisted_approved_repairs"]["status"] == "not_run"
    assert summary["categories"]["supported"]["by_workflow"]["adaptive"]["supported_repairs"]["persisted_approved_repairs"]["status"] == "not_run"

    fanout_adaptive = summary["examples"]["evt-missing-update-fanout"]["by_workflow"]["adaptive"]
    assert fanout_adaptive["saved_sequence"] == 3
    assert fanout_adaptive["structural_verified_resolution"] is True
    assert fanout_adaptive["verified_resolution"] is None
    assert fanout_adaptive["verification_status"] == "semantic_not_run"

    case_adaptive = next(c for c in summary["cases"] if c["case_id"] == "evt-missing-update-fanout")["scored"]["adaptive"][0]
    assert case_adaptive["saved_sequence"] == 3
    assert case_adaptive["structural_verified_resolution"] is True
    assert case_adaptive["verified_resolution"] is None
    assert case_adaptive["post_apply_verification_passed"] is None

    # Markdown never claims verified repairs or "verified (seq 3)"
    assert "verified (seq 3)" not in md
    assert "verified \\(seq 3\\)" not in md
    assert "18/18 verified" not in md
    assert "66 semantically verified" not in md
    assert "structural match \\(seq 3, unverified\\)" in md
    assert "Structural Matches (Unverified)" in md
    assert "Seq (unverified)" in md


def test_distinct_retrieval_configurations_are_not_collapsed(
    synthetic_env: tuple[dict[str, dict[str, Any]], EvaluationSuite],
) -> None:
    bundle, _ = synthetic_env
    reports = {s: EvaluationReport.model_validate(bundle[f"{s}.checkpoint.json"]) for s in tce.SPLITS}
    identical = eval_report._summarize_retrieval_deduplicated(reports)
    assert identical["distinct_configurations"] == 1
    assert identical["configurations"][0]["source_splits"] == ["development", "validation", "held-out"]

    alt_ret = deepcopy(reports["held-out"].retrieval)
    alt_ret["keyword_only"]["hit_at_1_count"] -= 1
    reports["held-out"] = reports["held-out"].model_copy(update={"retrieval": alt_ret})
    distinct = eval_report._summarize_retrieval_deduplicated(reports)
    assert distinct["distinct_configurations"] == 2
    assert distinct["configurations"][0]["source_splits"] == ["development", "validation"]
    assert distinct["configurations"][1]["source_splits"] == ["held-out"]


def test_integrity_and_semantic_failures_propagate_exit_and_withhold_tables(
    tmp_path: Path, synthetic_env: tuple[dict[str, dict[str, Any]], EvaluationSuite],
) -> None:
    bundle, suite = synthetic_env
    # Integrity failure via CLI subprocess
    d1 = deepcopy(bundle)
    d1["development.scored.json"]["summary"]["adaptive"]["all"]["completed"] = 999
    a1 = tmp_path / "int_fail_art"
    tce._write_bundle(a1, d1)
    j1, m1 = tmp_path / "out1" / "failed.json", tmp_path / "out1" / "failed.md"
    proc = subprocess.run(
        [
            sys.executable, str(tce.SCRIPT_PATH),
            "--artifacts-dir", str(a1), "--mode", "semantic",
            "--summary-json", str(j1), "--summary-md", str(m1),
        ],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 1
    s1 = json.loads(j1.read_text(encoding="utf-8"))
    md1 = m1.read_text(encoding="utf-8")
    assert s1["status"] == "failed" and s1["workflows"] is None and s1["cases"] is None
    assert md1.startswith("# Evaluation Summary — FAILED") and "## Workflow Comparison" not in md1

    # Semantic failure (sequence 3)
    d2 = deepcopy(bundle)
    ckpt = d2["development.checkpoint.json"]
    target = next(a for a in ckpt["attempts"] if a["workflow"] == "adaptive" and a["case_id"] == "evt-missing-update-fanout")
    target["saved_revision"]["sequence"] = 3
    a2 = tmp_path / "sem_fail_art"
    tce._write_bundle(a2, d2, suite=suite, rescore_splits=("development",))
    j2, m2 = tmp_path / "out2" / "sem-failed.json", tmp_path / "out2" / "sem-failed.md"
    res2 = checker.check_and_write_reports(a2, mode="semantic", summary_json=j2, summary_md=m2)
    assert res2["status"] == "failed"
    assert res2["integrity_status"] == "passed"
    assert res2["semantic_status"] == "failed"
    s2 = json.loads(j2.read_text(encoding="utf-8"))
    md2 = m2.read_text(encoding="utf-8")
    assert s2["status"] == "failed" and s2["workflows"] is None
    assert any(f["criterion"] == "unexpected_sequence" for f in s2["validation"]["failures"])
    assert md2.startswith("# Evaluation Summary — FAILED") and "## Workflow Comparison" not in md2


def test_sensitive_data_and_markdown_injection_canaries_are_sanitized(
    tmp_path: Path, synthetic_env: tuple[dict[str, dict[str, Any]], EvaluationSuite],
) -> None:
    bundle, suite = synthetic_env
    data = deepcopy(bundle)
    ckpt = data["development.checkpoint.json"]
    att = ckpt["attempts"][0]
    att["investigation"]["summary"] = "CANARY_SECRET <script>alert(1)</script> | fake |"
    prop = att["investigation"]["proposals"][0]
    prop["explanation"] = "postgresql://u:CANARY_PW@db/x\n# FAKE PASS"
    view = att["review_record"]
    view["explanation"] = prop["explanation"]
    recomputed_fp = compute_proposal_fingerprint(
        proposal_ref=prop["proposal_ref"], proposal_revision=prop["proposal_revision"],
        run_ref=prop["run_ref"], integration_ref=prop["integration_ref"],
        authorized_scope=view["authorized_scope"], corpus_snapshot_id=prop["corpus_snapshot_id"],
        baseline_revision=prop["baseline_revision"], fixture_version=prop["fixture_version"],
        candidate_fingerprint=prop["candidate_fingerprint"],
        diff=[AppliedChange.model_validate(item) for item in prop["diff"]],
        evidence_refs=prop["evidence_refs"], explanation=prop["explanation"],
        expected_effect=prop["expected_effect"],
    )
    view["proposal_fingerprint"] = recomputed_fp
    view["approval"]["proposal_fingerprint"] = recomputed_fp
    att["apply"]["proposal_fingerprint"] = recomputed_fp
    ckpt["review_annotations"] = [
        ReviewAnnotation(
            attempt_id=att["attempt_id"], reviewer="CANARY_REVIEWER",
            diagnosis_correct=True, citations_supported=True,
            notes="Bearer CANARY_TOK [evil](https://evil.example) /home/alice/secret.txt",
        ).model_dump(mode="json"),
    ]
    art_dir = tmp_path / "artifacts"
    tce._write_bundle(art_dir, data, suite=suite, rescore_splits=("development",))
    out_json, out_md = tmp_path / "out" / "clean.json", tmp_path / "out" / "clean.md"
    result = checker.check_and_write_reports(art_dir, mode="semantic", summary_json=out_json, summary_md=out_md)
    assert result["status"] == "passed"
    for content in (out_json.read_text(encoding="utf-8"), out_md.read_text(encoding="utf-8")):
        for canary in (
            "CANARY_SECRET", "CANARY_PW", "CANARY_REVIEWER", "CANARY_TOK",
            "FAKE PASS", "<script>", "evil.example", "/home/alice/secret.txt",
            att["attempt_id"], att["integration_ref"], att["investigation"]["context"]["run_ref"],
        ):
            assert canary not in content

    failed_res = {
        "status": "failed", "profile": "stub-matrix", "mode": "semantic",
        "scope": "integrity_and_semantic_correctness", "integrity_status": "failed",
        "semantic_status": "blocked_by_integrity_failure", "semantic_correctness_verified": False,
        "provenance": {
            "git_revision": "postgresql://u:PASS@db/x",
            "model_id": "Bearer BAD_MODEL_TOK",
            "per_run_budgets": {"extra_secret": "BUDGET_CANARY"},
        },
        "failures": [{
            "criterion": "bad|crit`1",
            "file": "/home/bob/secret-file.json",
            "message": "err postgresql://u:PW@h/d Bearer TOK123 /home/bob/key.pem\n# Fake <script>alert(1)</script> | x |",
        }],
    }
    failed_summary = eval_report.build_evaluation_summary(failed_res)
    failed_json = eval_report.render_json_report(failed_summary)
    failed_md = eval_report.render_markdown_report(failed_summary)
    for secret in ("PW@h/d", "TOK123", "/home/bob/key.pem", "/home/bob/secret-file.json", "PASS@db/x", "BAD_MODEL_TOK", "BUDGET_CANARY"):
        assert secret not in failed_json
        assert secret not in failed_md
    assert "\n# Fake" not in failed_md
    assert "<script>" not in failed_md
    assert "\\<script\\>" in failed_md


def test_unsafe_output_paths_parent_child_and_existing_file_preservation(
    tmp_path: Path, synthetic_env: tuple[dict[str, dict[str, Any]], EvaluationSuite],
) -> None:
    bundle, _ = synthetic_env
    art_dir = tmp_path / "artifacts"
    tce._write_bundle(art_dir, bundle)
    before_hashes = _dir_hashes(art_dir)
    safe_json = tmp_path / "safe" / "summary.json"
    safe_md = tmp_path / "safe" / "summary.md"

    # Existing valid output file must remain intact on preflight failure.
    existing_valid = tmp_path / "existing.json"
    existing_valid.write_text('{"keep":"VALID"}\n', encoding="utf-8")

    # Symlinks
    protected = tmp_path / "protected.txt"
    protected.write_text("KEEP_ME", encoding="utf-8")
    symlink_target = tmp_path / "link.json"
    symlink_target.symlink_to(protected)
    symlink_dir = tmp_path / "linkdir"
    symlink_dir.symlink_to(tmp_path / "safe_real")

    # Parent/child conflicts in BOTH orders + existing regular file as directory
    child_under_new_json = tmp_path / "conflict_a.json"
    child_under_new_md = tmp_path / "conflict_b.md"
    bad_cases: list[tuple[Path | None, Path | None]] = [
        (child_under_new_json, child_under_new_json / "summary.md"),
        (child_under_new_md / "summary.json", child_under_new_md),
        (existing_valid, existing_valid / "summary.md"),
        (existing_valid / "child.json", safe_md),
        (existing_valid, art_dir / "summary.md"),
        (art_dir / "summary.json", safe_md),
        (tmp_path / "development.scored.json", safe_md),
        (SUITE_PATH, safe_md),
        (LABELS_PATH, safe_md),
        (symlink_target, safe_md),
        (symlink_dir / "summary.json", safe_md),
        (art_dir, safe_md),
        (safe_json, safe_json),
    ]
    for bad_json, bad_md in bad_cases:
        res = checker.check_and_write_reports(
            art_dir, mode="semantic", summary_json=bad_json, summary_md=bad_md,
        )
        assert res["status"] == "failed"
        assert any(f["criterion"] == "unsafe_output_path" for f in res["failures"])
        assert not safe_json.exists()
        assert not safe_md.exists()
        assert not child_under_new_json.exists()
        assert not child_under_new_md.exists()

    assert existing_valid.read_text(encoding="utf-8") == '{"keep":"VALID"}\n'
    assert protected.read_text(encoding="utf-8") == "KEEP_ME"
    assert _dir_hashes(art_dir) == before_hashes


def test_partial_write_failure_cleans_up_newly_created_file_and_sanitizes_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    orig_write = eval_report._write_text_atomic

    def flaky_write(path: Path, content: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("/home/secret/disk-full")
        orig_write(path, content)

    monkeypatch.setattr(eval_report, "_write_text_atomic", flaky_write)
    j = tmp_path / "out" / "s.json"
    m = tmp_path / "out" / "s.md"
    summary = eval_report.build_evaluation_summary({"status": "failed", "failures": []})
    status_map, errs = eval_report.write_report_outputs(summary, summary_json=j, summary_md=m)
    assert status_map == {"json": "written", "markdown": "failed"}
    assert len(errs) == 1 and errs[0]["criterion"] == "output_write_failed"
    assert "/home/secret" not in json.dumps(errs)
    assert not j.exists()
    assert not m.exists()


def test_rendering_is_byte_deterministic_and_cli_backward_compatible(
    tmp_path: Path, synthetic_env: tuple[dict[str, dict[str, Any]], EvaluationSuite],
) -> None:
    bundle, _ = synthetic_env
    art_dir = tmp_path / "artifacts"
    tce._write_bundle(art_dir, bundle)
    j1, m1 = tmp_path / "r1" / "summary.json", tmp_path / "r1" / "summary.md"
    j2, m2 = tmp_path / "r2" / "summary.json", tmp_path / "r2" / "summary.md"
    assert checker.check_and_write_reports(art_dir, mode="semantic", summary_json=j1, summary_md=m1)["status"] == "passed"
    assert checker.check_and_write_reports(art_dir, mode="semantic", summary_json=j2, summary_md=m2)["status"] == "passed"
    assert j1.read_bytes() == j2.read_bytes()
    assert m1.read_bytes() == m2.read_bytes()

    for mode in ("integrity", "semantic"):
        proc = subprocess.run(
            [sys.executable, str(tce.SCRIPT_PATH), "--artifacts-dir", str(art_dir), "--mode", mode],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        assert proc.returncode == 0
        payload = json.loads(proc.stdout)
        assert "reports" not in payload
        assert payload == checker.check_artifacts(art_dir, mode=mode)
