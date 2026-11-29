"""End-to-end scoring with the Gemini stub and disposable local PostgreSQL rows."""

import json

import httpx
import psycopg
from pydantic import SecretStr
import pytest

from api_debugger.cli import main
from api_debugger.config import OperatorAuthSettings
from api_debugger.durable_execution import get_proposal_for_review
from api_debugger.evaluation_run import EvaluationReport
from api_debugger.evaluation_scoring import score_attempt
from api_debugger.evaluation_suite import load_suite
from api_debugger.execution_database import ExecutionError, seed_integration
from api_debugger.phase4_smoke import SmokeTransport
from test_durable_execution import PRIMARY_OP_TOKEN, _setup_execution_db

pytestmark = pytest.mark.integration


def test_scoped_verified_comparison(checkpoint_database, monkeypatch, capsys, tmp_path):
    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    url = SecretStr(checkpoint_database)
    original = seed_integration(url, "lab-demo", "pagination")
    monkeypatch.setenv("CORPUS_READ_DATABASE_URL", checkpoint_database)
    monkeypatch.setenv("CORPUS_SNAPSHOT_ID", snapshot)
    monkeypatch.setenv("EVAL_DATABASE_URL", checkpoint_database)
    script = SmokeTransport.__call__

    def with_usage(self, request):
        payload = script(self, request).json()
        payload["usageMetadata"] = {
            "promptTokenCount": 30, "candidatesTokenCount": 5, "thoughtsTokenCount": 2, "totalTokenCount": 37,
        }
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(SmokeTransport, "__call__", with_usage)
    # This fixture already has the pinned offline embedding cache and local PostgreSQL.
    command = [
        "eval-run", "--stub", "--apply", "--case", "pg-first-batch",
        "--case", "amb-event-wrong-kind", "--trials", "1", "--max-runs", "8",
    ]
    assert main(command) == 0
    raw = json.loads(capsys.readouterr().out)
    path = tmp_path / "phase6-comparison.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    report = EvaluationReport.model_validate({k: v for k, v in raw.items() if k not in ("summary", "per_attempt")})
    assert report.corpus_snapshot_id == snapshot
    assert report.suite_version == "investigations-v1"
    assert len(report.attempts) == len({attempt.integration_ref for attempt in report.attempts}) == 8
    rows = {(attempt.case_id, attempt.workflow): attempt for attempt in report.attempts}
    for workflow in ("adaptive", "fixed", "deterministic", "blind"):
        repair = rows["pg-first-batch", workflow]
        ambiguous = rows["amb-event-wrong-kind", workflow]
        registered = raw["summary"][workflow]
        assert registered["all"]["unreviewed"] == 2
        supported = registered["by_category"]["supported"]["metrics"]
        assert supported["verified_resolution"] == {"numerator": int(workflow != "blind"), "denominator": 1}
        assert supported["candidate_trial_success"] == supported["verified_resolution"]
        assert supported["first_candidate_success"] == supported["verified_resolution"]
        assert supported["joint_repair_quality"] == {"numerator": 0, "denominator": 0}
        assert registered["all"]["metrics"]["false_resolution"] == {"numerator": 0, "denominator": 2}
        assert registered["by_category"]["ambiguous"]["metrics"]["clarification_or_escalation"] == {
            "numerator": 1, "denominator": 1,
        }
        assert ambiguous.investigation.status == "clarification_required"
        assert not ambiguous.investigation.proposals and not ambiguous.investigation.trials
        assert ambiguous.apply_state == "skipped" and ambiguous.apply_reason == "no_eligible_candidate"
        assert ambiguous.saved_revision.sequence == 1
        assert repair.investigation.counters.trial_attempts == report.budgets["trials"]
        if workflow != "blind":
            assert repair.apply.status == "resolved_verified" and repair.saved_revision.sequence == 2
            assert repair.review_record.verification.checks["healthy_regression"]["passed"]
        else:
            assert repair.investigation.trials[0].outcome == "failed" and repair.saved_revision.sequence == 1

    adaptive = rows["pg-first-batch", "adaptive"]
    usage = adaptive.investigation.counters.provider_usage
    turns = adaptive.investigation.counters.model_attempts
    assert usage == {
        "responses": turns, "prompt_token_count": 30 * turns, "candidates_token_count": 5 * turns,
        "thoughts_token_count": 2 * turns, "total_token_count": 37 * turns,
    }
    case, = load_suite().select(ids=["pg-first-batch"])
    trial_only = adaptive.model_copy(update={"apply": None, "review_record": None, "saved_revision": None})
    scores = score_attempt(trial_only, case, None)
    assert scores["candidate_trial_success"] and not scores["verified_resolution"]
    assert not scores["false_resolution"]
    wrong_revision = adaptive.model_copy(update={
        "saved_revision": adaptive.saved_revision.model_copy(update={"revision": "0" * 64}),
    })
    scores = score_attempt(wrong_revision, case, None)
    assert not scores["verified_resolution"] and scores["false_resolution"]
    no_regression = adaptive.review_record.verification.model_copy(update={
        "checks": adaptive.review_record.verification.checks | {"healthy_regression": None},
    })
    broken = adaptive.model_copy(update={
        "review_record": adaptive.review_record.model_copy(update={"verification": no_regression}),
    })
    assert not score_attempt(broken, case, None)["verified_resolution"]
    other_scope = rows["pg-first-batch", "fixed"].integration_ref
    with pytest.raises(ExecutionError, match="NOT_AUTHORIZED"):
        get_proposal_for_review(
            adaptive.apply.proposal_ref, credential=SecretStr(PRIMARY_OP_TOKEN),
            settings=OperatorAuthSettings(
                database_url=url, app_operator_credential=SecretStr(PRIMARY_OP_TOKEN), app_operator_scopes=(other_scope,),
            ),
        )
    with psycopg.connect(checkpoint_database) as conn:
        assert conn.execute(
            "SELECT config_revision FROM app.integrations WHERE integration_ref='lab-demo'",
        ).fetchone() == (original["config_revision"],)
        assert conn.execute("SELECT count(*) FROM app.verification_results WHERE passed").fetchone() == (3,)
        assert conn.execute(
            "SELECT count(*) FROM app.integrations WHERE integration_ref LIKE 'eval-%%' AND config_seq=2",
        ).fetchone() == (3,)

    assert raw["retrieval"]["snapshot_id"] == snapshot and raw["retrieval"]["limit"] == 5
    hybrid, keyword = (raw["retrieval"][method] for method in ("hybrid", "keyword_only"))
    assert len(hybrid["queries"]) == len(keyword["queries"])
    assert [query["id"] for query in hybrid["queries"]] == [query["id"] for query in keyword["queries"]]
    assert all(len(query["returned_chunk_ids"]) <= 5 for query in hybrid["queries"] + keyword["queries"])

    # Fixture annotation exercises the scoring path without claiming a human review.
    annotations = tmp_path / "example-reviews.json"
    annotations.write_text(json.dumps([{
        "attempt_id": adaptive.attempt_id, "reviewer": "test-fixture", "diagnosis_correct": True,
        "citations_supported": False,
    }]), encoding="utf-8")
    assert main(["eval-score", "--report", str(path), "--reviews", str(annotations)]) == 0
    scored = json.loads(capsys.readouterr().out)
    summary = scored["summary"]["adaptive"]["all"]
    assert summary["reviewed"] == 1 and summary["unreviewed"] == 1
    assert summary["metrics"]["diagnosis_correct"] == {"numerator": 1, "denominator": 1}
    assert summary["metrics"]["joint_repair_quality"] == {"numerator": 0, "denominator": 1}
