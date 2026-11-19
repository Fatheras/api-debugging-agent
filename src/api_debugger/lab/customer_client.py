"""Configurable HTTP pagination client for the synthetic customer contract."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from copy import deepcopy
from typing import Literal
from urllib.parse import urlencode
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, OpenerDirector, ProxyHandler, Request, build_opener

from pydantic import BaseModel, ConfigDict, Field


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def local_opener():
    return build_opener(ProxyHandler({}), NoRedirects())


class PaginationConfig(BaseModel):
    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    continuation_token_field: str = Field(min_length=1)
    api_version: Literal["v1", "v2"] = "v1"
    records_path: str = Field(
        default="customers", max_length=128,
        pattern=r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$",
    )
    cursor_parameter: str = Field(default="cursor", min_length=1)
    max_requests: int = Field(default=3, gt=0, le=100)
    timeout_seconds: float = Field(default=2, gt=0, le=10)


class EventSyncConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    event_type: str = Field(min_length=1, max_length=128)
    pagination: PaginationConfig = Field(default_factory=lambda: PaginationConfig(
        continuation_token_field="next_cursor",
    ))


@dataclass(frozen=True)
class EventSyncResult:
    customers: list[dict]
    received_events: list[dict]
    delivery_receipts: list[dict]
    consumed_event_ids: tuple[str, ...]


@dataclass(frozen=True)
class CustomerClient:
    base_url: str
    before_request: Callable[[float], float] | None = None
    observe_page: Callable[[str | None, object], None] | None = None

    def open_request(self, opener: OpenerDirector, request: str | Request, timeout: float):
        if self.before_request is not None:
            timeout = self.before_request(timeout)
        return opener.open(request, timeout=timeout)

    def customer_page_url(self, config: PaginationConfig, cursor: str | None, cursor_parameter: str) -> str:
        url = f"{self.base_url}/{config.api_version}/customers"
        if cursor is not None:
            url += "?" + urlencode({cursor_parameter: cursor})
        return url

    def probe_customer_page(self, config: PaginationConfig, cursor: str | None) -> int:
        """Send one documented list request and observe the status without reading a body."""
        url = self.customer_page_url(config, cursor, "cursor")
        try:
            with self.open_request(local_opener(), url, config.timeout_seconds) as response:
                return response.status
        except HTTPError as exc:
            exc.close()
            return exc.code

    def sync_customer_events(self, config: EventSyncConfig) -> EventSyncResult:
        """Import a fresh snapshot and consume one batch in an isolated output.

        The server validates the subscription. Delivery receipts indicate
        transport delivery; consumed IDs are recorded only after applying data.
        """
        customers = {
            customer["id"]: customer
            for customer in self.import_customers(config.pagination)
        }
        opener = local_opener()

        def post(path: str, payload: dict) -> dict:
            request = Request(
                self.base_url + path, data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with self.open_request(opener, request, config.pagination.timeout_seconds) as response:
                return json.load(response)

        subscription = post("/v1/subscriptions", {"event_type": config.event_type})
        delivery = post("/v1/event-deliveries", {"subscription_id": subscription["id"]})
        consumed = []
        for event in delivery["events"]:
            if event["type"] not in ("customer.created", "customer.updated"):
                raise ValueError("unsupported customer event")
            record = event["data"]
            if event["type"] == "customer.updated" and record["id"] not in customers:
                raise ValueError("updated customer missing from snapshot")
            customers[record["id"]] = deepcopy(record)
            consumed.append(event["id"])
        return EventSyncResult(
            customers=list(customers.values()), received_events=delivery["events"],
            delivery_receipts=delivery["receipts"], consumed_event_ids=tuple(consumed),
        )

    def import_customers(self, config: PaginationConfig) -> list[dict]:
        """Import each response's records, following only the configured field.

        A missing continuation field means end-of-results, reproducing the
        one-page defect. A request cap bounds malformed/cyclic pagination.
        """
        # Local lab traffic must not depend on host proxy configuration.
        opener = local_opener()
        customers = []
        cursor = None
        for _ in range(config.max_requests):
            url = self.customer_page_url(config, cursor, config.cursor_parameter)
            with self.open_request(opener, url, config.timeout_seconds) as response:
                page = json.load(response)
            if self.observe_page is not None:
                self.observe_page(cursor, page)
            records = page
            for key in config.records_path.split("."):
                if not isinstance(records, dict) or key not in records:
                    raise ValueError("customer records path missing")
                records = records[key]
            if not isinstance(records, list) or any(
                not isinstance(record, dict) for record in records
            ):
                raise ValueError("customer records must be an array of objects")
            customers.extend(records)
            cursor = page.get(config.continuation_token_field)
            if cursor is None:
                return customers
            if not isinstance(cursor, str) or not cursor:
                raise ValueError("invalid continuation token")
        raise RuntimeError("pagination request ceiling exhausted")
