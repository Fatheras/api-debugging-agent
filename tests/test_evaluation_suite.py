"""Offline validation of the authored evaluation data and selection boundary."""

from copy import deepcopy
import json

from pydantic import ValidationError
import pytest

from api_debugger.cli import main
from api_debugger.evaluation_suite import EvaluationSuite, SUITE_PATH, build_fixture, load_suite
from api_debugger.investigation_trial import ProposeConfigPatch, prepare_proposal
from api_debugger.phase4_smoke import suite_public

pytestmark = pytest.mark.offline


def test_suite_counts_and_selection():
    suite = load_suite()
    assert suite.summary() == {
        "suite_version": "investigations-v1", "schema_version": 1, "case_count": 36,
        "fixture_count": 36, "template_count": 20,
        "splits": {"development": 18, "validation": 6, "held-out": 12},
        "categories": {"supported": 18, "ambiguous": 6, "healthy": 4, "unsupported": 4, "noisy": 4},
        "supported_families": {"pagination": 6, "version": 6, "events": 6},
    }
    assert len(suite.select(split="held-out")) == 12
    assert all(case.split == "held-out" for case in suite.select(split="held-out"))
    ids = ["pg-first-batch", "amb-event-wrong-kind"]
    assert [case.id for case in suite.select(ids=ids)] == ids


@pytest.mark.parametrize(("defect", "message"), [
    ("count", "incorrect split counts"),
    ("id", "duplicate case ID"),
    ("reference", "unknown or unused fixture reference"),
    ("template", "template shared across splits"),
    ("copy", "duplicate executable fixture"),
    ("resolution", "validation error"),
])
def test_suite_refuses_invalid_definitions(defect, message):
    data = json.loads(SUITE_PATH.read_bytes())
    first, second = data["cases"][:2]
    held_out = next(case for case in data["cases"] if case["split"] == "held-out")
    recipes = data["fixtures"]
    if defect == "count":
        data["cases"].pop()
    elif defect == "id":
        second["id"] = first["id"]
    elif defect == "reference":
        second["fixture"] = "fixture-missing"
    elif defect == "template":
        recipes[held_out["fixture"]]["template"] = recipes[first["fixture"]]["template"]
    elif defect == "copy":
        recipes[second["fixture"]] = deepcopy(recipes[first["fixture"]])
    else:
        first["expected"]["outcome"] = "resolved_verified"
    with pytest.raises(ValidationError, match=message):
        EvaluationSuite.model_validate(data)


def test_every_recipe_builds_independent_fixtures_and_supported_diffs():
    suite = load_suite()
    for case in suite.cases:
        recipe = suite.fixtures[case.fixture]
        left = build_fixture(recipe, "lab-demo")
        right = build_fixture(recipe, "lab-demo")
        assert left.revision == right.revision
        left_api, right_api = left.new_scenario().api, right.new_scenario().api
        assert left_api is not right_api
        assert left_api.pages == right_api.pages and left_api.events == right_api.events
        assert tuple(len(page["customers"]) for page in left_api.pages.values()) == recipe.page_sizes
        left_api.pages[None]["customers"].clear()
        assert len(right_api.pages[None]["customers"]) == recipe.page_sizes[0]

        altered_grading = case.expected.model_copy(update={"mechanism": "private grader-only marker"})
        assert suite_public(case, left) == suite_public(case.model_copy(update={"expected": altered_grading}), left)
        if case.expected.patch:
            # Reuse the real patch policy to validate authored repairs. The normal
            # runner receives the manifest's expectation only during grading.
            action = ProposeConfigPatch(
                base_config_revision=left.revision, changes=list(case.expected.patch),
                explanation="Validate the reviewable change against the saved configuration.",
                evidence_refs=["placeholder"], expected_effect="Restore the specified behavior.",
            )
            proposal, _ = prepare_proposal(
                action, left, run_ref="evaluation-check", snapshot_id="0" * 64,
                required_version=recipe.pagination.api_version, intended_event=case.intended_event,
            )
            assert {change.path: change.after for change in proposal.diff} == {
                change.path: change.value for change in case.expected.patch
            }


def test_validation_and_held_out_selection_precede_service_setup(monkeypatch, capsys):
    def unexpected(*args, **kwargs):
        pytest.fail("Validation and rejected selections must not initialize services")

    monkeypatch.setattr("api_debugger.phase4_smoke.CorpusRetriever", unexpected)
    monkeypatch.setattr("api_debugger.phase4_smoke.model_client", unexpected)
    assert main(["eval-validate"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "passed"
    assert main(["eval-smoke", "--stub", "--split", "held-out", "--max-runs", "23"]) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "run_cap_required", "planned_runs": 24}
    assert main(["eval-smoke", "--stub", "--case", "absent-case"]) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "invalid_evaluation_selection_or_suite"}
    assert main(["eval-smoke", "--stub", "--case", "pg-first-batch", "--case", "pg-first-batch"]) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "invalid_evaluation_selection_or_suite"}
