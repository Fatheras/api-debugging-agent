"""Synthetic versioned customer API; fixture data contains no grading oracle."""

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit


@dataclass
class CustomerAPI:
    """Executable pages keyed by incoming cursor; None selects the first page."""

    pages: Mapping[str | None, dict]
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
