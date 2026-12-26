"""Pure unit tests for the disposable rollback fixture transport; never use Docker or network."""

import base64
import json
import unittest

from tools.staging_fixture_transport import (
    MAX_BODY,
    bounded_bytes,
    isolated_routes,
    route_for,
    unpublished,
    wire_request,
)

ID = "12345678-1234-1234-1234-123456789abc"
ROUTE_HEADER = "Iface Destination Gateway Flags RefCnt Use Metric Mask MTU Window IRTT\n"


class FixtureTransportTests(unittest.TestCase):
    def test_exact_service_routes(self):
        for method, path, url in (
            ("GET", "/", "http://api:8000/"),
            ("GET", "/readyz", "http://api:8000/readyz"),
            ("GET", "/__fixture_gateway_readyz", "http://gateway:8002/readyz"),
            ("GET", "/v1/session", "http://api:8000/v1/session"),
            ("GET", f"/v1/repos/{ID}", f"http://api:8000/v1/repos/{ID}"),
            ("POST", f"/v1/repos/{ID}/runs", f"http://api:8000/v1/repos/{ID}/runs"),
            ("GET", f"/v1/runs/{ID}", f"http://api:8000/v1/runs/{ID}"),
            (
                "GET",
                f"/v1/runs/{ID}/artifacts/evidence-{'a' * 32}.json",
                f"http://api:8000/v1/runs/{ID}/artifacts/evidence-{'a' * 32}.json",
            ),
            ("POST", f"/v1/runs/{ID}/cancel", f"http://api:8000/v1/runs/{ID}/cancel"),
            ("POST", "/v1/runner/leases", "http://gateway:8002/v1/runner/leases"),
            ("POST", f"/v1/runner/leases/{ID}/heartbeat", f"http://gateway:8002/v1/runner/leases/{ID}/heartbeat"),
            ("POST", f"/v1/runner/leases/{ID}/complete", f"http://gateway:8002/v1/runner/leases/{ID}/complete"),
            ("POST", "/v1/github/events", "http://ingress:8001/v1/github/events"),
        ):
            with self.subTest(path=path):
                self.assertEqual(route_for(method, path), url)

    def test_prohibit_arbitrary_paths_and_methods(self):
        for method, path in (
            ("GET", "http://outside.invalid/"),
            ("GET", "//outside.invalid"),
            ("GET", "/readyz?redirect=outside.invalid"),
            ("GET", "/v1/runner/leases"),
            ("POST", "/readyz"),
            ("GET", "/v1/github/events"),
            ("GET", "/v1/admin"),
            ("GET", f"/v1/runs/{ID}/artifacts/../../passwd"),
            ("GET", "/v1/repos/bogus"),
            ("GET", f"/v1/runs/{ID}/artifacts/evidence-{'a' * 32}.json%2f"),
            ("GET", "/readyz\r\nHost: outside.invalid"),
            ("CONNECT", "/"),
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                route_for(method, path)

    def test_request_schema_and_header_bounds(self):
        base = {
            "method": "POST",
            "path": "/v1/runner/leases",
            "headers": {"Authorization": "Bearer fixture"},
            "body": base64.b64encode(b"test").decode("ascii"),
        }
        self.assertEqual(
            wire_request(json.dumps(base).encode()),
            ("POST", "/v1/runner/leases", {"Authorization": "Bearer fixture"}, b"test"),
        )
        for header in (
            {"Host": "outside.invalid"},
            {"Transfer-Encoding": "chunked"},
            {"X-Forwarded-Proto": "http"},
            {"Authorization": "a\r\nX-Other: b"},
            {"Cookie": "a" * 8193},
            {"authorization": "a", "Authorization": "b"},
        ):
            with self.subTest(header=list(header)), self.assertRaises(ValueError):
                wire_request(json.dumps({**base, "headers": header}).encode())
        with self.assertRaises(ValueError):
            wire_request(json.dumps({**base, "body": base64.b64encode(b"x" * (MAX_BODY + 1)).decode()}).encode())
        with self.assertRaises(ValueError):
            wire_request(json.dumps({**base, "url": "https://outside.invalid"}).encode())

    def test_response_body_bound(self):
        self.assertEqual(bounded_bytes([b"a", b"b"]), b"ab")
        with self.assertRaises(ValueError):
            bounded_bytes([b"x" * MAX_BODY, b"y"])

    def test_no_port_bindings_accepts_unbound_expose_only(self):
        def view(actual, configured, publish=False):
            return {
                "NetworkSettings": {"Ports": actual},
                "HostConfig": {"PortBindings": configured, "PublishAllPorts": publish},
            }

        self.assertTrue(unpublished(view(None, None)))
        self.assertTrue(unpublished(view({"5432/tcp": None}, {})))
        binding = {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18100"}]}
        self.assertFalse(unpublished(view({}, binding)))
        self.assertFalse(unpublished(view(binding, {})))
        self.assertFalse(unpublished(view({}, {}, True)))

    def test_route_guard_rejects_default_ipv4_and_nonloopback_ipv6(self):
        subnet = "eth0 000011AC 00000000 0001 0 0 0 0000FFFF 0 0 0\n"
        loopback6 = "00000000000000000000000000000001 01 80 10 80 lo\n"
        self.assertTrue(isolated_routes(ROUTE_HEADER + subnet, loopback6))
        self.assertTrue(isolated_routes(ROUTE_HEADER + subnet, ""))
        self.assertFalse(isolated_routes(ROUTE_HEADER + "eth0 00000000 010011AC 0003\n", ""))
        self.assertFalse(isolated_routes(ROUTE_HEADER + subnet, loopback6.replace(" lo", " eth0")))
        self.assertFalse(isolated_routes("", loopback6))
        self.assertFalse(isolated_routes(ROUTE_HEADER + "malformed", ""))
