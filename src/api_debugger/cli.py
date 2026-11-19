"""Developer commands. Billable provider calls require explicit live mode."""

import argparse
import json
from pathlib import Path

from api_debugger.preflight import run_preflight


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="api-debugger")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve-mcp", help="Serve read-only local lab observations over MCP")
    index = commands.add_parser("docs-index", help="Index and publish the approved local corpus")
    index.add_argument("--manifest", type=Path, required=True)
    investigation = commands.add_parser("investigate", help="Investigate a symptom over local MCP")
    investigation.add_argument("symptom")
    mode = investigation.add_mutually_exclusive_group(required=True)
    mode.add_argument("--demo", action="store_true", help="Use the nonbillable seeded Gemini script")
    mode.add_argument("--live", action="store_true", help="Authorize bounded billable Gemini requests")
    smoke = commands.add_parser("eval-smoke", help="Compare paired Phase 4 investigations on the local lab")
    smoke_mode = smoke.add_mutually_exclusive_group(required=True)
    smoke_mode.add_argument("--stub", action="store_true", help="Use the nonbillable scripted Gemini transport")
    smoke_mode.add_argument("--live", action="store_true", help="Authorize bounded billable Gemini requests")
    smoke.add_argument("--max-runs", type=int, help="Total run cap, required for live mode")
    preflight = commands.add_parser("preflight")
    preflight.add_argument("--component", choices=("lab", "worker"), required=True)
    preflight.add_argument("--mode", choices=("deterministic", "live"), required=True)
    preflight.add_argument("--live-probe", action="store_true")
    preflight.add_argument("--check-dependencies", action="store_true")
    preflight.add_argument("--probe", choices=("round-trip", "structured-output", "checkpoint-restart"))
    args = parser.parse_args(argv)
    if args.command == "serve-mcp":
        from api_debugger.mcp_server import serve_local_mcp

        return serve_local_mcp()
    if args.command == "docs-index":
        from api_debugger.corpus_index import run_docs_index

        return run_docs_index(args.manifest)
    if args.command == "investigate":
        from api_debugger.investigation_cli import run_investigation_cli

        return run_investigation_cli(args.symptom, demo=args.demo)
    if args.command == "eval-smoke":
        from api_debugger.phase4_smoke import run_smoke_cli

        return run_smoke_cli(live=args.live, max_runs=args.max_runs)
    report, code = run_preflight(args.component, args.mode, live_probe=args.live_probe, probe=args.probe,
                                 check_dependencies=args.check_dependencies)
    print(json.dumps(report, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
