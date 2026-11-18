"""Trusted local setup/reset for the synthetic pagination scenario."""

from dataclasses import dataclass, field
from random import Random

from api_debugger.lab.customer_api import CustomerAPI
from api_debugger.lab.customer_client import PaginationConfig

PAGINATION_FIXTURE_VERSION = "pagination-v1"


@dataclass
class PaginationScenario:
    """Executable fixture state only; expected outcomes belong to the evaluator.

    Call reset between imports, while no requests are in flight. It rebuilds
    pages and the starting client configuration, and clears request observations
    on the same API instance, so an already running server can be reused.
    """

    seed: int
    fixture_version: str = PAGINATION_FIXTURE_VERSION
    api: CustomerAPI = field(default_factory=lambda: CustomerAPI({}), init=False)
    config: PaginationConfig = field(init=False)

    def __post_init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        """Restore the starting state for this seed and fixture version.

        Copy any observations needed as evidence before resetting. This is a
        trusted Python control operation, never an HTTP endpoint or MCP tool.
        """
        if self.fixture_version != PAGINATION_FIXTURE_VERSION:
            raise ValueError("unsupported pagination fixture version")
        customers = [
            {"id": "cust-101"}, {"id": "cust-205"}, {"id": "cust-309"},
            {"id": "cust-412"}, {"id": "cust-518"},
        ]
        Random(self.seed).shuffle(customers)
        self.api.pages = {
            None: {"customers": customers[:2], "next_cursor": "batch/2 +="},
            "batch/2 +=": {
                "customers": customers[2:4], "next_cursor": "batch/3 ?&",
            },
            "batch/3 ?&": {"customers": customers[4:], "next_cursor": None},
        }
        self.config = PaginationConfig(continuation_token_field="continuation_token")
        self.api.clear_request_observations()
