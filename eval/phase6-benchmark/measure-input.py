"""Run the existing CLI and record numeric pre-send refusals without request content."""

from collections.abc import Callable
import json
from pathlib import Path
import sys

from api_debugger.cli import main
from api_debugger.live_probe import LocalAttemptLimits, ProbeFailure


def measured_reservation(output: Path) -> Callable:
    reserve = LocalAttemptLimits.reserve_model

    def measure(limits, contents):
        try:
            reserve(limits, contents)
        except ProbeFailure as error:
            if error.args in (("input_allowance_exceeded",), ("probe_budget_exhausted",)):
                estimate = len(json.dumps([item.model_dump(mode="json") for item in contents]).encode())
                with output.open("a", encoding="utf-8") as stream:
                    print(json.dumps({
                        "reason": error.args[0],
                        "estimated_input_bytes": estimate,
                        "input_allowance": limits.settings.probe_input_token_allowance,
                        "dispatched_model_attempts": limits.model_requests,
                        "tokens_reserved": limits.tokens,
                        "max_run_tokens": limits.settings.max_run_tokens,
                        "output_token_allowance": limits.settings.max_model_output_tokens,
                        "cost_reserved_usd": str(limits.cost),
                        "max_estimated_run_cost_usd": str(limits.settings.max_estimated_run_cost),
                    }, sort_keys=True), file=stream)
            raise

    return measure


if __name__ == "__main__":
    LocalAttemptLimits.reserve_model = measured_reservation(Path(sys.argv[1]))
    raise SystemExit(main(sys.argv[2:]))
