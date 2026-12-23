"""Application shell tests, plus the client fixtures the other API modules share."""

import hashlib
import hmac
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

try:
    import httpx  # noqa: F401
    from fastapi.testclient import TestClient
except ModuleNotFoundError:
    raise unittest.SkipTest("The control extra is not installed") from None

from evals.lab.workloads import lab_evidence
from services.api import openapi
from services.api.app import build_control_app, build_gateway_app
from services.api.context import PublicOrigin
from services.api.pagination import cursor_parameters, encode_cursor
from services.api.problems import Problem
from services.common.database import connect
from services.common.evidence_store import FilesystemStore
from tests.support import FINANCE, MAINTAINER, OWNER, READER, STRANGER, DatabaseTestCase

ORIGIN = "https://proofmerge.test"
UNREACHABLE = "postgresql+psycopg2://nobody@127.0.0.1:1/nothing"
ACTORS = {"owner": OWNER, "maintainer": MAINTAINER, "reader": READER, "finance": FINANCE, "stranger": STRANGER}


def assert_problem(case: unittest.TestCase, response, status: int, code: str) -> dict:
    case.assertEqual(response.status_code, status, response.text)
    case.assertEqual(response.headers["content-type"], "application/problem+json")
    body = response.json()
    case.assertEqual((body["status"], body["code"]), (status, code), body)
    case.assertEqual(body["trace_id"], response.headers["x-request-id"])
    case.assertLessEqual({"type", "title", "detail"}, body.keys())
    return body


