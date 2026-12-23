"""The role matrix for every browser route, including revoked and foreign resources."""

import unittest
from uuid import uuid4

try:
    import sqlalchemy  # noqa: F401
except ModuleNotFoundError:
    raise unittest.SkipTest("The control extra is not installed") from None

from tests.support import requires_database
from tests.test_api_app import ApiCase, assert_problem

POLICY_UPDATE = {"enforcement": "advisory", "live_cap_nano_usd": 0, "artifact_retention_days": 14,
                 "reason_code": "review"}


@requires_database
class RoleMatrixTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.finished = self.finished_run()
        self.artifact = self.rows("SELECT artifact_key FROM proofmerge.artifacts WHERE run_id = :id",
                                  id=self.finished)[0]["artifact_key"]
        self.queued = str(self.seed_run(self.repo)[0])

    def routes(self):
        """(method, path, body, roles allowed, what a finance member gets)."""
        repo, run = f"/v1/repos/{self.repo.repo_id}", f"/v1/runs/{self.finished}"
        readers = {"owner", "maintainer", "reader"}
        maintainers = {"owner", "maintainer"}
        policy = {**POLICY_UPDATE, "document": self.rows(
            "SELECT document FROM proofmerge.policy_versions WHERE id = :id", id=self.repo.policy_id)[0]["document"]}
        create = {"base": "a" * 40, "head": "b" * 40, "mode": "explicit"}
        return [
            ("GET", repo, None, readers | {"finance"}, 200),
            ("GET", f"{repo}/cost", None, readers | {"finance"}, 200),
            ("GET", f"{repo}/setup", None, readers, 403),
            ("GET", f"{repo}/runs", None, readers, 403),
            ("GET", f"{repo}/policy", None, readers, 403),
            ("GET", f"{repo}/policy/versions", None, readers, 403),
            ("GET", f"{repo}/workloads", None, readers, 403),
            ("GET", f"/v1/audit?repo_id={self.repo.repo_id}", None, {"owner"}, 403),
            ("GET", run, None, readers, 404),
            ("GET", f"{run}/findings/orders-20:sql.select.count", None, readers, 404),
            ("GET", f"{run}/artifacts/{self.artifact}", None, readers, 404),
            ("POST", f"{repo}/runs", create, maintainers, 403),
            ("POST", f"/v1/runs/{self.queued}/cancel", None, maintainers, 404),
            ("POST", f"{run}/replay", None, maintainers, 404),
            ("PUT", f"{repo}/policy", policy, {"owner"}, 403),
        ]

    def call(self, method, path, body, actor):
        extra = {"If-Match": '"1"'} if method == "PUT" else {}
        return self.client.request(method, path, headers=self.headers(actor, **extra), json=body)

    def test_every_route_enforces_its_roles(self):
        for method, path, body, allowed, finance in self.routes():
            with self.subTest(method=method, path=path):
                self.assertEqual(self.call(method, path, body, None).status_code, 401)
                hidden = self.call(method, path, body, "stranger")
                self.assertEqual(hidden.status_code, 404, hidden.text)
                for actor in ("finance", "reader", "maintainer", "owner"):
                    response = self.call(method, path, body, actor)
                    if actor in allowed:
                        self.assertLess(response.status_code, 300, f"{actor}: {response.text}")
                    else:
                        expected = finance if actor == "finance" else 403
                        self.assertEqual(response.status_code, expected, f"{actor}: {response.text}")

    def assert_all_hidden(self):
        for method, path, body, _, _ in self.routes():
            with self.subTest(method=method, path=path):
                response = self.call(method, path, body, "owner")
                self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(self.get("/v1/session").json()["repositories"], [])

    def test_revoked_membership_hides_everything(self):
        with self.tx() as sql:
            sql("UPDATE proofmerge.repository_members SET revoked_at = now() WHERE org_id = :org", org=self.repo.org_id)
        self.assert_all_hidden()

    def test_revoked_repository_hides_everything(self):
        with self.tx() as sql:
            sql("UPDATE proofmerge.repositories SET revoked_at = now() WHERE org_id = :org", org=self.repo.org_id)
        self.assert_all_hidden()

    def test_revoked_installation_hides_everything(self):
        with self.tx() as sql:
            sql("UPDATE proofmerge.installations SET revoked_at = now() WHERE org_id = :org", org=self.repo.org_id)
        self.assert_all_hidden()

    def test_other_organisations_do_not_exist(self):
        other = self.seed_repository()
        run = self.seed_run(other)[0]
        for path in (f"/v1/repos/{other.repo_id}", f"/v1/repos/{other.repo_id}/cost", f"/v1/runs/{run}",
                     f"/v1/audit?repo_id={other.repo_id}"):
            self.assertEqual(self.get(path).status_code, 404, path)
        assert_problem(self, self.post(f"/v1/runs/{run}/cancel"), 404, "run_not_found")
        assert_problem(self, self.get(f"/v1/runs/{uuid4()}"), 404, "run_not_found")
        assert_problem(self, self.get(f"/v1/repos/{uuid4()}"), 404, "repository_not_found")
