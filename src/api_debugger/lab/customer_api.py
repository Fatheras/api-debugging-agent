"""Synthetic versioned customer API; fixture data contains no grading oracle."""

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

EVENT_CATALOG = {
    "customer.created": "A new customer; data contains the full customer record.",
    "customer.updated": "An existing customer changed; data contains the full customer record.",
}


@dataclass
class CustomerAPI:
    """Executable pages keyed by incoming cursor; None selects the first page."""

    pages: Mapping[str | None, dict]
    events: list[dict] = field(default_factory=list)
    subscriptions: dict[str, str] = field(default_factory=dict, init=False)
    delivery_receipts: list[dict] = field(default_factory=list, init=False)
    request_targets: list[str] = field(default_factory=list, init=False)

    @contextmanager
    def serve(self) -> Iterator[str]:
        """Bind an ephemeral loopback port and stop the server on every exit path."""
        api = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                api.request_targets.append(self.path)
                request = urlsplit(self.path)
                query = parse_qs(request.query, keep_blank_values=True)
                if request.path == "/v1/event-types":
                    if query:
                        self.send_json(400, {"error": "invalid_query"})
                    else:
                        self.send_json(200, {"event_types": [
                            {"name": name, "description": description}
                            for name, description in EVENT_CATALOG.items()
                        ]})
                    return
                if request.path not in ("/v1/customers", "/v2/customers"):
                    self.send_json(404, {"error": "unknown_path"})
                    return
                if set(query) - {"cursor"} or any(
                    len(values) != 1 for values in query.values()
                ):
                    self.send_json(400, {"error": "invalid_query"})
                    return
                cursor = query["cursor"][0] if "cursor" in query else None
                if cursor not in api.pages:
                    self.send_json(400, {"error": "unknown_cursor"})
                    return
                page = api.pages[cursor]
                if request.path == "/v2/customers":
                    page = {
                        "data": {"customers": page["customers"]},
                        "next_cursor": page["next_cursor"],
                    }
                self.send_json(200, page)

            def do_POST(self) -> None:
                api.request_targets.append(self.path)
                request = urlsplit(self.path)
                if request.path not in ("/v1/subscriptions", "/v1/event-deliveries"):
                    self.send_json(404, {"error": "unknown_path"})
                    return
                if request.query:
                    self.send_json(400, {"error": "invalid_query"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 4096:
                        raise ValueError
                    if self.headers.get_content_type() != "application/json":
                        raise ValueError
                    payload = json.loads(self.rfile.read(length))
                except (ValueError, UnicodeDecodeError):
                    self.send_json(400, {"error": "invalid_body"})
                    return
                key = "event_type" if request.path == "/v1/subscriptions" else "subscription_id"
                if (
                    not isinstance(payload, dict) or set(payload) != {key}
                    or not isinstance(payload[key], str)
                ):
                    self.send_json(400, {"error": "invalid_body"})
                    return
                if key == "event_type":
                    event_type = payload[key]
                    if event_type not in EVENT_CATALOG:
                        self.send_json(400, {"error": "unknown_event_type"})
                        return
                    subscription_id = f"sub-{len(api.subscriptions) + 1}"
                    api.subscriptions[subscription_id] = event_type
                    self.send_json(201, {"id": subscription_id, "event_type": event_type})
                    return
                subscription_id = payload[key]
                if subscription_id not in api.subscriptions:
                    self.send_json(404, {"error": "unknown_subscription"})
                    return
                delivered_ids = {
                    receipt["event_id"] for receipt in api.delivery_receipts
                    if receipt["subscription_id"] == subscription_id
                }
                events = [
                    event for event in api.events
                    if event["type"] == api.subscriptions[subscription_id]
                    and event["id"] not in delivered_ids
                ]
                receipts = [
                    {"id": f"delivery-{subscription_id}-{event['id']}",
                     "subscription_id": subscription_id, "event_id": event["id"],
                     "status": "delivered"}
                    for event in events
                ]
                api.delivery_receipts.extend(receipts)
                self.send_json(200, {"events": events, "receipts": receipts})

            def send_json(self, status: int, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                # Synthetic requests are observed through request_targets.
                pass

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.01},
                daemon=True,
            )
            thread.start()
            try:
                yield f"http://127.0.0.1:{server.server_port}"
            finally:
                server.shutdown()
                thread.join(timeout=2)
