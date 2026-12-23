import base64
import hashlib
import unittest
from urllib.parse import parse_qs, urlsplit

try:
    import httpx
    from fastapi.testclient import TestClient
except ModuleNotFoundError:
    raise unittest.SkipTest("The control extra is not installed") from None

from services.api.app import build_control_app
from services.api.context import OAuthClient
from tests.support import OWNER, requires_database
from tests.test_api_app import ORIGIN, ApiCase, assert_problem


@requires_database
class SessionTests(ApiCase):
    def test_session_describes_the_user_and_their_repositories(self):
        body = self.get("/v1/session", "finance").json()
        self.assertEqual(body["user"]["login"], "someone")
        self.assertEqual([(item["id"], item["role"]) for item in body["repositories"]], [(str(self.repo.repo_id), "finance")])
        self.assertEqual(body["csrf_token"], self.headers("finance")["X-CSRF-Token"])
        self.assertEqual(self.get("/v1/session", "stranger").json()["repositories"], [])

    def test_missing_expired_revoked_and_foreign_sessions_are_rejected(self):
        other = self.seed_repository()
        for token in (None, "unknown", self.sign_in(OWNER, lifetime="-1 second"), self.sign_in(OWNER, org_id=other.org_id)):
            headers = {} if token is None else {"Cookie": f"__Host-proofmerge={token}"}
            assert_problem(self, self.client.get("/v1/session", headers=headers), 401, "unauthenticated")
        token = self.sign_in(OWNER)
        with self.tx() as sql:
            sql("UPDATE proofmerge.web_sessions SET revoked_at = now() WHERE org_id = :org", org=self.repo.org_id)
        response = self.client.get("/v1/session", headers={"Cookie": f"__Host-proofmerge={token}"})
        assert_problem(self, response, 401, "unauthenticated")

    def test_mutations_need_the_csrf_token_and_our_origin(self):
        good = self.headers("owner")
        for change in (
            {"X-CSRF-Token": "0" * 64}, {"X-CSRF-Token": ""}, {"Origin": "https://evil.test"},
            {"Origin": "null"}, {"Origin": ""},
        ):
            response = self.client.post("/v1/auth/logout", headers={**good, **change})
            assert_problem(self, response, 403, "csrf_failed")
        without_origin = {name: value for name, value in good.items() if name != "Origin"}
        assert_problem(self, self.client.post("/v1/auth/logout", headers=without_origin), 403, "csrf_failed")

    def test_logout_revokes_the_session(self):
        headers = self.headers("owner")
        response = self.client.post("/v1/auth/logout", headers=headers)
        self.assertEqual(response.status_code, 204)
        self.assertIn('__Host-proofmerge=""', response.headers["set-cookie"])
        assert_problem(self, self.client.get("/v1/session", headers=headers), 401, "unauthenticated")

    def test_sign_in_is_optional(self):
        assert_problem(self, self.client.get("/v1/auth/github/start"), 503, "oauth_not_configured")
        assert_problem(self, self.client.get("/v1/auth/github/callback"), 503, "oauth_not_configured")


