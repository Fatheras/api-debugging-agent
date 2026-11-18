"""Trusted seeded setup/reset for customer response contract experiments."""

from dataclasses import dataclass, field

from api_debugger.lab.customer_api import CustomerAPI
from api_debugger.lab.customer_client import PaginationConfig
from api_debugger.lab.pagination_scenario import PaginationScenario

VERSION_FIXTURE_VERSION = "customer-contract-v1"


@dataclass
class VersionScenario:
    """Materialized records and configuration, without evaluator expectations.

    Reset between imports with no requests in flight. Each client import returns
    a fresh output list; failed imports do not publish partial output.
    """

    seed: int
    fixture_version: str = VERSION_FIXTURE_VERSION
    api: CustomerAPI = field(default_factory=lambda: CustomerAPI({}), init=False)
    config: PaginationConfig = field(init=False)

    def __post_init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        """Rebuild data/configuration and clear observations on the same API."""
        if self.fixture_version != VERSION_FIXTURE_VERSION:
            raise ValueError("unsupported customer contract fixture version")
        # Reuse the pagination fixture's seeded order, page boundaries and tokens.
        pages = PaginationScenario(seed=self.seed).api.pages
        profiles = {
            "cust-101": ("Acorn", "active"),
            "cust-205": ("Birch", "inactive"),
            "cust-309": ("Cedar", "active"),
            "cust-412": ("Dogwood", "active"),
            "cust-518": ("Elm", "inactive"),
        }
        for page in pages.values():
            for customer in page["customers"]:
                name, status = profiles[customer["id"]]
                customer.update(name=name, status=status)
        self.api.pages = pages
        self.config = PaginationConfig(
            api_version="v2", records_path="customers",
            continuation_token_field="next_cursor",
        )
        self.api.clear_request_observations()
