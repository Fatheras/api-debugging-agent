"""Developer commands. Provider calls require explicit --live-probe."""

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
    report, code = run_preflight(args.component, args.mode, live_probe=args.live_probe, probe=args.probe,
                                 check_dependencies=args.check_dependencies)
    print(json.dumps(report, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
