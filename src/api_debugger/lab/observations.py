"""Snapshot the observations of a completed local customer event sync."""

from collections.abc import Callable
from dataclasses import dataclass

from api_debugger.lab.customer_api import CustomerAPI, RequestObservation
from api_debugger.lab.customer_client import CustomerClient, EventSyncConfig, EventSyncResult, PaginationConfig
from api_debugger.lab.event_scenario import EventScenario


@dataclass(frozen=True)
class DeliveryObservation:
    subscription_id: str
    event_type: str
    receipt_id: str
    event_id: str
    delivered: bool
    consumed: bool


@dataclass(frozen=True)
class IntegrationObservation:
    integration_ref: str
    config: EventSyncConfig
    requests: tuple[RequestObservation, ...]
    deliveries: tuple[DeliveryObservation, ...]

    def request_ref(self, index: int) -> str:
        return f"{self.integration_ref}:request:{index + 1}"

    def delivery_ref(self, index: int) -> str:
        return f"{self.integration_ref}:delivery:{index + 1}"


def capture_sync(
    integration_ref: str, api: CustomerAPI, config: EventSyncConfig, result: EventSyncResult,
) -> IntegrationObservation:
    """Copy server observations and correlate the receipts consumed by this run."""
    consumed = set(result.consumed_event_ids)
    return IntegrationObservation(
        integration_ref, config, tuple(api.request_observations),
        tuple(
            DeliveryObservation(
                subscription_id=receipt["subscription_id"],
                event_type=api.subscriptions[receipt["subscription_id"]],
                receipt_id=receipt["id"],
                event_id=receipt["event_id"],
                delivered=receipt["status"] == "delivered",
                consumed=receipt["event_id"] in consumed,
            )
            for receipt in result.delivery_receipts
        ),
    )


def run_local_sync(
    integration_ref: str, seed: int, config: EventSyncConfig | None = None,
) -> tuple[IntegrationObservation, EventSyncResult]:
    scenario = EventScenario(seed=seed)
    saved_config = scenario.config if config is None else config
    result = run_seeded_client(scenario.api, saved_config, event_sync=True)
    assert isinstance(result, EventSyncResult)
    return capture_sync(integration_ref, scenario.api, saved_config, result), result


def run_seeded_client(
    api: CustomerAPI, config: EventSyncConfig, *, event_sync: bool,
    before_request: Callable[[float], float] | None = None,
    observe_page: Callable[[str | None, object], None] | None = None,
) -> EventSyncResult | list[dict]:
    with api.serve() as base_url:
        client = CustomerClient(base_url, before_request, observe_page)
        if event_sync:
            return client.sync_customer_events(config)
        return client.import_customers(config.pagination)


def run_local_probe(
    seed: int, config: PaginationConfig, cursor: str | None, *, api: CustomerAPI | None = None,
) -> RequestObservation:
    api = api if api is not None else EventScenario(seed=seed).api
    with api.serve() as base_url:
        status = CustomerClient(base_url).probe_customer_page(config, cursor)
    observation, = api.request_observations
    if observation.status != status:
        raise RuntimeError("probe observation mismatch")
    return observation
