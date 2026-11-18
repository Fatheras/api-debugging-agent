"""Real HTTP observations distinguish a broken and repaired synthetic import."""

from dataclasses import dataclass

import pytest

from api_debugger.lab.customer_client import CustomerClient
from api_debugger.lab.customer_api import CustomerAPI
from api_debugger.lab.customer_client import PaginationConfig
from api_debugger.lab.pagination_scenario import PaginationScenario

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class PaginationFixture:
    scenario: PaginationScenario
    expected_ids: tuple[str, ...]
    expected_targets: tuple[str, ...]


@pytest.fixture
def pagination_fixture() -> PaginationFixture:
    # The evaluator owns the expected IDs and request oracle. Only executable
    # response pages go into the API; the client sees only real HTTP responses.
    return PaginationFixture(
        scenario=PaginationScenario(seed=42, fixture_version="pagination-v1"),
        expected_ids=("cust-412", "cust-205", "cust-309", "cust-518", "cust-101"),
        expected_targets=(
            "/v1/customers",
            "/v1/customers?cursor=batch%2F2+%2B%3D",
            "/v1/customers?cursor=batch%2F3+%3F%26",
        ),
    )


def test_wrong_then_correct_continuation_field(pagination_fixture):
    fixture = pagination_fixture
    scenario = fixture.scenario
    api = scenario.api
    with api.serve() as base_url:
        client = CustomerClient(base_url)
        broken = scenario.config
        wrong_import = client.import_customers(broken)
        wrong_ids = tuple(customer["id"] for customer in wrong_import)
        assert wrong_ids == fixture.expected_ids[:2]
        assert len(wrong_ids) == 2
        assert len(api.request_targets) == 1
        assert tuple(api.request_targets) == fixture.expected_targets[:1]

        # Same running server, fixture and client; change only the token field.
        repaired = broken.model_copy(update={"continuation_token_field": "next_cursor"})
        scenario.config = repaired
        correct_import = client.import_customers(scenario.config)
        correct_ids = tuple(customer["id"] for customer in correct_import)
        assert correct_ids == fixture.expected_ids
        assert len(correct_ids) == 5
        assert len(correct_ids) == len(set(correct_ids))
        assert len(api.request_targets[1:]) == 3
        assert tuple(api.request_targets[1:]) == fixture.expected_targets
        # Preserve the original failure evidence alongside the repaired trial.
        original_evidence = tuple(api.request_targets)
        assert original_evidence == (
            *fixture.expected_targets[:1], *fixture.expected_targets
        )

        # Reset also rebuilds mutated executable data, not just observations.
        api.pages[None]["customers"].clear()
        scenario.reset()
        assert scenario.seed == 42
        assert scenario.fixture_version == "pagination-v1"
        assert scenario.api is api
        assert scenario.config == broken
        assert api.request_targets == []
        repeated_import = client.import_customers(scenario.config)
        assert repeated_import == wrong_import
        assert tuple(api.request_targets) == fixture.expected_targets[:1]
        repeated_correct = client.import_customers(repaired)
        assert repeated_correct == correct_import
        assert tuple(api.request_targets) == original_evidence


@pytest.mark.parametrize("version,records_path", [("v1", "customers"), ("v2", "data.customers")])
@pytest.mark.parametrize("continue_after_empty", [False, True])
def test_empty_customer_page(version, records_path, continue_after_empty):
    # Expected values stay independent of the executable HTTP fixture.
    expected = [{"id": "later-1", "name": "Later customer", "status": "active"}]
    api = CustomerAPI({
        None: {"customers": [], "next_cursor": "later/page +" if continue_after_empty else None},
        "later/page +": {
            "customers": [{"id": "later-1", "name": "Later customer", "status": "active"}],
            "next_cursor": None,
        },
    })
    config = PaginationConfig(
        api_version=version, records_path=records_path, continuation_token_field="next_cursor",
    )
    with api.serve() as base_url:
        result = CustomerClient(base_url).import_customers(config)
    assert result == (expected if continue_after_empty else [])
    assert len(api.request_targets) == (2 if continue_after_empty else 1)
    assert api.request_targets == [f"/{version}/customers"] + (
        [f"/{version}/customers?cursor=later%2Fpage+%2B"] if continue_after_empty else []
    )
