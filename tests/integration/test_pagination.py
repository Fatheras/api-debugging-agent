"""Real HTTP observations distinguish a broken and repaired synthetic import."""

from dataclasses import dataclass

import pytest

from api_debugger.lab.customer_api import CustomerAPI
from api_debugger.lab.customer_client import CustomerClient, PaginationConfig

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class PaginationFixture:
    api: CustomerAPI
    expected_ids: tuple[str, ...]
    expected_targets: tuple[str, ...]


@pytest.fixture
def pagination_fixture() -> PaginationFixture:
    # The evaluator owns the expected IDs and request oracle. Only executable
    # response pages go into the API; the client sees only real HTTP responses.
    return PaginationFixture(
        api=CustomerAPI(
            pages={
                None: {
                    "customers": [{"id": "cust-101"}, {"id": "cust-205"}],
                    "next_cursor": "batch/2 +=",
                },
                "batch/2 +=": {
                    "customers": [{"id": "cust-309"}, {"id": "cust-412"}],
                    "next_cursor": "batch/3 ?&",
                },
                "batch/3 ?&": {
                    "customers": [{"id": "cust-518"}],
                    "next_cursor": None,
                },
            }
        ),
        expected_ids=("cust-101", "cust-205", "cust-309", "cust-412", "cust-518"),
        expected_targets=(
            "/v1/customers",
            "/v1/customers?cursor=batch%2F2+%2B%3D",
            "/v1/customers?cursor=batch%2F3+%3F%26",
        ),
    )


def test_wrong_then_correct_continuation_field(pagination_fixture):
    fixture = pagination_fixture
    with fixture.api.serve() as base_url:
        client = CustomerClient(base_url)
        broken = PaginationConfig(continuation_token_field="continuation_token")
        wrong_import = client.import_customers(broken)
        wrong_ids = tuple(customer["id"] for customer in wrong_import)
        assert wrong_ids == fixture.expected_ids[:2]
        assert len(fixture.api.request_targets) == 1
        assert tuple(fixture.api.request_targets) == fixture.expected_targets[:1]

        # Same running server, fixture and client; change only the token field.
        repaired = broken.model_copy(update={"continuation_token_field": "next_cursor"})
        correct_import = client.import_customers(repaired)
        correct_ids = tuple(customer["id"] for customer in correct_import)
        assert correct_ids == fixture.expected_ids
        assert len(correct_ids) == len(set(correct_ids))
        assert len(fixture.api.request_targets[1:]) == 3
        assert tuple(fixture.api.request_targets[1:]) == fixture.expected_targets
        # Preserve the original failure evidence alongside the repaired trial.
        assert tuple(fixture.api.request_targets) == (
            *fixture.expected_targets[:1], *fixture.expected_targets
        )
