"""Subscription intent mismatch over real HTTP with independent expectations."""

import json
from copy import deepcopy
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from api_debugger.lab.customer_client import CustomerClient
from api_debugger.lab.event_scenario import EventScenario

pytestmark = pytest.mark.integration


@pytest.fixture
def event_fixture():
    # Expected records/events/receipts are evaluator data, never runtime metadata.
    return EventScenario(seed=42, fixture_version="customer-events-v1"), {
        "snapshot": [
            {"id": "cust-412", "name": "Dogwood", "status": "active"},
            {"id": "cust-205", "name": "Birch", "status": "inactive"},
            {"id": "cust-309", "name": "Cedar", "status": "active"},
            {"id": "cust-518", "name": "Elm", "status": "inactive"},
            {"id": "cust-101", "name": "Acorn", "status": "active"},
        ],
        "created": {
            "id": "evt-42-created", "type": "customer.created",
            "data": {"id": "new-customer-42", "name": "Fir", "status": "active"},
        },
        "updated": {
            "id": "evt-42-updated", "type": "customer.updated",
            "data": {"id": "cust-412", "name": "Dogwood North", "status": "active"},
        },
        "created_receipt": {
            "id": "delivery-sub-1-evt-42-created", "subscription_id": "sub-1",
            "event_id": "evt-42-created", "status": "delivered",
        },
        "updated_receipt": {
            "id": "delivery-sub-1-evt-42-updated", "subscription_id": "sub-1",
            "event_id": "evt-42-updated", "status": "delivered",
        },
    }


def test_subscription_mismatch_then_corrected_isolated_run(event_fixture):
    scenario, expected = event_fixture
    targets = (
        "/v1/customers", "/v1/customers?cursor=batch%2F2+%2B%3D",
        "/v1/customers?cursor=batch%2F3+%3F%26",
        "/v1/subscriptions", "/v1/event-deliveries",
    )
    with scenario.api.serve() as base_url:
        client = CustomerClient(base_url)
        broken = scenario.config
        wrong = client.sync_customer_events(broken)
        assert [event["id"] for event in wrong.received_events] == ["evt-42-created"]
        assert wrong.received_events == [expected["created"]]
        assert wrong.consumed_event_ids == ("evt-42-created",)
        assert wrong.delivery_receipts == [expected["created_receipt"]]
        assert scenario.api.delivery_receipts == wrong.delivery_receipts
        assert wrong.customers == [*expected["snapshot"], expected["created"]["data"]]
        assert wrong.customers[0] == expected["snapshot"][0]
        assert wrong.customers[0] != expected["updated"]["data"]  # Intent invariant fails.
        assert tuple(scenario.api.request_targets) == targets
        original_events = deepcopy(scenario.api.events)
        wrong_evidence = deepcopy(wrong)

        corrected = broken.model_copy(update={"event_type": "customer.updated"})
        assert corrected.model_dump(exclude={"event_type"}) == broken.model_dump(
            exclude={"event_type"}
        )
        scenario.reset()
        assert scenario.seed == 42
        assert scenario.fixture_version == "customer-events-v1"
        assert scenario.config == broken
        assert scenario.api.events == original_events
        assert scenario.api.subscriptions == {}
        assert scenario.api.delivery_receipts == []
        assert scenario.api.request_targets == []
        correct = client.sync_customer_events(corrected)
        assert [event["id"] for event in correct.received_events] == ["evt-42-updated"]
        assert correct.received_events == [expected["updated"]]
        assert correct.consumed_event_ids == ("evt-42-updated",)
        assert correct.delivery_receipts == [expected["updated_receipt"]]
        assert scenario.api.delivery_receipts == correct.delivery_receipts
        assert correct.customers == [expected["updated"]["data"], *expected["snapshot"][1:]]
        assert len({customer["id"] for customer in correct.customers}) == 5
        assert tuple(scenario.api.request_targets) == targets
        assert wrong == wrong_evidence  # Reset/new trial did not rewrite old evidence.
        assert wrong.customers is not correct.customers
        assert client.import_customers(corrected.pagination) == expected["snapshot"]

        # Reset restores even mutated executable data and reproduces the run.
        scenario.api.events[0]["data"]["name"] = "changed"
        scenario.api.pages[None]["customers"].clear()
        scenario.config = corrected
        scenario.reset()
        assert scenario.config == broken
        assert client.sync_customer_events(scenario.config) == wrong_evidence
        assert tuple(scenario.api.request_targets) == targets


def test_event_catalog_validation_and_delivery_filtering(event_fixture):
    scenario, expected = event_fixture
    opener = build_opener(ProxyHandler({}))
    with scenario.api.serve() as base_url:
        def request(path, payload=None, raw=None):
            body = json.dumps(payload).encode() if payload is not None else raw
            return opener.open(Request(
                base_url + path, data=body,
                headers={"Content-Type": "application/json"},
                method="POST" if body is not None else "GET",
            ), timeout=2)

        with request("/v1/event-types") as response:
            catalog = json.load(response)["event_types"]
        assert [entry["name"] for entry in catalog] == ["customer.created", "customer.updated"]
        assert all(entry["description"] for entry in catalog)
        for payload, error in (
            ({"event_type": "customer.deleted"}, "unknown_event_type"),
            ({}, "invalid_body"),
            ({"event_type": ["customer.created"]}, "invalid_body"),
            ({"event_type": "customer.created", "extra": True}, "invalid_body"),
            ([], "invalid_body"),
        ):
            with pytest.raises(HTTPError) as raised:
                request("/v1/subscriptions", payload)
            with raised.value as response:
                assert response.code == 400
                assert json.load(response) == {"error": error}
        with pytest.raises(HTTPError) as raised:
            request("/v1/subscriptions", raw=b"{bad-json")
        with raised.value as response:
            assert response.code == 400
            assert json.load(response) == {"error": "invalid_body"}
        assert scenario.api.subscriptions == {}
        assert scenario.api.delivery_receipts == []

        with pytest.raises(HTTPError) as raised:
            request("/v1/event-deliveries", {"subscription_id": "missing"})
        with raised.value as response:
            assert response.code == 404
            assert json.load(response) == {"error": "unknown_subscription"}

        for topic, event_key in (("customer.updated", "updated"), ("customer.created", "created")):
            with request("/v1/subscriptions", {"event_type": topic}) as response:
                assert response.code == 201
                subscription = json.load(response)
            assert subscription["event_type"] == topic
            with request("/v1/event-deliveries", {"subscription_id": subscription["id"]}) as response:
                delivery = json.load(response)
            assert delivery["events"] == [expected[event_key]]
            assert [r["event_id"] for r in delivery["receipts"]] == [expected[event_key]["id"]]
            # One delivery per event per subscription; a second poll is empty.
            with request("/v1/event-deliveries", {"subscription_id": subscription["id"]}) as response:
                assert json.load(response) == {"events": [], "receipts": []}
        assert len(scenario.api.delivery_receipts) == 2
