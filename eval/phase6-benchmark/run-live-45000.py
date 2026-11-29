"""Continue live cells after a recorded per-cell input refusal."""

import json
from pathlib import Path
import subprocess
import sys

ROOT = Path("eval/phase6-benchmark")
CHECKPOINT = ROOT / "held-out-45000.json"


def count() -> int:
    return len(json.loads(CHECKPOINT.read_bytes())["attempts"]) if CHECKPOINT.exists() else 0


def main() -> int:
    arguments = [
        sys.executable, str(ROOT / "measure-input.py"), str(ROOT / "held-out-45000-guards.jsonl"),
        "eval-run", "--live", "--apply", "--split", "held-out", "--trials", "3", "--max-runs", "144",
        "--workflow", "adaptive", "--workflow", "fixed", "--checkpoint", str(CHECKPOINT),
    ]
    output = Path(sys.argv[1])
    if output.resolve() == CHECKPOINT.resolve():
        raise ValueError("scored output would overwrite the checkpoint")
    while count() < 72:
        before = count()
        with output.open("w", encoding="utf-8") as stream:
            result = subprocess.run(arguments, stdout=stream, check=False)
        if result.returncode == 0:
            return 0
        if count() <= before:
            return result.returncode
        progress = json.loads(CHECKPOINT.read_bytes())["benchmark"]
        # Resume only after a recorded request-size failure. Quota, credentials,
        # infrastructure and interrupted dispatches retain the runner's stop.
        if progress["live_blocker"] != "input_allowance_exceeded":
            return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
