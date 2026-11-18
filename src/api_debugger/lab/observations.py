"""Snapshot the observations of a completed local customer event sync."""

from dataclasses import dataclass

from api_debugger.lab.customer_api import CustomerAPI, RequestObservation
from api_debugger.lab.customer_client import CustomerClient, EventSyncConfig, EventSyncResult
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


def run_local_sync(integration_ref: str, seed: int) -> IntegrationObservation:
    scenario = EventScenario(seed=seed)
    with scenario.api.serve() as base_url:
        result = CustomerClient(base_url).sync_customer_events(scenario.config)
    return capture_sync(integration_ref, scenario.api, scenario.config, result)
