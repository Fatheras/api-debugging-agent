"""Validate the versioned evaluation manifest without starting services."""

from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from api_debugger.investigation_trial import Change
from api_debugger.lab.cases import (
    EventType, FixtureName, SavedIntegration, config_fingerprint, load_saved_integration,
)
from api_debugger.lab.customer_client import EventSyncConfig, PaginationConfig
from api_debugger.lab.observations import run_local_probe

SUITE_PATH = Path(__file__).resolve().parents[2] / "eval" / "investigations-v1.json"
Split = Literal["development", "validation", "held-out"]
Category = Literal["supported", "ambiguous", "healthy", "unsupported", "noisy"]
StableID = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{1,63}$")]
SPLIT_COUNTS = {"development": 18, "validation": 6, "held-out": 12}
CATEGORY_COUNTS = {"supported": 18, "ambiguous": 6, "healthy": 4, "unsupported": 4, "noisy": 4}


class Definition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FixtureRecipe(Definition):
    template: StableID
    family: FixtureName
    page_sizes: tuple[Annotated[int, Field(gt=0)], ...] = Field(min_length=1, max_length=3)
    pagination: PaginationConfig
    topic: EventType = "customer.created"
    created: int = Field(default=1, ge=0, le=3)
    updated: int = Field(default=1, ge=0, le=3)
    customer_status: Literal[403, 429, 503] | None = None
    delivery_status: Literal[503] | None = None
    evidence_gap: Literal["requests", "deliveries"] | None = None
    extra_probe: Literal["v1", "v2", "unknown_cursor"] | None = None

    @model_validator(mode="after")
    def check_recipe(self) -> Self:
        event_recipe = (
            self.delivery_status is not None or self.evidence_gap == "deliveries"
            or (self.topic, self.created, self.updated) != ("customer.created", 1, 1)
        )
        if sum(self.page_sizes) != 5 or (event_recipe and self.family != "events"):
            raise ValueError("invalid fixture recipe")
        return self


@dataclass(frozen=True)
class EvaluationFixture(SavedIntegration):
    recipe: FixtureRecipe | None = None

    @property
    def fixture_version(self) -> str:
        assert self.recipe is not None
        recipe = self.recipe.model_dump(mode="json", exclude={"template"})
        return f"{super().fixture_version}-{config_fingerprint(recipe)[:16]}"

    def new_scenario(self):
        assert self.recipe is not None
        recipe = self.recipe
        scenario = super().new_scenario()
        api = scenario.api
        customers = [row for page in api.pages.values() for row in page["customers"]]
        cursors = list(api.pages)[:len(recipe.page_sizes)] + [None]
        pages = {}
        offset = 0
        for index, size in enumerate(recipe.page_sizes):
            pages[cursors[index]] = {"customers": customers[offset:offset + size], "next_cursor": cursors[index + 1]}
            offset += size
        api.pages = pages

        if recipe.family == "events":
            # Use the fixture's existing record/event shapes and vary the emitted batch.
            by_type = {event["type"]: event for event in api.events}
            created = by_type["customer.created"]
            updated = by_type["customer.updated"]
            api.events = [
                created | {"id": f"{created['id']}-{index}",
                           "data": created["data"] | {"id": f"{created['data']['id']}-{index}"}}
                for index in range(recipe.created)
            ] + [
                updated | {"id": f"{updated['id']}-{index}", "data": row | {"name": row["name"] + " North"}}
                for index, row in enumerate(customers[:recipe.updated])
            ]
        if recipe.customer_status is not None:
            api.response_statuses = {f"/{self.config.pagination.api_version}/customers": recipe.customer_status}
        if recipe.delivery_status is not None:
            api.response_statuses = api.response_statuses | {"/v1/event-deliveries": recipe.delivery_status}
        return scenario

    def capture(self):
        assert self.recipe is not None
        snapshot = super().observe()
        if self.recipe.extra_probe:
            probe = self.recipe.extra_probe
            config = self.config.pagination if probe == "unknown_cursor" else self.config.pagination.model_copy(
                update={"api_version": probe},
            )
            observed = run_local_probe(
                self.seed, config, "retired-page" if probe == "unknown_cursor" else None,
                api=self.new_scenario().api,
            )
            snapshot = replace(snapshot, requests=(*snapshot.requests, observed))
        request_count = len(snapshot.requests)
        if self.recipe.evidence_gap == "requests":
            snapshot = replace(snapshot, requests=())
        if self.recipe.evidence_gap == "deliveries":
            snapshot = replace(snapshot, deliveries=())
        return snapshot, request_count