class ApiCase(DatabaseTestCase):
    """A control app and a gateway app over real restricted roles, sharing one evidence store."""

    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = FilesystemStore(Path(directory.name) / "evidence")
        self.repo = self.seed_repository()
        self.app = build_control_app(
            engine=self.engine("proofmerge_api"), org_id=self.repo.org_id, public_url=ORIGIN, store=self.store
        )
        self.gateway_app = build_gateway_app(
            engine=self.engine("proofmerge_gateway"), org_id=self.repo.org_id, store=self.store
        )
        self.client = TestClient(self.app, base_url=ORIGIN)
        self.runner_client = TestClient(self.gateway_app, base_url=ORIGIN)
        self._tokens: dict[int, str] = {}
        self.runner_token = uuid4().hex

    def sign_in(self, user_id: int, *, org_id=None, lifetime: str = "1 hour") -> str:
        token = uuid4().hex
        with self.tx() as sql:
            sql("INSERT INTO proofmerge.web_sessions (org_id, token_digest, github_user_id, github_login, created_at, "
                "expires_at) VALUES (:org, :digest, :user, 'someone', now() - interval '1 day', "
                "now() + CAST(:lifetime AS interval))",
                org=org_id or self.repo.org_id, digest=hashlib.sha256(token.encode()).hexdigest(), user=user_id,
                lifetime=lifetime)
        return token

    def headers(self, actor: str | None = "owner", *, key: str | None = None, **extra: str) -> dict:
        """Headers a same-origin browser would send for this actor."""
        if actor is None:
            return {"Origin": ORIGIN, "Idempotency-Key": key or uuid4().hex, **extra}
        user = ACTORS[actor]
        token = self._tokens.setdefault(user, self.sign_in(user))
        return {
            "Cookie": f"__Host-proofmerge={token}",
            "Origin": ORIGIN,
            "X-CSRF-Token": hmac.new(token.encode(), b"csrf", hashlib.sha256).hexdigest(),
            "Idempotency-Key": key or uuid4().hex,
            **extra,
        }

    def get(self, path: str, actor: str | None = "owner", **extra: str):
        return self.client.get(path, headers=self.headers(actor, **extra))

    def post(self, path: str, actor: str | None = "owner", *, body: object = None, key: str | None = None):
        return self.client.post(path, headers=self.headers(actor, key=key), json=body)

    def claim(self) -> dict:
        if not self.rows("SELECT 1 FROM proofmerge.runners WHERE org_id = :org", org=self.repo.org_id):
            self.seed_runner(self.repo.org_id, hashlib.sha256(self.runner_token.encode()).hexdigest())
        response = self.runner_client.post(
            "/v1/runner/leases", headers={"Authorization": f"Bearer {self.runner_token}"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def runner_call(self, lease: dict, action: str, **body: object):
        return self.runner_client.post(
            f"/v1/runner/leases/{lease['run_id']}/{action}",
            headers={"Authorization": f"Bearer {lease['capability']}"},
            json={"generation": lease["generation"], **body},
        )

    def finished_run(self, **seed: object) -> str:
        """Queue a run and complete it through the gateway with the lab's regression."""
        run_id, _, comparison = self.seed_run(self.repo, **seed)
        lease = self.claim()
        self.assertEqual(lease["run_id"], str(run_id))
        response = self.runner_call(
            lease, "complete", outcome="evidence", evidence=lab_evidence(comparison, "orders-20")
        )
        self.assertEqual(response.json(), {"outcome": "completed"}, response.text)
        return str(run_id)


class ShellTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        engine = connect(UNREACHABLE)
        self.addCleanup(engine.dispose)
        web = self.root / "web"
        (web / "assets").mkdir(parents=True)
        (web / "index.html").write_text("<p>app</p>")
        (web / "assets" / "main.js").write_text("run()")
        (self.root / "secret.txt").write_text("top secret")
        store = FilesystemStore(self.root / "evidence")
        self.app = build_control_app(engine=engine, org_id=uuid4(), public_url=ORIGIN, store=store, web_dir=web)
        self.client = TestClient(self.app, base_url=ORIGIN)
        self.gateway = TestClient(build_gateway_app(engine=engine, org_id=uuid4(), store=store), base_url=ORIGIN)

    def test_unknown_routes_and_methods_are_problems(self):
        assert_problem(self, self.client.get("/v1/nothing-here"), 404, "not_found")
        assert_problem(self, self.client.post("/elsewhere"), 404, "not_found")
        assert_problem(self, self.gateway.get("/nothing"), 404, "not_found")
        response = self.client.delete("/v1/session")
        assert_problem(self, response, 405, "method_not_allowed")
        self.assertEqual(response.headers["allow"], "GET")

    def test_unexpected_errors_are_logged_and_hidden(self):
        @self.app.get("/v1/broken")
        def broken() -> None:
            raise RuntimeError("password=hunter2")

        with self.assertLogs("proofmerge.api", "ERROR") as log:
            response = self.client.get("/v1/broken")
        body = assert_problem(self, response, 500, "internal_error")
        self.assertNotIn("hunter2", response.text)
        self.assertIn(body["trace_id"], log.output[0])
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_database_outage_is_a_503(self):
        with self.assertLogs("proofmerge.api", "ERROR"):
            response = self.client.get("/v1/session", headers={"Cookie": "__Host-proofmerge=abc"})
        assert_problem(self, response, 503, "database_unavailable")
        assert_problem(self, self.client.get("/readyz"), 503, "database_unavailable")
        assert_problem(self, self.gateway.get("/readyz"), 503, "database_unavailable")
        self.assertEqual(self.client.get("/healthz").json(), {"status": "ok"})

    def test_bodies_are_limited_by_the_bytes_received(self):
        def chunks(size: int):
            for _ in range(size // 1024):
                yield b"x" * 1024

        for headers in ({}, {"Content-Length": "2"}):
            response = self.client.post("/v1/auth/logout", content=chunks(70 * 1024), headers=headers)
            assert_problem(self, response, 413, "body_too_large")
        path = f"/v1/runner/leases/{uuid4()}/complete"
        assert_problem(self, self.gateway.post("/v1/runner/leases", content=chunks(70 * 1024)), 413, "body_too_large")
        assert_problem(self, self.gateway.post(path, content=chunks(1200 * 1024)), 413, "body_too_large")
        self.assertNotEqual(self.gateway.post(path, content=chunks(200 * 1024)).status_code, 413)

    def test_invalid_input_is_never_echoed(self):
        response = self.gateway.post(
            f"/v1/runner/leases/{uuid4()}/heartbeat", json={"generation": "sneaky-value", "sneaky-field": 1}
        )
        body = assert_problem(self, response, 422, "invalid_request")
        self.assertNotIn("sneaky", response.text)
        self.assertEqual({error["location"] for error in body["errors"]}, {"body.generation", "body"})
        response = self.gateway.post(
            "/v1/runner/leases/sneaky-id/heartbeat", content=b"{sneaky", headers={"Content-Type": "application/json"}
        )
        assert_problem(self, response, 422, "invalid_request")
        self.assertNotIn("sneaky", response.text)

    def test_security_headers(self):
        response = self.client.get("/")
        policy = response.headers["content-security-policy"]
        self.assertIn("script-src 'self';", policy)
        self.assertIn("frame-ancestors 'none'", policy)
        self.assertNotIn("unsafe-inline", policy)
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(response.headers["referrer-policy"], "no-referrer")
        self.assertNotIn("cache-control", response.headers)
        self.assertEqual(self.client.get("/v1/nothing").headers["cache-control"], "no-store")

    def test_static_files_fall_back_to_the_index_and_stay_inside(self):
        self.assertEqual(self.client.get("/assets/main.js").text, "run()")
        for path in ("/", "/runs/123", "/assets/missing.js"):
            self.assertEqual(self.client.get(path).text, "<p>app</p>", path)
        for path in (
            "/..%2fsecret.txt", "/%2e%2e/secret.txt", "/assets/..%2f..%2fsecret.txt", "/..%5csecret.txt",
            f"/{(self.root / 'secret.txt').as_posix()}", "/%2f%2fhost%2fshare", "/a%00b",
        ):
            response = self.client.get(path)
            self.assertNotIn("top secret", response.text, path)
            self.assertIn(response.status_code, (200, 404), path)

    def test_openapi_is_deterministic_current_and_unambiguous(self):
        rendered = openapi.render()
        self.assertEqual(rendered, openapi.render())
        self.assertEqual(rendered, openapi.OUTPUT.read_text("utf-8"), "Run python -m services.api.openapi")
        schema = json.loads(rendered)
        operations = [op["operationId"] for path in schema["paths"].values() for op in path.values()]
        self.assertEqual(len(operations), len(set(operations)))
        self.assertNotIn("HTTPValidationError", rendered)
        self.assertNotIn("/v1/runner/leases", schema["paths"])

    def test_public_origin_and_cursor_rules(self):
        self.assertEqual(PublicOrigin.parse("https://Host.example:443/").origin, "https://host.example")
        local = PublicOrigin.parse("http://127.0.0.1:8000")
        self.assertEqual((local.cookie_name("proofmerge"), local.origin), ("proofmerge", "http://127.0.0.1:8000"))
        for url in ("http://host.example", "https://host.example/app", "ftp://host", "https://user@host"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                PublicOrigin.parse(url)
        self.assertEqual(cursor_parameters(None), {})
        for cursor in ("", "!!", "bm90IGpzb24", "WzEsIDJd", encode_cursor.__name__, "A" * 300, "W10"):
            with self.subTest(cursor=cursor), self.assertRaises(Problem):
                cursor_parameters(cursor)
