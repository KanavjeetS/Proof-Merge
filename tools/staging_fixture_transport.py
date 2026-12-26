"""Trusted synthetic fixture transport for the disposable rollback CI job.

Runs the proxy and HTTP client in the same isolated helper container, not on the host.
The request wire protocol accepts only fixed local fixture paths, methods and headers.
"""

from __future__ import annotations

import base64
import http.server
import json
import re
import ssl
import sys
from pathlib import Path

TLS_PORT = 18443
ORIGIN = f"https://127.0.0.1:{TLS_PORT}"
MAX_BODY = 2 * 1024 * 1024
MAX_WIRE = 3 * 1024 * 1024
CERT = Path("/tmp/fixture-cert.pem")  # noqa: S108 - private uid-owned helper tmpfs
KEY = Path("/tmp/fixture-key.pem")  # noqa: S108 - private uid-owned helper tmpfs
HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "content-length",
}
HEADERS = {
    "authorization",
    "origin",
    "x-csrf-token",
    "idempotency-key",
    "x-github-event",
    "x-github-delivery",
    "x-hub-signature-256",
    "content-type",
    "cookie",
}
RESPONSE_HEADERS = {"content-type", "content-security-policy"}
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def route_for(method: str, path: str) -> str:
    """Return an immutable service DNS/port URL; never accepts a URL supplied by the caller."""
    if method == "GET" and path == "/__fixture_gateway_readyz":
        return "http://gateway:8002/readyz"
    if method == "POST" and path == "/v1/github/events":
        return "http://ingress:8001/v1/github/events"
    if method == "POST" and (
        path == "/v1/runner/leases" or re.fullmatch(rf"/v1/runner/leases/{UUID}/(?:heartbeat|complete)", path)
    ):
        return "http://gateway:8002" + path
    if (
        method == "GET"
        and (
            path in {"/", "/readyz", "/v1/session"}
            or re.fullmatch(rf"/v1/repos/{UUID}", path)
            or re.fullmatch(rf"/v1/runs/{UUID}(?:/artifacts/evidence-[0-9a-f]{{32}}\.json)?", path)
        )
    ) or (
        method == "POST"
        and (re.fullmatch(rf"/v1/repos/{UUID}/runs", path) or re.fullmatch(rf"/v1/runs/{UUID}/cancel", path))
    ):
        return "http://api:8000" + path
    raise ValueError("fixture route/method denied")


def unpublished(view: dict) -> bool:
    """Distinguish unbound EXPOSE entries (None) from all real host bindings."""
    host = view["HostConfig"]
    actual = view["NetworkSettings"]["Ports"] or {}
    configured = host["PortBindings"] or {}
    return not any(actual.values()) and not any(configured.values()) and host["PublishAllPorts"] is False


def isolated_routes(ipv4: str, ipv6_interfaces: str) -> bool:
    # Docker internal networks must have no default IPv4 egress route and
    # no IPv6 address except loopback, not merely a disabled flag in Compose.
    rows = ipv4.splitlines()
    if not rows or rows[0].split()[:2] != ["Iface", "Destination"]:
        return False
    return all(len(row.split()) >= 2 and row.split()[1] != "00000000" for row in rows[1:]) and all(
        len(row.split()) == 6 and row.split()[-1] == "lo" for row in ipv6_interfaces.splitlines()
    )


def wire_request(raw: bytes) -> tuple[str, str, dict[str, str], bytes]:
    if len(raw) > MAX_WIRE:
        raise ValueError("fixture request too large")
    data = json.loads(raw)
    if not isinstance(data, dict) or set(data) != {"method", "path", "headers", "body"}:
        raise ValueError("fixture request schema")
    method, path, headers = data["method"], data["path"], data["headers"]
    if not isinstance(method, str) or not isinstance(path, str):
        raise ValueError("fixture request method/path")
    route_for(method, path)
    if not isinstance(headers, dict) or any(
        not isinstance(k, str)
        or k.casefold() not in HEADERS
        or not isinstance(v, str)
        or len(v) > 8192
        or "\r" in v
        or "\n" in v
        for k, v in headers.items()
    ):
        raise ValueError("fixture request headers")
    if len({k.casefold() for k in headers}) != len(headers):
        raise ValueError("duplicate fixture header")
    body = base64.b64decode(data["body"], validate=True)
    if len(body) > MAX_BODY:
        raise ValueError("fixture request body too large")
    return method, path, headers, body


def bounded_bytes(chunks) -> bytes:
    value = bytearray()
    for chunk in chunks:
        value.extend(chunk)
        if len(value) > MAX_BODY:
            raise ValueError("fixture response too large")
    return bytes(value)


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *_args):
        # No cookie, bearer, URL/query or fixture body in logs.
        return

    def forward(self):
        import httpx

        try:
            upstream = route_for(self.command, self.path)
            if self.headers.get("Transfer-Encoding"):
                raise ValueError("chunked fixture request denied")
            n = int(self.headers.get("Content-Length", "0"))
            if n < 0 or n > MAX_BODY:
                raise ValueError("fixture request length")
        except ValueError:
            self.send_error(400)
            return
        # Preserve host and origin; replace untrusted forwarding metadata.
        headers = [
            (k, v)
            for k, v in self.headers.items()
            if k.casefold() not in HOP | {"x-forwarded-proto", "accept-encoding"}
        ]
        headers += [("X-Forwarded-Proto", "https"), ("Accept-Encoding", "identity")]
        try:
            with httpx.Client(trust_env=False, follow_redirects=False, timeout=15) as local:
                with local.stream(self.command, upstream, headers=headers, content=self.rfile.read(n)) as result:
                    body = bounded_bytes(result.iter_raw())
                    self.send_response(result.status_code)
                    for k, v in result.headers.multi_items():
                        if k.casefold() not in HOP:
                            self.send_header(k, v)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
        except (httpx.HTTPError, OSError, ValueError):
            self.send_error(502)

    do_GET = forward
    do_POST = forward


def serve() -> None:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", TLS_PORT), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(CERT, KEY)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()


def request() -> None:
    import httpx

    method, path, headers, body = wire_request(sys.stdin.buffer.read(MAX_WIRE + 1))
    with httpx.Client(base_url=ORIGIN, verify=str(CERT), trust_env=False, follow_redirects=False, timeout=15) as client:
        with client.stream(method, path, headers=headers, content=body) as response:
            result = {
                "status": response.status_code,
                "headers": {k: v for k, v in response.headers.items() if k in RESPONSE_HEADERS},
                "body": base64.b64encode(bounded_bytes(response.iter_bytes())).decode("ascii"),
            }
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    # Only these two operation modes are available inside the helper.
    if sys.argv[1:] == ["serve"]:
        serve()
    elif sys.argv[1:] == ["request"]:
        request()
    else:
        raise SystemExit("invalid fixture transport operation")
