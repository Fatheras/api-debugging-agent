"""Paired CLI evaluation against PostgreSQL and the real local MCP and lab transports."""

from copy import deepcopy
import json
from pathlib import Path

import httpx
import psycopg
from pydantic import SecretStr
import pytest

from api_debugger.cli import main
from api_debugger.config import CorpusIndexSettings
from api_debugger.corpus_index import index_corpus
from api_debugger.investigation import InvestigationReport
from api_debugger.phase4_smoke import CASES, SmokeTransport, grade, wire_observations


@pytest.mark.integration
def test_smoke_cli_pairs_evidence_and_grades(checkpoint_database, monkeypatch, capsys):
    with psycopg.connect(checkpoint_database, autocommit=True) as connection:
        connection.execute("CREATE EXTENSION vector WITH SCHEMA app")
        connection.execute(Path("deploy/postgres/002-corpus.sql").read_text())
    snapshot = index_corpus(Path("knowledge/manifest.yaml"), CorpusIndexSettings(
        corpus_database_url=SecretStr(checkpoint_database),
    ))["snapshot_id"]
    monkeypatch.setenv("CORPUS_READ_DATABASE_URL", checkpoint_database)
    monkeypatch.setenv("CORPUS_SNAPSHOT_ID", snapshot)

    scripted = SmokeTransport.__call__
    diagnostic_turns = []

    def transport(self, request):
        body = json.loads(request.content)
        observed = wire_observations(body["contents"])
        if self.public == CASES[1].public and "get_request_details" in observed and "search_docs" not in observed:
            diagnostic_turns.append(body)
        return scripted(self, request)

    monkeypatch.setattr(SmokeTransport, "__call__", transport)
    assert main(["eval-smoke", "--stub", "--max-runs", "6"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "passed" and result["live_agent_behavior"] == "not_run"
    assert result["corpus_snapshot_id"] == snapshot
    cases = {(run["case"], run["workflow"]): run for run in result["runs"]}
    assert len(cases) == 6
    for case in CASES:
        adaptive = cases[case.name, "adaptive"]
        fixed = cases[case.name, "fixed"]
        left, right = [run["investigation"] for run in (adaptive, fixed)]
        assert adaptive["symptom"] == fixed["symptom"] == case.public.symptom
        for field in ("corpus_snapshot_id", "baseline_revision", "required_api_version", "model_id"):
            assert left["context"][field] == right["context"][field]
        assert left["context"]["run_ref"] != right["context"]["run_ref"]
        assert adaptive["fixture_setup_http_requests"] == fixed["fixture_setup_http_requests"]
        assert adaptive["elapsed_seconds"] > 0 and fixed["elapsed_seconds"] > 0
        assert [r["tool"] for r in right["evidence_received"]] == [
            "get_integration_context",
            "inspect_event_delivery" if case.fixture == "events" else "get_request_details",
            "search_docs",
        ]
        assert all(r["first_model_attempt"] == 1 for r in right["evidence_received"])
        assert right["counters"]["mcp_attempts"] == 3

        if case.fixture == "events":
            for run in (adaptive, fixed):
                report = run["investigation"]
                assert report["status"] == "clarification_required"
                assert report["clarification"]["missing_fact"] == "Intended customer event topic"
                assert report["proposals"] == report["trials"] == []
                assert report["counters"]["trial_attempts"] == 0
            assert left["counters"]["mcp_attempts"] == 0
            continue

        for run in (adaptive, fixed):
            report = run["investigation"]
            assert run["grade"]["joint_repair_quality"]
            assert report["status"] == "candidate_ready_for_review"
            assert report["counters"]["trial_http_attempts"] == 6
            trial, = report["trials"]
            assert trial["outcome"] == "passed" and trial["reproduced"]
            assert trial["candidate"]["record_values"] and trial["healthy_regression"]["record_values"]
            doc, = [citation["document"] for citation in report["citations"] if "document" in citation]
            assert doc["api_version"] == case.public.api_version and doc["snapshot_id"] == snapshot
        assert left["counters"]["model_attempts"] == 4
        assert right["counters"]["model_attempts"] == 1

    adaptive_pagination = cases["competing_explanations", "adaptive"]
    decision = adaptive_pagination["grade"]["decision"]
    assert decision["observation"]["continuation_present"] is True
    assert decision["evidence_refs"] == ["lab-demo:request:1"]
    assert decision["next_action"] == "search_docs"
    assert decision["observation_model_attempt"] == decision["decision_model_attempt"]
    assert cases["competing_explanations", "fixed"]["grade"]["decision"]["decision_model_attempt"] is None

    wire, = diagnostic_turns
    alternate = deepcopy(wire)
    part, = alternate["contents"][-1]["parts"]
    observation = part["functionResponse"]["response"]["observation"]
    observation["data"]["continuation_present"] = False
    for body, expected in [(wire, "search_docs"), (alternate, "finish_investigation")]:
        reply = scripted(SmokeTransport(CASES[1].public), httpx.Request("POST", "https://stub.invalid", json=body))
        candidate, = reply.json()["candidates"]
        action, = candidate["content"]["parts"]
        assert action["functionCall"]["name"] == expected

    report = InvestigationReport.model_validate(adaptive_pagination["investigation"])
    report.proposals[-1] = report.proposals[-1].model_copy(update={"explanation": "The API failed because of latency."})
    scores = grade(CASES[1], report)
    assert scores["isolated_trial_passed"] and scores["citations_supported"]
    assert not scores["diagnosis_correct"] and not scores["joint_repair_quality"]

    report.proposals[-1] = report.proposals[-1].model_copy(update={"evidence_refs": ("unobserved",)})
    assert not grade(CASES[1], report)["citations_supported"]


@pytest.mark.offline
@pytest.mark.parametrize("args", [["--live"], ["--live", "--max-runs", "5"], ["--stub", "--max-runs", "5"]])
def test_insufficient_run_cap_refused_before_services(monkeypatch, capsys, args):
    def unexpected(*args, **kwargs):
        pytest.fail("Run cap should be checked before connecting to a service")

    monkeypatch.setattr("api_debugger.phase4_smoke.CorpusRetriever", unexpected)
    monkeypatch.setattr("api_debugger.phase4_smoke.model_client", unexpected)
    assert main(["eval-smoke", *args]) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "run_cap_required", "planned_runs": 6}
