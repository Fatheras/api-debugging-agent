"""Developer commands. Live mode validates configuration only."""

import argparse
import json

from api_debugger.preflight import run_preflight


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="api-debugger")
    commands = parser.add_subparsers(dest="command", required=True)
    preflight = commands.add_parser("preflight")
    preflight.add_argument("--component", choices=("lab", "worker"), required=True)
    preflight.add_argument("--mode", choices=("deterministic", "live"), required=True)
    args = parser.parse_args(argv)
    report, code = run_preflight(args.component, args.mode)
    print(json.dumps(report, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
