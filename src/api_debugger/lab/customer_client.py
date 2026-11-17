"""Configurable HTTP pagination client for the synthetic customer contract."""

import json
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener

from pydantic import BaseModel, ConfigDict, Field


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


@dataclass(frozen=True)
class CustomerClient:
    base_url: str

    def import_customers(self, config: PaginationConfig) -> list[dict]:
        """Import each response's records, following only the configured field.

        A missing continuation field means end-of-results, reproducing the
        one-page defect. A request cap bounds malformed/cyclic pagination.
        """
        # Local lab traffic must not depend on host proxy configuration.
        opener = build_opener(ProxyHandler({}))
        customers = []
        cursor = None
        for _ in range(config.max_requests):
            url = f"{self.base_url}/{config.api_version}/customers"
            if cursor is not None:
                url += "?" + urlencode({config.cursor_parameter: cursor})
            with opener.open(url, timeout=config.timeout_seconds) as response:
                page = json.load(response)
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
