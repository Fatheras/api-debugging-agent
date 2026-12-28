"""Exercise the verifier with authored repairs. This never calls a model or applies a patch."""

import pytest

from api_debugger.evaluation_suite import EvaluationFixture, build_fixture, load_suite
from api_debugger.investigation_trial import (
    ProposeConfigPatch, VerificationLimits, prepare_proposal,
    reconstruct_candidate_from_diff, run_trial, verify_run,
)

pytestmark = pytest.mark.integration
SUITE = load_suite()
SUPPORTED = tuple(case for case in SUITE.cases if case.category == "supported")


@pytest.mark.parametrize("case", SUPPORTED, ids=[case.id for case in SUPPORTED])
def test_reference_repair_passes_all_trial_legs(case):
    # Grading data is used only in this verifier test, never in agent decisions.
    recipe = SUITE.fixtures[case.fixture]
    saved = build_fixture(recipe, "lab-demo")
    version = saved.config.pagination.api_version
    intent = case.intended_event
    proposal, candidate = prepare_proposal(
        ProposeConfigPatch(
            base_config_revision=saved.revision, changes=list(case.expected.patch),
            evidence_refs=["verifier-test-only"], explanation="Exercise the reference change.",
            expected_effect="Restore the requested behavior.",
        ),
        saved, run_ref="reference-test", snapshot_id="0" * 64,
        required_version=version, intended_event=intent,
    )
    assert reconstruct_candidate_from_diff(
        proposal.diff, saved, required_version=version, intended_event=intent,
    ) == candidate
    trial = run_trial(
        proposal, candidate, saved, intent, version,
        VerificationLimits(max_lab_http_requests=18), None,
    )
    assert trial.baseline is not None and not trial.baseline.passed
    assert trial.candidate is not None and trial.candidate.passed
    regression = trial.healthy_regression
    assert regression is not None and regression.passed
    assert regression.http_responses == (3 if saved.fixture == "events" else 1)
    if intent is not None:
        count = recipe.updated if intent == "customer.updated" else recipe.created
        assert regression.received_topics == (intent,) * count
        assert regression.event_delivered and regression.event_consumed
    assert trial.outcome == "passed" and trial.reproduced
    assert trial.repeat_baseline == trial.baseline


def test_regression_does_not_invent_missing_update_targets(monkeypatch):
    case, = SUITE.select(ids=["evt-missing-update-fanout"])
    saved = build_fixture(SUITE.fixtures[case.fixture], "lab-demo")
    candidate = saved.config.model_copy(update={"event_type": "customer.updated"})
    original = EvaluationFixture.new_scenario

    def missing_target(self):
        scenario = original(self)
        update = next(event for event in scenario.api.events if event["type"] == "customer.updated")
        update["data"]["id"] = "absent-from-every-page"
        return scenario

    monkeypatch.setattr(EvaluationFixture, "new_scenario", missing_target)
    checks = verify_run(
        saved, candidate, "customer.updated", "v1", VerificationLimits(), healthy_regression=True,
    )
    assert not checks.passed and not checks.completed
    assert checks.event_consumed is False
