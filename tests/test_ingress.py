import asyncio
import hmac
import json
import threading
import unittest
from uuid import UUID

from services.api.webhooks import MAX_WEBHOOK_BYTES

try:
    import httpx
    from fastapi import FastAPI
except ImportError:
    httpx = None
    FastAPI = None

if FastAPI is not None:
    from services.api.ingress import create_ingress

_SECRET = b"fixture-only-secret"
_DELIVERY = "72d3162e-cc78-11e3-81ab-4c9367dc0958"


def _headers(body, event="pull_request"):
    return [
        ("Content-Type", "application/json; charset=utf-8"),
        ("X-Hub-Signature-256", "sha256=" + hmac.digest(_SECRET, body, "sha256").hex()),
        ("X-GitHub-Delivery", _DELIVERY),
        ("X-GitHub-Event", event),
    ]


def _body():
    return json.dumps(
        {
            "action": "synchronize",
            "installation": {"id": 10},
            "repository": {"id": 20},
            "number": 30,
            "pull_request": {
                "number": 30,
                "base": {"repo": {"id": 20}, "ref": "main", "sha": "1" * 40},
                "head": {"repo": {"id": 21}, "ref": "café", "sha": "2" * 40},
            },
        },
        ensure_ascii=False,
        indent=2,
    ).encode()


@unittest.skipUnless(
    httpx is not None and FastAPI is not None, "FastAPI and HTTPX required"
)
class IngressTests(unittest.IsolatedAsyncioTestCase):
    async def _client(self, recorder):
        app = create_ingress(secret=_SECRET, record_delivery=recorder)
        return await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            )
        )

    def _problem(self, response, status, code):
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.headers["content-type"], "application/problem+json")
        body = response.json()
        self.assertEqual(body["status"], status)
        self.assertEqual(body["code"], code)
        trace_id = str(UUID(body["trace_id"]))
        self.assertEqual(trace_id, response.headers["x-request-id"])
        self.assertNotIn("injected-id", response.text)
        self.assertNotIn("internal storage detail", response.text)

    async def test_preserves_body_bytes_and_waits_for_recording_in_worker_thread(self):
        start = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        expected_thread = threading.get_ident()
        calls = []

        def record(delivery):
            calls.append((delivery, threading.get_ident()))
            loop.call_soon_threadsafe(start.set)
            if not release.wait(5):
                raise RuntimeError("fixture commit never released")
            return "recorded"

        client = await self._client(record)
        body = _body()

        async def chunks():
            midpoint = body.index("é".encode()) + 1
            yield body[:midpoint]
            yield body[midpoint:]

        pending = asyncio.create_task(
            client.post("/v1/github/events", content=chunks(), headers=_headers(body))
        )
        try:
            await asyncio.wait_for(start.wait(), timeout=5)
            self.assertFalse(pending.done())
        finally:
            release.set()
            response = await pending
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {"status": "recorded"})
        self.assertEqual(len(calls), 1)
        delivery, worker_thread = calls[0]
        self.assertNotEqual(worker_thread, expected_thread)
        self.assertEqual(str(delivery.delivery_id), _DELIVERY)
        self.assertEqual(delivery.event.head.ref, "café")
        self.assertEqual(delivery.event.head.sha, "2" * 40)

    async def test_acknowledges_duplicate_and_ignored_deliveries(self):
        recorded = []

        def record(delivery):
            recorded.append(delivery)
            return "ignored" if delivery.ignored else "duplicate"

        client = await self._client(record)
        body = _body()
        duplicate = await client.post(
            "/v1/github/events", content=body, headers=_headers(body)
        )
        ignored = await client.post(
            "/v1/github/events", content=b"{}", headers=_headers(b"{}", "ping")
        )
        self.assertEqual(duplicate.status_code, 202)
        self.assertEqual(duplicate.json(), {"status": "duplicate"})
        self.assertEqual(ignored.status_code, 202)
        self.assertEqual(ignored.json(), {"status": "ignored"})
        self.assertEqual(len(recorded), 2)

    async def test_unknown_installation_can_be_ignored_by_recorder(self):
        client = await self._client(lambda delivery: "ignored")
        body = _body()
        result = await client.post(
            "/v1/github/events", content=body, headers=_headers(body)
        )
        self.assertEqual(result.status_code, 202)
        self.assertEqual(result.json(), {"status": "ignored"})

    async def test_rejects_invalid_signatures_and_duplicate_security_headers(self):
        calls = []
        client = await self._client(calls.append)
        body = _body()
        headers = _headers(body)
        changed = await client.post(
            "/v1/github/events", content=body + b" ", headers=headers
        )
        self._problem(changed, 401, "invalid_webhook_signature")
        for name, value in headers[1:]:
            with self.subTest(header=name):
                duplicate = await client.post(
                    "/v1/github/events", content=body, headers=[*headers, (name, value)]
                )
                self._problem(duplicate, 400, "duplicate_webhook_header")
        self.assertEqual(calls, [])

    async def test_rejects_non_json_or_malformed_payload(self):
        calls = []
        client = await self._client(calls.append)
        form = await client.post(
            "/v1/github/events",
            content=b"payload=fixture",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self._problem(form, 415, "unsupported_webhook_media_type")
        malformed = b'{"action":'
        bad_json = await client.post(
            "/v1/github/events", content=malformed, headers=_headers(malformed)
        )
        self._problem(bad_json, 400, "invalid_webhook_payload")
        self.assertEqual(calls, [])

    async def test_stops_streaming_when_size_limit_is_exceeded(self):
        calls = []
        client = await self._client(calls.append)

        async def chunks():
            yield b"x" * MAX_WEBHOOK_BYTES
            yield b"x"
            self.fail("read beyond body limit")

        response = await client.post(
            "/v1/github/events", content=chunks(), headers=_headers(b"")
        )
        self._problem(response, 413, "webhook_body_too_large")
        self.assertEqual(calls, [])

    async def test_fails_safely_on_recorder_error_or_missing_confirmation(self):
        def unavailable(_):
            raise RuntimeError("internal storage detail")

        body = _body()
        for recorder in (unavailable, lambda _: None):
            with self.subTest(recorder=recorder):
                client = await self._client(recorder)
                response = await client.post(
                    "/v1/github/events",
                    content=body,
                    headers=[*_headers(body), ("X-Request-ID", "injected-id")],
                )
                self._problem(response, 503, "webhook_storage_unavailable")
