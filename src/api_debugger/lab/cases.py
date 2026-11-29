"""Host-owned synthetic fixtures and saved configuration identity."""

from dataclasses import dataclass
import hashlib
import json
from typing import Literal

from api_debugger.lab.customer_client import EventSyncConfig, EventSyncResult
from api_debugger.lab.event_scenario import EVENT_FIXTURE_VERSION, EventScenario
from api_debugger.lab.observations import IntegrationObservation, capture_sync, run_seeded_client
from api_debugger.lab.pagination_scenario import PAGINATION_FIXTURE_VERSION, PaginationScenario
from api_debugger.lab.version_scenario import VERSION_FIXTURE_VERSION, VersionScenario

FixtureName = Literal["events", "pagination", "version"]
EventType = Literal["customer.created", "customer.updated"]
SCENARIOS = {"events": EventScenario, "pagination": PaginationScenario, "version": VersionScenario}
FIXTURE_VERSIONS = {
    "events": EVENT_FIXTURE_VERSION, "pagination": PAGINATION_FIXTURE_VERSION, "version": VERSION_FIXTURE_VERSION,
}
SEEDS = {"lab-demo": 42, "lab-secondary": 43}


def config_fingerprint(value: object) -> str:
    serialized = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode()).hexdigest()


def compute_revision(
    integration_ref: str, fixture_version: str, seed: int, config: EventSyncConfig, seq: int = 1,
) -> str:
    payload = config.model_dump(mode="json")
    if seq == 1:
        return config_fingerprint([integration_ref, fixture_version, seed, payload])
    return config_fingerprint([integration_ref, fixture_version, seed, payload, seq])


@dataclass(frozen=True)
class SavedIntegration:
    integration_ref: str
    fixture: FixtureName
    seed: int
    config: EventSyncConfig
    revision_override: str | None = None

    @property
    def fixture_version(self) -> str:
        return FIXTURE_VERSIONS[self.fixture]

    @property
    def revision(self) -> str:
        if self.revision_override is not None:
            return self.revision_override
        return compute_revision(self.integration_ref, self.fixture_version, self.seed, self.config)

    def new_scenario(self):
        return SCENARIOS[self.fixture](seed=self.seed)

    def observe(self) -> IntegrationObservation:
        scenario = self.new_scenario()
        if self.fixture == "events":
            result = run_seeded_client(scenario.api, self.config, event_sync=True)
            assert isinstance(result, EventSyncResult)
            return capture_sync(self.integration_ref, scenario.api, self.config, result)
        try:
            run_seeded_client(scenario.api, self.config, event_sync=False)
        except ValueError:
            # A broken selector can fail after a real request; expose its response metadata.
            pass
        return IntegrationObservation(self.integration_ref, self.config, tuple(scenario.api.request_observations), ())


def load_saved_integration(integration_ref: str, fixture: FixtureName) -> SavedIntegration:
    seed = SEEDS[integration_ref]
    config = SCENARIOS[fixture](seed=seed).config
    if not isinstance(config, EventSyncConfig):
        config = EventSyncConfig(event_type="customer.created", pagination=config)
    return SavedIntegration(integration_ref, fixture, seed, config)