@requires_database
class OAuthTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.requests: list[httpx.Request] = []
        self.token_reply = httpx.Response(200, json={"access_token": "ghu_fixture", "token_type": "bearer"})
        self.pages = [[self.repository({"admin": False, "push": True, "pull": True})]]
        self.listing_status = 200
        self.listing_headers: dict[str, str] = {}
        http = httpx.Client(transport=httpx.MockTransport(self.github), timeout=5)
        self.addCleanup(http.close)
        app = build_control_app(
            engine=self.engine("proofmerge_api"), org_id=self.repo.org_id, public_url=ORIGIN, store=self.store,
            oauth_client=OAuthClient("client-id", "client-secret", http),
        )
        self.browser = TestClient(app, base_url=ORIGIN, follow_redirects=False)

    def repository(self, permissions: dict, repo_id: int | None = None) -> dict:
        return {"id": repo_id or self.repo.github_repository_id, "permissions": permissions}

    def github(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/login/oauth/access_token":
            return self.token_reply
        if request.url.path == "/user":
            return httpx.Response(200, json={"id": 4242, "login": "octocat"})
        page = int(request.url.params.get("page", 1))
        headers = dict(self.listing_headers)
        if page < len(self.pages):
            headers["Link"] = f'<{request.url.copy_set_param("page", page + 1)}>; rel="next"'
        return httpx.Response(self.listing_status, headers=headers, json={"repositories": self.pages[page - 1]})

    def sign_in_with_github(self) -> httpx.Response:
        self.browser.cookies.clear()
        start = self.browser.get("/v1/auth/github/start")
        query = parse_qs(urlsplit(start.headers["location"]).query)
        return self.browser.get("/v1/auth/github/callback", params={"code": "the-code", "state": query["state"][0]})

    def role(self) -> list[tuple[str, bool]]:
        rows = self.rows(
            "SELECT role, revoked_at FROM proofmerge.repository_members WHERE org_id = :org AND github_user_id = 4242",
            org=self.repo.org_id,
        )
        return [(row["role"], row["revoked_at"] is None) for row in rows]

    def test_happy_path_uses_pkce_and_creates_a_session(self):
        start = self.browser.get("/v1/auth/github/start")
        query = parse_qs(urlsplit(start.headers["location"]).query)
        self.assertEqual(query["redirect_uri"], [f"{ORIGIN}/v1/auth/github/callback"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertIn("HttpOnly", start.headers["set-cookie"])
        response = self.browser.get("/v1/auth/github/callback", params={"code": "the-code", "state": query["state"][0]})
        self.assertEqual((response.status_code, response.headers["location"]), (303, "/"), response.text)
        exchange = parse_qs(self.requests[0].content.decode())
        challenge = base64.urlsafe_b64encode(hashlib.sha256(exchange["code_verifier"][0].encode()).digest())
        self.assertEqual(query["code_challenge"], [challenge.decode().rstrip("=")])
        self.assertEqual(self.requests[1].headers["authorization"], "Bearer ghu_fixture")
        self.assertEqual(self.requests[1].headers["x-github-api-version"], "2026-03-10")
        cookies = response.headers.get_list("set-cookie")
        session = next(cookie for cookie in cookies if cookie.startswith("__Host-proofmerge="))
        for flag in ("HttpOnly", "Secure", "SameSite=lax", "Max-Age=43200"):
            self.assertIn(flag, session)
        body = self.browser.get("/v1/session").json()
        self.assertEqual(body["user"], {"id": 4242, "login": "octocat"})
        self.assertEqual(body["repositories"][0]["role"], "maintainer")
        stored = self.rows("SELECT * FROM proofmerge.web_sessions WHERE github_user_id = 4242")
        self.assertNotIn("ghu_fixture", str(stored))

    def test_membership_follows_github_access(self):
        for permissions, role in (
            ({"admin": True, "pull": True}, "owner"),
            ({"maintain": True, "pull": True}, "maintainer"),
            ({"triage": True, "pull": True}, "reader"),
        ):
            self.pages = [[self.repository({"pull": True}, 1)], [self.repository(permissions)]]
            self.assertEqual(self.sign_in_with_github().status_code, 303)
            self.assertEqual(self.role(), [(role, True)])
        with self.tx() as sql:
            sql("UPDATE proofmerge.repository_members SET role = 'finance' WHERE github_user_id = 4242")
        self.sign_in_with_github()
        self.assertEqual(self.role(), [("finance", True)])
        self.listing_status = 404
        self.sign_in_with_github()
        self.assertEqual(self.role(), [("finance", False)])
        self.listing_status = 200
        self.sign_in_with_github()
        self.assertEqual(self.role(), [("reader", True)])

    def test_throttling_and_outages_change_no_membership(self):
        self.sign_in_with_github()
        for status, headers in ((403, {"Retry-After": "60"}), (403, {"X-RateLimit-Remaining": "0"}), (500, {})):
            self.listing_status, self.listing_headers = status, headers
            assert_problem(self, self.sign_in_with_github(), 502, "github_unavailable")
            self.assertEqual(self.role(), [("maintainer", True)])

    def test_pagination_never_sends_the_token_elsewhere(self):
        self.listing_headers = {"Link": '<https://evil.test/next>; rel="next"'}
        assert_problem(self, self.sign_in_with_github(), 502, "github_unavailable")
        self.assertNotIn("evil.test", [request.url.host for request in self.requests])

    def test_state_must_match_the_cookie(self):
        start = self.browser.get("/v1/auth/github/start")
        state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        for params in ({"code": "c", "state": "wrong-état"}, {"code": "c"}):
            response = self.browser.get("/v1/auth/github/callback", params=params)
            assert_problem(self, response, 400, "oauth_state_mismatch")
        self.browser.cookies.clear()
        response = self.browser.get("/v1/auth/github/callback", params={"code": "c", "state": state})
        assert_problem(self, response, 400, "oauth_state_mismatch")
        self.assertEqual(self.requests, [])

    def test_provider_errors_are_not_echoed(self):
        start = self.browser.get("/v1/auth/github/start")
        state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        response = self.browser.get("/v1/auth/github/callback", params={"error": "access_denied-xyz", "state": state})
        assert_problem(self, response, 400, "oauth_denied")
        self.assertNotIn("xyz", response.text)
        self.token_reply = httpx.Response(200, json={"error": "bad_verification_code-xyz"})
        response = self.sign_in_with_github()
        assert_problem(self, response, 401, "oauth_rejected")
        self.assertNotIn("xyz", response.text)
        self.token_reply = httpx.Response(200, text="<html>")
        assert_problem(self, self.sign_in_with_github(), 502, "github_unavailable")
        self.assertEqual(self.role(), [])
        self.assertFalse(self.rows("SELECT 1 FROM proofmerge.web_sessions WHERE github_user_id = :u AND org_id = :o",
                                   u=4242, o=self.repo.org_id))
