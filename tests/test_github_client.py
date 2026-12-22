"""Client behaviour against a stateful fake GitHub that other worker tests reuse."""

import json
import re
import unittest
from datetime import UTC, datetime

try:
    import httpx
    import jwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
except ModuleNotFoundError:
    raise unittest.SkipTest("The worker dependencies are not installed") from None

from services.worker.github import (
    API_VERSION,
    PERMISSIONS,
    AuthError,
    GitHubApp,
    GitHubError,
    NotFound,
    RateLimited,
    Target,
    Transient,
    api_url,
)

APP_ID = 4242
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PRIVATE_KEY = _KEY.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
).decode()


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


class FakeGitHub:
    """Enough of the REST API to hold pull requests and check runs, with injectable faults."""

    def __init__(self):
        self.clock = Clock()
        self.pulls: dict[tuple[str, int], dict] = {}
        self.checks: dict[int, dict] = {}
        self.requests: list[httpx.Request] = []
        self.revoked: set[int] = set()
        self.faults: list[tuple[str, str, object]] = []
        self.hooks: list[tuple[str, str, object]] = []
        self.lose_create_response = False
        self.merge_base = "b" * 40

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))

    def app(self) -> GitHubApp:
        client = self.client()
        return GitHubApp(APP_ID, PRIVATE_KEY, client, clock=self.clock)

    def open_pull(self, full_name, number, repository_id, head, *, base="c" * 40, state="open",
                  head_repository_id=None, author="octocat"):
        self.pulls[(full_name, number)] = {
            "state": state,
            "user": {"login": author},
            "base": {"sha": base, "ref": "main", "repo": {"id": repository_id}},
            "head": {"sha": head, "ref": "topic", "repo": {"id": head_repository_id or repository_id}},
        }

    def fail(self, method, pattern, *responses):
        """Answer the next matching requests with these responses or raise these errors."""
        self.faults.extend((method, pattern, response) for response in responses)

    def before(self, method, pattern, action):
        """Run an action once, while the next matching request is in flight."""
        self.hooks.append((method, pattern, action))

    def calls(self, method, pattern):
        return [r for r in self.requests if r.method == method and re.search(pattern, r.url.path)]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        method, path = request.method, request.url.path
        for hook in list(self.hooks):
            if hook[0] == method and re.search(hook[1], path):
                self.hooks.remove(hook)
                hook[2]()
        for fault in list(self.faults):
            if fault[0] == method and re.search(fault[1], path):
                self.faults.remove(fault)
                if isinstance(fault[2], Exception):
                    raise fault[2]
                return fault[2]
        body = json.loads(request.content) if request.content else {}
        if match := re.fullmatch(r"/app/installations/(\d+)/access_tokens", path):
            if int(match[1]) in self.revoked:
                return httpx.Response(404, json={"message": "Not Found"})
            expires = datetime.fromtimestamp(self.clock() + 3600, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            return httpx.Response(201, json={"token": f"token-{len(self.requests)}", "expires_at": expires})
        repo, rest = re.fullmatch(r"/repos/([^/]+/[^/]+)(/.*)", path).groups()
        if match := re.fullmatch(r"/pulls/(\d+)", rest):
            pull = self.pulls.get((repo, int(match[1])))
            return httpx.Response(200, json=pull) if pull else httpx.Response(404, json={})
        if rest.startswith("/compare/"):
            return httpx.Response(200, json={"merge_base_commit": {"sha": self.merge_base}})
        if match := re.fullmatch(r"/commits/(\w+)/check-runs", rest):
            runs = [
                run for run in self.checks.values()
                if run["repo"] == repo and run["head_sha"] == match[1]
                and run["name"] == request.url.params["check_name"]
            ]
            return httpx.Response(200, json={"total_count": len(runs), "check_runs": runs})
        if rest == "/check-runs" and method == "POST":
            check_id = 1000 + len(self.checks)
            self.checks[check_id] = {"id": check_id, "repo": repo, "conclusion": None, **body}
            if self.lose_create_response:
                self.lose_create_response = False
                raise httpx.ReadTimeout("lost response", request=request)
            return httpx.Response(201, json=self.checks[check_id])
        if match := re.fullmatch(r"/check-runs/(\d+)", rest):
            self.checks[int(match[1])].update(body)
            return httpx.Response(200, json=self.checks[int(match[1])])
        return httpx.Response(404, json={})


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.github = FakeGitHub()
        self.app = self.github.app()
        self.target = Target(7, 99, "acme/shop")
        self.github.open_pull("acme/shop", 3, 99, "a" * 40)

    def test_jwt_is_short_lived_rs256_for_the_app(self):
        public = _KEY.public_key()
        token = self.app.app_jwt()
        self.assertEqual(jwt.get_unverified_header(token)["alg"], "RS256")
        claims = jwt.decode(token, public, algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})
        now = int(self.github.clock())
        self.assertEqual(claims, {"iss": str(APP_ID), "iat": now - 60, "exp": now + 540})

    def test_tokens_are_scoped_cached_and_refreshed_early(self):
        self.app.pull_request(self.target, 3)
        self.app.pull_request(self.target, 3)
        requests = self.github.calls("POST", "access_tokens")
        self.assertEqual(len(requests), 1)
        self.assertEqual(json.loads(requests[0].content), {"repository_ids": [99], "permissions": PERMISSIONS})
        self.github.clock.now += 3600 - 299
        self.app.pull_request(self.target, 3)
        self.assertEqual(len(self.github.calls("POST", "access_tokens")), 2)
        call = self.github.calls("GET", "/pulls/")[0]
        self.assertEqual(call.headers["x-github-api-version"], API_VERSION)
        self.assertEqual(call.headers["accept"], "application/vnd.github+json")

    def test_pull_request_reports_forks_including_deleted_ones(self):
        self.assertFalse(self.app.pull_request(self.target, 3).fork)
        self.github.open_pull("acme/shop", 4, 99, "d" * 40, head_repository_id=5)
        self.assertTrue(self.app.pull_request(self.target, 4).fork)
        self.github.pulls[("acme/shop", 4)]["head"]["repo"] = None
        self.assertTrue(self.app.pull_request(self.target, 4).fork)
        self.assertEqual(self.app.merge_base(self.target, "c" * 40, "d" * 40), "b" * 40)

    def test_errors_are_typed_and_rate_limits_are_honoured(self):
        now = self.github.clock.now
        cases = [
            (httpx.Response(404), NotFound, None),
            (httpx.Response(401), AuthError, None),
            (httpx.Response(403, json={"message": "no access"}), AuthError, None),
            (httpx.Response(422), GitHubError, None),
            (httpx.Response(502), Transient, None),
            (httpx.ConnectTimeout("slow"), Transient, None),
            (httpx.Response(200, content=b"<html>"), Transient, None),
            (httpx.Response(200, content=b"x" * (5 * 1024 * 1024 + 1)), Transient, None),
            (httpx.Response(429, headers={"retry-after": "30"}), RateLimited, 30),
            (httpx.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(now) + 90)}),
             RateLimited, 90),
            (httpx.Response(403, json={"message": "You exceeded a secondary rate limit"}), RateLimited, 60),
        ]
        for response, expected, retry_after in cases:
            with self.subTest(expected=expected.__name__):
                github = FakeGitHub()
                github.fail("GET", "/pulls/", response)
                with self.assertRaises(expected) as caught:
                    github.app().pull_request(self.target, 3)
                self.assertIs(type(caught.exception), expected)
                self.assertNotIn("token-", str(caught.exception))
                if retry_after:
                    self.assertEqual(caught.exception.retry_after, retry_after)

    def test_a_limited_installation_is_not_called_until_the_wait_ends(self):
        self.github.fail("GET", "/pulls/", httpx.Response(429, headers={"retry-after": "30"}))
        with self.assertRaises(RateLimited):
            self.app.pull_request(self.target, 3)
        sent = len(self.github.requests)
        with self.assertRaises(RateLimited):
            self.app.pull_request(self.target, 3)
        self.assertEqual(len(self.github.requests), sent)
        self.github.clock.now += 31
        self.assertEqual(self.app.pull_request(self.target, 3).state, "open")

    def test_only_https_or_loopback_api_urls(self):
        self.assertEqual(api_url("https://github.example/api/v3/"), "https://github.example/api/v3")
        self.assertEqual(api_url("http://127.0.0.1:9000"), "http://127.0.0.1:9000")
        for value in ("http://github.example", "ftp://x", "https://user@github.example", "https://h/?a=1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                api_url(value)
        with self.assertRaises(GitHubError):
            self.app.pull_request(Target(7, 99, "acme/../other"), 3)
