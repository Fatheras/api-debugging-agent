"""Developer commands. Billable provider calls require explicit live mode."""

import argparse
import json
import math
from pathlib import Path

from api_debugger.preflight import run_preflight


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="api-debugger")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve-mcp", help="Serve read-only local lab observations over MCP")
    api = commands.add_parser("serve-api", help="Serve the private investigation API")
    api.add_argument("--port", type=int, default=None)
    index = commands.add_parser("docs-index", help="Index and publish the approved local corpus")
    index.add_argument("--manifest", type=Path, default=None)
    investigation = commands.add_parser("investigate", help="Investigate a symptom over local MCP")
    investigation.add_argument("symptom")
    mode = investigation.add_mutually_exclusive_group(required=True)
    mode.add_argument("--demo", action="store_true", help="Use the nonbillable seeded Gemini script")
    mode.add_argument("--live", action="store_true", help="Authorize bounded billable Gemini requests")
    investigation.add_argument(
        "--save-review", action="store_true",
        help="Persist a candidate_ready_for_review proposal to PostgreSQL for operator review",
    )
    commands.add_parser("eval-validate", help="Validate the versioned evaluation suite without starting services")
    smoke = commands.add_parser("eval-smoke", help="Compare paired investigations on the local lab")
    smoke_mode = smoke.add_mutually_exclusive_group(required=True)
    smoke_mode.add_argument("--stub", action="store_true", help="Use the nonbillable scripted Gemini transport")
    smoke_mode.add_argument("--live", action="store_true", help="Authorize bounded billable Gemini requests")
    smoke.add_argument("--max-runs", type=int, help="Total run cap, required for live mode")
    selection = smoke.add_mutually_exclusive_group()
    selection.add_argument("--case", action="append", help="Run this suite case ID (repeat for multiple cases)")
    selection.add_argument("--split", choices=("development", "validation", "held-out"), help="Run an explicit suite split")
    evaluation = commands.add_parser("eval-run", help="Run the scoped investigation and retrieval comparisons")
    eval_mode = evaluation.add_mutually_exclusive_group(required=True)
    eval_mode.add_argument("--stub", action="store_true")
    eval_mode.add_argument("--live", action="store_true", help="Authorize bounded billable Gemini requests")
    eval_selection = evaluation.add_mutually_exclusive_group(required=True)
    eval_selection.add_argument("--case", action="append", help="Run this suite case ID (repeat for multiple cases)")
    eval_selection.add_argument("--split", choices=("development", "validation", "held-out"))
    evaluation.add_argument("--trials", type=int, choices=(1, 2, 3), default=1, help="Independent repeats per workflow")
    evaluation.add_argument("--max-runs", type=int, required=True, help="Total cap across all four workflows")
    evaluation.add_argument("--apply", action="store_true", help="Apply eligible candidates only in EVAL_DATABASE_URL")
    evaluation.add_argument(
        "--workflow", action="append", choices=("adaptive", "fixed", "deterministic", "blind"),
        help="Run only this workflow in the planned matrix (repeat for more)",
    )
    evaluation.add_argument("--checkpoint", type=Path, help="Save each matrix cell and resume from this JSON file")
    score = commands.add_parser("eval-score", help="Recompute scores from saved evidence and optional human reviews")
    score.add_argument("--report", type=Path, required=True)
    score.add_argument("--reviews", type=Path)
    score.add_argument("--review-packet", type=Path, help="Write evidence and annotation drafts for unreviewed attempts")
    score.add_argument(
        "--progression", action="store_true",
        help="Emit reproducible progression counts and backend attribution summary instead of legacy score output",
    )
    migrate = commands.add_parser("db-migrate", help="Apply PostgreSQL migrations using OPERATOR_DATABASE_URL")
    migrate.add_argument("--include-corpus", action="store_true", help="Also ensure the pgvector corpus migration")
    seed = commands.add_parser("seed-integration", help="Seed a lab integration using OPERATOR_DATABASE_URL")
    seed.add_argument("--integration", choices=("lab-demo", "lab-secondary"), default="lab-demo")
    seed.add_argument("--fixture", choices=("events", "pagination", "version"), default="events")
    seed.add_argument("--scope", default="primary")
    seed.add_argument("--expected-event", choices=("customer.created", "customer.updated"), default=None)
    seed.add_argument("--required-version", choices=("v1", "v2"), default=None)
    seed.add_argument("--reset", action="store_true")
    review = commands.add_parser("review", help="View, approve/reject, and apply tested configuration proposals")
    review_sub = review.add_subparsers(dest="review_command", required=True)
    review_submit = review_sub.add_parser("submit", help="Persist a Phase 4 candidate_ready_for_review report")
    review_submit.add_argument("--report", required=True, help="JSON report file path, or '-' for stdin")
    review_list = review_sub.add_parser("list", help="List persisted proposals within the operator's scope")
    review_list.add_argument("--status", default=None)
    review_list.add_argument("--limit", type=int, default=20)
    review_show = review_sub.add_parser("show", help="Inspect a stored proposal diff, evidence, and status")
    review_show.add_argument("--proposal-ref", required=True)
    review_show.add_argument("--proposal-revision", type=int, default=1)
    review_approve = review_sub.add_parser("approve", help="Record operator approval for a proposal revision")
    review_approve.add_argument("--proposal-ref", required=True)
    review_approve.add_argument("--proposal-revision", type=int, default=1)
    review_approve.add_argument("--reason", default=None)
    review_reject = review_sub.add_parser("reject", help="Reject a proposal revision, preserving diagnosis")
    review_reject.add_argument("--proposal-ref", required=True)
    review_reject.add_argument("--proposal-revision", type=int, default=1)
    review_reject.add_argument("--reason", default=None)
    review_apply = review_sub.add_parser("apply", help="Apply an approved proposal and verify the saved config")
    review_apply.add_argument("--proposal-ref", required=True)
    review_apply.add_argument("--proposal-revision", type=int, default=1)
    review_apply.add_argument("--operation-id", default=None)
    review_apply.add_argument("--integration", default=None)
    review_apply.add_argument("--baseline-revision", default=None)
    review_apply.add_argument("--candidate-fingerprint", default=None)
    runs = commands.add_parser("runs", help="Manage queued local investigations")
    run_sub = runs.add_subparsers(dest="run_command", required=True)
    enqueue = run_sub.add_parser("enqueue", help="Queue a seeded webhook investigation")
    enqueue.add_argument("--demo", action="store_true", required=True, help="Use the nonbillable Gemini stub")
    enqueue.add_argument("symptom")
    status = run_sub.add_parser("status", help="Show a run, its wait state, and job history")
    status.add_argument("--run-ref", required=True)
    reply = run_sub.add_parser("reply", help="Answer the current event clarification")
    reply.add_argument("--run-ref", required=True)
    reply.add_argument("--question-id", required=True)
    reply.add_argument("--event", required=True, choices=("customer.created", "customer.updated"))
    recover = run_sub.add_parser("recover", help="Requeue the exact claim after confirming its worker exited")
    recover.add_argument("--run-ref", required=True)
    recover.add_argument("--claim-id", required=True)
    recover.add_argument("--confirm-stopped", action="store_true", help="Attest that the claimed worker process exited")
    export_cmd = run_sub.add_parser("export", help="Publish or retry sanitized GCS exports from saved reports")
    export_target = export_cmd.add_mutually_exclusive_group(required=True)
    export_target.add_argument("--run-ref", help="Completed run reference to export")
    export_target.add_argument("--pending", action="store_true", help="Retry all unexported/failed completed runs in scope")
    run_sub.add_parser("work-once", help="Claim and execute at most one local investigation job")
    worker = commands.add_parser("worker", help="Poll for local investigation jobs and stop cleanly between jobs")
    worker.add_argument("--poll-interval", type=float, default=0.5)
    preflight = commands.add_parser("preflight")
    preflight.add_argument("--component", choices=("lab", "worker"), required=True)
    preflight.add_argument("--mode", choices=("deterministic", "live"), required=True)
    preflight.add_argument("--live-probe", action="store_true")
    preflight.add_argument("--check-dependencies", action="store_true")
    preflight.add_argument("--probe", choices=("round-trip", "structured-output", "checkpoint-restart"))
    args = parser.parse_args(argv)
    if args.command == "serve-api":
        from api_debugger.console_api import serve_local_api

        if args.port is not None and not 1 <= args.port <= 65535:
            api.error("--port must be between 1 and 65535")
        return serve_local_api(args.port)
    if args.command == "serve-mcp":
        from api_debugger.mcp_server import serve_local_mcp

        return serve_local_mcp()
    if args.command == "docs-index":
        from api_debugger.corpus_index import run_docs_index

        return run_docs_index(args.manifest)
    if args.command == "investigate":
        from api_debugger.investigation_cli import run_investigation_cli

        return run_investigation_cli(args.symptom, demo=args.demo, save_review=args.save_review)
    if args.command == "eval-validate":
        from api_debugger.phase4_smoke import validate_suite_cli

        return validate_suite_cli()
    if args.command == "eval-smoke":
        from api_debugger.phase4_smoke import run_smoke_cli

        return run_smoke_cli(live=args.live, max_runs=args.max_runs, case_ids=args.case, split=args.split)
    if args.command == "eval-run":
        from api_debugger.evaluation_run import run_evaluation_cli

        return run_evaluation_cli(
            live=args.live, apply=args.apply, ids=args.case, split=args.split, trials=args.trials, max_runs=args.max_runs,
            workflows=args.workflow, checkpoint=args.checkpoint,
        )
    if args.command == "eval-score":
        from api_debugger.evaluation_run import score_evaluation_cli

        return score_evaluation_cli(
            args.report, args.reviews, packet_path=args.review_packet,
            include_progression=args.progression,
        )
    if args.command == "db-migrate":
        from api_debugger.review_cli import run_db_migrate_cli

        return run_db_migrate_cli(include_corpus=args.include_corpus)
    if args.command == "seed-integration":
        from api_debugger.review_cli import run_seed_integration_cli

        return run_seed_integration_cli(
            args.integration, args.fixture, scope=args.scope,
            expected_event=args.expected_event, required_version=args.required_version, reset=args.reset,
        )
    if args.command == "runs":
        from api_debugger.review_cli import run_queue_cli

        return run_queue_cli(args)
    if args.command == "worker":
        from api_debugger.review_cli import run_worker_cli

        if not math.isfinite(args.poll_interval) or not 0.05 <= args.poll_interval <= 60.0:
            worker.error("--poll-interval must be finite and between 0.05 and 60 seconds")
        return run_worker_cli(poll_interval=args.poll_interval)
    if args.command == "review":
        from api_debugger.review_cli import (
            run_review_apply_cli, run_review_decision_cli, run_review_list_cli,
            run_review_show_cli, run_review_submit_cli,
        )

        if args.review_command == "submit":
            return run_review_submit_cli(args.report)
        if args.review_command == "list":
            return run_review_list_cli(status=args.status, limit=args.limit)
        if args.review_command == "show":
            return run_review_show_cli(args.proposal_ref, proposal_revision=args.proposal_revision)
        if args.review_command == "approve":
            return run_review_decision_cli(
                args.proposal_ref, "approved", proposal_revision=args.proposal_revision, reason=args.reason,
            )
        if args.review_command == "reject":
            return run_review_decision_cli(
                args.proposal_ref, "rejected", proposal_revision=args.proposal_revision, reason=args.reason,
            )
        return run_review_apply_cli(
            args.proposal_ref, proposal_revision=args.proposal_revision,
            operation_id=args.operation_id, integration_ref=args.integration,
            expected_baseline_revision=args.baseline_revision,
            expected_candidate_fingerprint=args.candidate_fingerprint,
        )
    report, code = run_preflight(args.component, args.mode, live_probe=args.live_probe, probe=args.probe,
                                 check_dependencies=args.check_dependencies)
    print(json.dumps(report, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
