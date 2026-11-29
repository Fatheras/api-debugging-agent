"""Score follow-up live evidence with the original compatible offline cells."""

import argparse
from hashlib import sha256
from pathlib import Path
import subprocess

from pydantic import TypeAdapter

from api_debugger.evaluation_journal import write_json
from api_debugger.evaluation_run import EvaluationReport, attempt_cell, load_report
from api_debugger.evaluation_scoring import ReviewAnnotation, case_version
from api_debugger.evaluation_suite import build_fixture, load_suite

ARCHIVE = Path("eval/phase6-benchmark")
FOLLOW_UP = Path("eval/phase6-follow-up")
VERSIONED_FILES = (
    "eval/investigations-v1.json",
    "src/api_debugger/evaluation_suite.py",
    "src/api_debugger/evaluation_scoring.py",
    "src/api_debugger/investigation_trial.py",
    "src/api_debugger/lab/cases.py",
    "src/api_debugger/lab/customer_api.py",
    "src/api_debugger/lab/customer_client.py",
    "src/api_debugger/lab/event_scenario.py",
    "src/api_debugger/lab/observations.py",
    "src/api_debugger/lab/pagination_scenario.py",
    "src/api_debugger/lab/version_scenario.py",
)


def compatible_version(revision: str) -> dict[str, str]:
    hashes = {}
    for name in VERSIONED_FILES:
        original = subprocess.check_output(["git", "show", f"{revision}:{name}"])
        if Path(name).read_bytes() != original:
            raise ValueError(f"suite, scoring or fixture source changed: {name}")
        hashes[name] = sha256(original).hexdigest()
    return hashes


def combine(
    offline: EvaluationReport, original: EvaluationReport, follow_up: EvaluationReport,
    *, source_paths: dict[str, Path], former_reviews: list[ReviewAnnotation],
) -> EvaluationReport:
    reports = (offline, original, follow_up)
    if any(report.benchmark is None or report.benchmark.in_flight is not None for report in reports):
        raise ValueError("expected three stopped benchmark checkpoints")
    offline_plan, original_plan, follow_up_plan = (report.benchmark for report in reports)
    assert offline_plan is not None and original_plan is not None and follow_up_plan is not None
    for field in ("schema_version", "suite_version", "suite_fingerprint", "corpus_snapshot_id",
                  "model", "trial_count", "apply_enabled"):
        if any(getattr(report, field) != getattr(original, field) for report in reports):
            raise ValueError(f"incompatible checkpoint {field}")
    for plan in (offline_plan, follow_up_plan):
        if plan.cells != original_plan.cells:
            raise ValueError("benchmark plans differ")
        for key in ("suite_manifest_sha256", "retrieval_labels_sha256", "evaluation_database"):
            if plan.identity.get(key) != original_plan.identity[key]:
                raise ValueError(f"benchmark provenance differs: {key}")
    if offline_plan.identity["python_source_sha256"] != original_plan.identity["python_source_sha256"]:
        raise ValueError("the offline source does not match the original scorer and fixtures")
    if original.budgets != follow_up.budgets:
        raise ValueError("the live profiles differ")
    if follow_up_plan.identity["git_revision"] != subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip():
        raise ValueError("checkout differs from the recorded follow-up revision")
    hashes = compatible_version(original_plan.identity["git_revision"])

    suite = load_suite()
    cases = {case.id: case for case in suite.select(split="held-out")}
    versions = {name: case_version(suite, case) for name, case in cases.items()}
    fixtures = {name: build_fixture(suite.fixtures[case.fixture], "lab-demo").fixture_version for name, case in cases.items()}
    for report, plan, allowed, complete in (
        (offline, offline_plan, {"deterministic", "blind"}, True),
        (original, original_plan, {"adaptive", "fixed"}, True),
        (follow_up, follow_up_plan, {"adaptive", "fixed"}, False),
    ):
        keys = [attempt_cell(attempt).key for attempt in report.attempts]
        expected = {cell.key for cell in plan.cells if cell.workflow in allowed}
        if len(set(keys)) != len(keys) or not set(keys) <= expected or (complete and set(keys) != expected):
            raise ValueError("unexpected, duplicated, or missing cell")
        for attempt in report.attempts:
            if versions.get(attempt.case_id) != attempt.case_version or fixtures.get(attempt.case_id) != attempt.fixture_version:
                raise ValueError(f"case or fixture version differs: {attempt.case_id}")

    attempts = [*offline.attempts, *follow_up.attempts]
    if len({attempt.attempt_id for attempt in attempts}) != len(attempts):
        raise ValueError("duplicate attempt ID")
    offline_ids = {attempt.attempt_id for attempt in offline.attempts}
    offline_reviews = {review.attempt_id: review for review in offline.review_annotations}
    offline_reviews.update({review.attempt_id: review for review in former_reviews if review.attempt_id in offline_ids})
    sources = {
        key: {"file": str(source_paths[key]), "sha256": sha256(source_paths[key].read_bytes()).hexdigest(),
              "identity": plan.identity}
        for key, plan in zip(("offline", "original_live", "follow_up_live"),
                             (offline_plan, original_plan, follow_up_plan), strict=True)
    }
    progress = follow_up_plan.model_copy(update={
        "identity": {"sources": sources, "versioned_files_sha256": hashes},
        "interrupted": (*offline_plan.interrupted, *follow_up_plan.interrupted),
    })
    return offline.model_copy(update={
        "attempts": attempts, "benchmark": progress, "budgets": {"offline": offline.budgets, "live": follow_up.budgets},
        "review_annotations": [*offline_reviews.values(), *follow_up.review_annotations],
    })


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    paths = {
        "offline": ARCHIVE / "held-out.json", "original_live": ARCHIVE / "held-out-45000.json",
        "follow_up_live": FOLLOW_UP / "held-out-live.json",
    }
    if args.output.resolve() in {path.resolve() for path in paths.values()}:
        parser.error("output would overwrite a checkpoint")
    reviews = TypeAdapter(list[ReviewAnnotation]).validate_json((ARCHIVE / "review-annotations.json").read_bytes())
    report = combine(*(load_report(path) for path in paths.values()), source_paths=paths, former_reviews=reviews)
    write_json(args.output, report.model_dump(mode="json"))


if __name__ == "__main__":
    main()
