"""Run or resume the settled-budget Vertex cells without replaying recorded attempts."""

import json
from pathlib import Path
import subprocess
import sys

ROOT = Path("eval/phase6-follow-up")
CHECKPOINT = ROOT / "held-out-live.json"


def progress() -> tuple[int, int, str | None]:
    if not CHECKPOINT.exists():
        return 0, 0, None
    data = json.loads(CHECKPOINT.read_bytes())
    journal = data["benchmark"]
    return len(data["attempts"]), len(journal["interrupted"]), journal["live_blocker"]


def main() -> int:
    output = Path(sys.argv[1])
    if output.resolve() == CHECKPOINT.resolve():
        raise ValueError("scored output would overwrite the checkpoint")
    args = [
        sys.executable, "-m", "api_debugger.cli", "eval-run", "--live", "--apply", "--split", "held-out",
        "--trials", "3", "--max-runs", "144", "--workflow", "adaptive", "--workflow", "fixed",
        "--checkpoint", str(CHECKPOINT),
    ]
    while True:
        recorded, interrupted, _ = progress()
        if recorded + interrupted == 72:
            return int(bool(interrupted))
        with output.open("w", encoding="utf-8") as stream:
            result = subprocess.run(args, stdout=stream, check=False)
        after, unknown, blocker = progress()
        if after + unknown == 72:
            return int(bool(unknown))
        # A long input is specific to the recorded cell and consumes no
        # extra provider attempt. Every other stop requires inspection.
        if result.returncode == 0 or after <= recorded or blocker != "input_allowance_exceeded":
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
