"""Policy versions, audit history, setup checks and workloads."""

import unittest
from concurrent.futures import ThreadPoolExecutor

try:
    from fastapi.testclient import TestClient
except ModuleNotFoundError:
    raise unittest.SkipTest("The control extra is not installed") from None

from packages.core.policy import DEFAULT_POLICY, SQL_READS
from tests.support import requires_database
from tests.test_api_app import ORIGIN, ApiCase, assert_problem


@requires_database
class PolicyTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.path = f"/v1/repos/{self.repo.repo_id}/policy"

    def put(self, version: str | None, **changes):
        body = {"document": DEFAULT_POLICY, "enforcement": "enforced", "live_cap_nano_usd": 0,
                "artifact_retention_days": 30, "reason_code": "tighten", **changes}
        extra = {} if version is None else {"If-Match": version}
        return self.client.put(self.path, headers=self.headers("owner", **extra), json=body)

    def test_update_appends_approves_and_audits(self):
        current = self.get(self.path, "reader")
        self.assertEqual((current.json()["version"], current.headers["etag"]), (1, '"1"'))
        response = self.put('"1"')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((response.json()["version"], response.headers["etag"]), (2, '"2"'))
        self.assertEqual(self.get(self.path).json()["artifact_retention_days"], 30)
        first = self.get(f"{self.path}/versions?limit=1").json()
        rest = self.get(f"{self.path}/versions?limit=1&cursor={first['next_cursor']}").json()
        self.assertEqual([first["items"][0]["version"], rest["items"][0]["version"]], [2, 1])
        self.assertIsNone(rest["next_cursor"])
        events = self.get(f"/v1/audit?repo_id={self.repo.repo_id}").json()["items"]
        self.assertEqual(
            (events[0]["action"], events[0]["reason_code"], events[0]["actor_github_user_id"]),
            ("policy.approved", "tighten", 11),
        )

    def test_preconditions_and_validation(self):
        assert_problem(self, self.put(None), 428, "if_match_required")
        body = assert_problem(self, self.put('"7"'), 409, "policy_version_stale")
        self.assertEqual(body["current_version"], 1)
        bad = {"schema": 1, "budgets": {}, "sneaky-field": 1}
        response = self.put('"1"', document=bad)
        assert_problem(self, response, 422, "invalid_policy")
        self.assertNotIn("sneaky", response.text)
        huge = {**DEFAULT_POLICY, "budgets": {**DEFAULT_POLICY["budgets"], SQL_READS: {"maximum": 1.5, "minimum_increase": 1}}}
        assert_problem(self, self.put('"1"', document=huge), 422, "invalid_policy")
        assert_problem(self, self.put('"1"', live_cap_nano_usd=1), 422, "live_traffic_unavailable")
        assert_problem(self, self.put('"1"', artifact_retention_days=91), 422, "invalid_request")
        self.assertEqual(self.get(self.path).json()["version"], 1)

    def test_if_match_admits_one_of_two_concurrent_writers(self):
        headers = self.headers("owner", **{"If-Match": '"1"'})
        body = {"document": DEFAULT_POLICY, "enforcement": "advisory", "live_cap_nano_usd": 0,
                "artifact_retention_days": 14, "reason_code": "race"}

        def send(_):
            return TestClient(self.app, base_url=ORIGIN).put(self.path, headers=headers, json=body)

        with ThreadPoolExecutor(4) as pool:
            statuses = sorted(response.status_code for response in pool.map(send, range(4)))
        self.assertEqual(statuses, [200, 409, 409, 409])

    def test_setup_names_what_is_missing(self):
        path = f"/v1/repos/{self.repo.repo_id}/setup"
        body = self.get(path, "reader").json()
        self.assertEqual((body["runner"]["ok"], body["runner"]["code"]), (False, "runner_offline"))
        self.assertTrue(body["policy"]["ok"] and body["workload"]["ok"] and body["installation"]["ok"])
        runner = self.seed_runner(self.repo.org_id)
        for age, ok in (("1 minute", True), ("3 minutes", False)):
            with self.tx() as sql:
                sql("UPDATE proofmerge.runners SET last_seen_at = now() - CAST(:age AS interval) WHERE id = :id",
                    age=age, id=runner)
            self.assertEqual(self.get(path).json()["runner"]["ok"], ok)

    def test_workloads_hide_holdout_labels(self):
        response = self.get(f"/v1/repos/{self.repo.repo_id}/workloads")
        item = response.json()["items"][0]
        self.assertEqual((item["key"], item["is_default"], item["kind"]), ("bundled-lab", True, "bundled-lab"))
        self.assertEqual(item["cases"][0]["key"], "orders-20")
        self.assertNotIn("holdout", response.text)
