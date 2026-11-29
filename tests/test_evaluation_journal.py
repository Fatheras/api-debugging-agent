"""Offline matrix recovery and provider blocker coverage."""

import asyncio
from types import SimpleNamespace

import pytest

from api_debugger.evaluation_journal import BenchmarkProgress, Cell, write_json
from api_debugger.evaluation_run import execute_matrix, load_report, new_report, resume_report, score_report
from api_debugger.evaluation_scoring import WORKFLOWS, Attempt, case_version
from api_debugger.evaluation_suite import load_suite
from api_debugger.investigation_cli import demo_settings

pytestmark = pytest.mark.offline


def test_resume_keeps_finished_and_unknown_cells_and_stops_on_live_blocker(tmp_path, monkeypatch):
    suite = load_suite()
    case, = suite.select(ids=["pg-first-batch"])
    corpus = SimpleNamespace(snapshot_id="0" * 64)
    settings = demo_settings()
    cells = [Cell(case_id=case.id, workflow=workflow, trial=trial)
             for workflow in WORKFLOWS for trial in (1, 2)]
    progress = BenchmarkProgress(identity={"lock": "original"}, cells=cells)
    original = new_report(suite, corpus, settings, live=True, apply=False, max_runs=8, trials=2, progress=progress)
    state_path = tmp_path / "checkpoint.json"

    def make_attempt(workflow, trial, *, error=None):
        return Attempt(
            attempt_id=f"{workflow}-{trial}", case_id=case.id, workflow=workflow, trial=trial,
            case_version=case_version(suite, case), fixture_version="fixture", split=case.split,
            category=case.category, integration_ref=f"eval-{workflow}-{trial}",
            state="failed" if error else "completed", error=error,
        )

    attempts = [make_attempt("adaptive", 1)]
    write_json(state_path, original.model_copy(update={
        "attempts": attempts, "benchmark": progress.model_copy(update={"in_flight": cells[1]}),
    }).model_dump(mode="json"))
    resumed = resume_report(state_path, original)
    assert resumed.benchmark.interrupted == (cells[1],)
    dispatched = []

    async def execute(_suite, _case, workflow, trial, *_args, live, **_kwargs):
        current = load_report(state_path)
        assert current.benchmark.in_flight == Cell(case_id=case.id, workflow=workflow, trial=trial)
        dispatched.append((workflow, trial, live))
        return make_attempt(workflow, trial, error="provider_http_429" if workflow == "fixed" else None)

    monkeypatch.setattr("api_debugger.evaluation_run.execute_attempt", execute)
    result = asyncio.run(execute_matrix(
        suite, resumed, cells, corpus, settings, workflows=WORKFLOWS,
        live=True, database_url=None, checkpoint=state_path,
    ))
    assert dispatched == [("fixed", 1, True), ("deterministic", 1, False), ("deterministic", 2, False),
                          ("blind", 1, False), ("blind", 2, False)]
    assert load_report(state_path) == result
    assert score_report(suite, result)["coverage"] == {
        "planned": 8, "recorded": 6, "interrupted": 1, "in_flight": False,
        "missing": [cells[3].model_dump()], "live_blocker": "provider_http_429",
    }
    with pytest.raises(ValueError, match="source changed"):
        resume_report(state_path, original.model_copy(update={"budgets": {"max_runs": 9}}))
