"""Real HTTP version selection and isolated customer imports."""

import json
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener

import pytest

from api_debugger.lab.customer_client import CustomerClient
from api_debugger.lab.version_scenario import VersionScenario

pytestmark = pytest.mark.integration


@pytest.fixture
def version_fixture():
    # Independent oracle stays in the evaluator, never in runtime metadata.
    return VersionScenario(seed=42, fixture_version="customer-contract-v1"), [
        {"id": "cust-412", "name": "Dogwood", "status": "active"},
        {"id": "cust-205", "name": "Birch", "status": "inactive"},
        {"id": "cust-309", "name": "Cedar", "status": "active"},
        {"id": "cust-518", "name": "Elm", "status": "inactive"},
        {"id": "cust-101", "name": "Acorn", "status": "active"},
    ]


def test_version_selector_repair_and_reset(version_fixture):
    scenario, expected = version_fixture
    targets = (
        "/v2/customers",
        "/v2/customers?cursor=batch%2F2+%2B%3D",
        "/v2/customers?cursor=batch%2F3+%3F%26",
    )
    with scenario.api.serve() as base_url:
        client = CustomerClient(base_url)
        broken = scenario.config
        broken_output = []
        with pytest.raises(ValueError, match="customer records path missing"):
            broken_output.extend(client.import_customers(broken))
        assert broken_output == []
        assert broken_output != expected  # Completeness invariant fails.
        broken_evidence = tuple(scenario.api.request_targets)
        assert broken_evidence == targets[:1]

        corrected = broken.model_copy(update={"records_path": "data.customers"})
        assert corrected.model_dump(exclude={"records_path"}) == broken.model_dump(
            exclude={"records_path"}
        )
        scenario.reset()
        assert scenario.seed == 42
        assert scenario.fixture_version == "customer-contract-v1"
        assert scenario.api.request_targets == []
        corrected_output = client.import_customers(corrected)
        assert corrected_output == expected
        assert len({record["id"] for record in corrected_output}) == 5
        corrected_evidence = tuple(scenario.api.request_targets)
        assert corrected_evidence == targets
        assert broken_output == []

        # Healthy v1 still uses its documented top-level records path.
        healthy = broken.model_copy(update={"api_version": "v1"})
        scenario.reset()
        healthy_output = client.import_customers(healthy)
        assert healthy_output == expected
        assert healthy_output is not corrected_output
        assert tuple(scenario.api.request_targets) == tuple(
            target.replace("/v2/", "/v1/") for target in targets
        )

        # Restore mutated data/configuration; previously captured evidence survives.
        scenario.api.pages[None]["customers"][0]["name"] = "changed"
        scenario.config = corrected
        scenario.reset()
        assert scenario.config == broken
        with pytest.raises(ValueError, match="customer records path missing"):
            client.import_customers(scenario.config)
        assert tuple(scenario.api.request_targets) == broken_evidence
        assert client.import_customers(corrected) == expected
        assert tuple(scenario.api.request_targets[1:]) == corrected_evidence


def test_versioned_http_contract(version_fixture):
    scenario, expected = version_fixture
    opener = build_opener(ProxyHandler({}))
    with scenario.api.serve() as base_url:
        for version in ("v1", "v2"):
            with opener.open(f"{base_url}/{version}/customers") as response:
                assert response.status == 200
                assert response.headers.get_content_type() == "application/json"
                page = json.load(response)
            records = {"customers": expected[:2]}
            assert page == (
                records if version == "v1" else {"data": records}
            ) | {"next_cursor": "batch/2 +="}
            for query, error in (
                ("?cursor=unknown", "unknown_cursor"),
                ("?extra=value", "invalid_query"),
                ("?cursor=a&cursor=b", "invalid_query"),
            ):
                with pytest.raises(HTTPError) as raised:
                    opener.open(f"{base_url}/{version}/customers{query}")
                with raised.value as response:
                    assert response.code == 400
                    assert json.load(response) == {"error": error}
        with pytest.raises(HTTPError) as raised:
            opener.open(f"{base_url}/v3/customers")
        with raised.value as response:
            assert response.code == 404
            assert json.load(response) == {"error": "unknown_path"}
