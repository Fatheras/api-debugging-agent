"""Persist one benchmark matrix with atomic writes and a single local writer."""

from collections.abc import Iterator
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from tempfile import NamedTemporaryFile

from api_debugger.evaluation_scoring import EvidenceRecord, Workflow

ROOT = Path(__file__).resolve().parents[2]


class Cell(EvidenceRecord):
    case_id: str
    workflow: Workflow
    trial: int

    @property
    def key(self) -> tuple[str, Workflow, int]:
        return self.case_id, self.workflow, self.trial


class BenchmarkProgress(EvidenceRecord):
    identity: dict
    cells: list[Cell]
    in_flight: Cell | None = None
    interrupted: tuple[Cell, ...] = ()
    live_blocker: str | None = None


def benchmark_identity() -> dict:
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    paths = sorted((ROOT / "src/api_debugger").rglob("*.py"))
    files = {str(path.relative_to(ROOT)): sha256(path.read_bytes()).hexdigest() for path in paths}
    digest = sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    return {
        "git_revision": revision,
        "python_source_sha256": digest,
        "prompt_source_sha256": files["src/api_debugger/investigation.py"],
        "suite_manifest_sha256": sha256((ROOT / "eval/investigations-v1.json").read_bytes()).hexdigest(),
        "retrieval_labels_sha256": sha256((ROOT / "eval/retrieval-queries.json").read_bytes()).hexdigest(),
    }


@contextmanager
def journal_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        try:
            json.dump(data, stream, sort_keys=True, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(stream.name, path)
        finally:
            Path(stream.name).unlink(missing_ok=True)