def build_fixture(recipe: FixtureRecipe, integration_ref: str) -> EvaluationFixture:
    saved = load_saved_integration(integration_ref, recipe.family)
    return EvaluationFixture(
        integration_ref, saved.fixture, saved.seed,
        EventSyncConfig(event_type=recipe.topic, pagination=recipe.pagination), recipe=recipe,
    )


class GradingExpectation(Definition):
    outcome: Literal["candidate_ready_for_review", "diagnosed", "partial", "clarification_required"]
    mechanism: Annotated[str, StringConstraints(strip_whitespace=True, min_length=16)]
    patch: tuple[Change, ...] = Field(default=(), max_length=5)
    observed: tuple[Literal["request", "delivery", "document"], ...] = ()


class EvaluationCase(Definition):
    id: StableID
    split: Split
    category: Category
    fixture: StableID
    symptom: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    intended_event: EventType | None = None
    expected: GradingExpectation


class EvaluationSuite(Definition):
    schema_version: Literal[1]
    suite_version: StableID
    fixtures: dict[StableID, FixtureRecipe]
    cases: tuple[EvaluationCase, ...]

    @model_validator(mode="after")
    def check_suite(self) -> Self:
        cases = self.cases
        if Counter(case.split for case in cases) != SPLIT_COUNTS:
            raise ValueError("incorrect split counts")
        if Counter(case.category for case in cases) != CATEGORY_COUNTS:
            raise ValueError("incorrect category counts")
        if len({case.id for case in cases}) != len(cases):
            raise ValueError("duplicate case ID")
        if {case.fixture for case in cases} != self.fixtures.keys():
            raise ValueError("unknown or unused fixture reference")
        supported = Counter(self.fixtures[c.fixture].family for c in cases if c.category == "supported")
        if supported != {"events": 6, "pagination": 6, "version": 6}:
            raise ValueError("incorrect supported family counts")

        template_splits: dict[str, Split] = {}
        signatures: set[str] = set()
        for case in cases:
            recipe = self.fixtures[case.fixture]
            if template_splits.setdefault(recipe.template, case.split) != case.split:
                raise ValueError("template shared across splits")
            signature = config_fingerprint(recipe.model_dump(mode="json", exclude={"template"}))
            if signature in signatures:
                raise ValueError("duplicate executable fixture")
            signatures.add(signature)
            if case.intended_event is not None and recipe.family != "events":
                raise ValueError("event intent requires an event fixture")
            expected = case.expected
            if case.category == "supported":
                if expected.outcome != "candidate_ready_for_review" or not expected.patch:
                    raise ValueError("missing supported repair expectation")
            elif expected.patch or expected.outcome == "candidate_ready_for_review":
                raise ValueError("unexpected patch on a non-repair case")
            for change in expected.patch:
                if change.path == "/event_type":
                    if change.value != case.intended_event or change.value == recipe.topic:
                        raise ValueError("event patch must change to the requested topic")
                elif change.value == getattr(recipe.pagination, change.path.rsplit("/", 1)[-1]):
                    raise ValueError("expected patch does not change the baseline")
        return self

    def select(self, *, ids: list[str] | None = None, split: Split | None = None) -> tuple[EvaluationCase, ...]:
        if split is not None:
            return tuple(case for case in self.cases if case.split == split)
        by_id = {case.id: case for case in self.cases}
        if not ids or len(set(ids)) != len(ids) or any(case_id not in by_id for case_id in ids):
            raise ValueError("unknown, duplicate or missing case ID")
        return tuple(by_id[case_id] for case_id in ids)

    def summary(self) -> dict:
        return {
            "suite_version": self.suite_version, "schema_version": self.schema_version,
            "case_count": len(self.cases), "fixture_count": len(self.fixtures),
            "template_count": len({recipe.template for recipe in self.fixtures.values()}),
            "splits": dict(Counter(case.split for case in self.cases)),
            "categories": dict(Counter(case.category for case in self.cases)),
            "supported_families": dict(Counter(
                self.fixtures[case.fixture].family for case in self.cases if case.category == "supported"
            )),
        }


def load_suite(path: Path = SUITE_PATH) -> EvaluationSuite:
    return EvaluationSuite.model_validate_json(path.read_bytes())
