"""Assemble a scorer input without modifying either source checkpoint."""

import argparse
from hashlib import sha256
from pathlib import Path

from api_debugger.evaluation_journal import write_json
from api_debugger.evaluation_run import EvaluationReport, attempt_cell, load_report


def combine(offline: EvaluationReport, live: EvaluationReport, sources: dict) -> EvaluationReport:
    left, right = offline.benchmark, live.benchmark
    if left is None or right is None or left.in_flight or right.in_flight:
        raise ValueError("both checkpoints must have stopped")
    fields = ("suite_version", "suite_fingerprint", "corpus_snapshot_id", "model", "trial_count", "apply_enabled")
    if any(getattr(offline, field) != getattr(live, field) for field in fields) or left.cells != right.cells:
        raise ValueError("benchmark plan or model mismatch")
    for key in ("prompt_source_sha256", "python_source_sha256", "suite_manifest_sha256",
                "retrieval_labels_sha256", "evaluation_database"):
        if key not in left.identity or left.identity[key] != right.identity.get(key):
            raise ValueError(f"checkpoint provenance mismatch for {key}")

    caps = {"input_token_allowance", "tokens"}
    if {k: v for k, v in offline.budgets.items() if k not in caps} != {
        k: v for k, v in live.budgets.items() if k not in caps
    }:
        raise ValueError("unexpected difference in the budget profiles")
    for report, progress, workflows in (
        (offline, left, {"deterministic", "blind"}), (live, right, {"adaptive", "fixed"}),
    ):
        cells = [attempt_cell(attempt) for attempt in report.attempts] + list(progress.interrupted)
        keys = {cell.key for cell in cells}
        if (len(keys) != len(cells) or not keys <= {cell.key for cell in progress.cells}
                or any(cell.workflow not in workflows for cell in cells)):
            raise ValueError("duplicate, unplanned, or misattributed cell")
    attempts = [*offline.attempts, *live.attempts]
    if len({attempt.attempt_id for attempt in attempts}) != len(attempts):
        raise ValueError("duplicate attempt ID")

    budget_profiles = {"offline": offline.budgets, "live": live.budgets}
    progress = right.model_copy(update={
        "identity": {
            "sources": {
                "offline": {**sources["offline"], "identity": left.identity, "workflows": ["deterministic", "blind"]},
                "live": {**sources["live"], "identity": right.identity, "workflows": ["adaptive", "fixed"]},
            },
        },
        "interrupted": (*left.interrupted, *right.interrupted),
    })
    return offline.model_copy(update={
        "attempts": attempts, "budgets": budget_profiles, "benchmark": progress,
        "review_annotations": [*offline.review_annotations, *live.review_annotations],
    })


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("offline", type=Path)
    parser.add_argument("live", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    paths = {"offline": args.offline, "live": args.live}
    if args.output.resolve() in {path.resolve() for path in paths.values()}:
        parser.error("output would overwrite a source checkpoint")
    sources = {key: {"path": str(path), "sha256": sha256(path.read_bytes()).hexdigest()} for key, path in paths.items()}
    result = combine(load_report(args.offline), load_report(args.live), sources)
    write_json(args.output, result.model_dump(mode="json"))


if __name__ == "__main__":
    main()
