"""Trusted setup/reset for synthetic event subscription experiments."""

from dataclasses import dataclass, field

from api_debugger.lab.customer_api import CustomerAPI
from api_debugger.lab.customer_client import EventSyncConfig
from api_debugger.lab.version_scenario import VersionScenario

EVENT_FIXTURE_VERSION = "customer-events-v1"


@dataclass
class EventScenario:
    """Seeded executable snapshot/events; no private expected outcomes.

    Reset between runs with no requests in flight. Each client sync imports its
    own customer output, leaving the server snapshot and previous outputs intact.
    """

    seed: int
    fixture_version: str = EVENT_FIXTURE_VERSION
    api: CustomerAPI = field(default_factory=lambda: CustomerAPI({}), init=False)
    config: EventSyncConfig = field(init=False)

    def __post_init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        if self.fixture_version != EVENT_FIXTURE_VERSION:
            raise ValueError("unsupported customer event fixture version")
        self.api.pages = VersionScenario(seed=self.seed).api.pages
        target = self.api.pages[None]["customers"][0]
        self.api.events = [
            {"id": f"evt-{self.seed}-updated", "type": "customer.updated",
             "data": target | {"name": target["name"] + " North"}},
            {"id": f"evt-{self.seed}-created", "type": "customer.created",
             "data": {"id": f"new-customer-{self.seed}", "name": "Fir", "status": "active"}},
        ]
        self.config = EventSyncConfig(event_type="customer.created")
        self.api.subscriptions.clear()
        self.api.delivery_receipts.clear()
        self.api.clear_request_observations()
