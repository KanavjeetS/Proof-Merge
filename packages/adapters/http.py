"""Bounded HTTP client and loopback server for the bundled lab."""

import json
from collections.abc import Callable
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

_MAX_BODY_BYTES = 32_768
_HTTP_TIMEOUT = 2


def observe_json(
    serve: Callable[[], tuple[int, object]], path: str
) -> tuple[int, object] | None:
    """Return an observed status and a JSON body, or None on transport failure."""

    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            self.request.settimeout(_HTTP_TIMEOUT)
            super().setup()

        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            if self.path != path:
                self.send_error(404)
                return

            status, body = serve()
            payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    try:
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            server.timeout = _HTTP_TIMEOUT
            worker = Thread(target=server.handle_request, daemon=True)
            worker.start()
            client = HTTPConnection(
                "127.0.0.1", server.server_port, timeout=_HTTP_TIMEOUT
            )
            try:
                client.request("GET", path)
                response = client.getresponse()
                payload = response.read(_MAX_BODY_BYTES + 1)
                if len(payload) > _MAX_BODY_BYTES:
                    return None
                return response.status, json.loads(payload)
            finally:
                client.close()
                worker.join(_HTTP_TIMEOUT)
    except (OSError, HTTPException, UnicodeError, json.JSONDecodeError):
        return None
