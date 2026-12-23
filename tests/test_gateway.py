"""The runner lifecycle over HTTP under the gateway role."""

import unittest
from uuid import uuid4

try:
    import sqlalchemy  # noqa: F401
except ModuleNotFoundError:
    raise unittest.SkipTest("The control extra is not installed") from None

from evals.lab.workloads import lab_evidence
from tests.support import requires_database
from tests.test_api_app import ApiCase, assert_problem


@requires_database
class GatewayTests(ApiCase):
    def setUp(self):
        super().setUp()
        run_id, _, self.comparison = self.seed_run(self.repo, check=True)
        self.run_id = str(run_id)

    def state(self) -> dict:
        return self.rows("SELECT * FROM proofmerge.runs WHERE id = :id", id=self.run_id)[0]

    def evidence(self, comparison: str | None = None) -> dict:
        return lab_evidence(comparison or self.comparison, "orders-20")

    def test_claim_heartbeat_and_complete(self):
        lease = self.claim()
        self.assertEqual((lease["run_id"], lease["generation"], lease["heartbeat_seconds"]), (self.run_id, 1, 20))
        self.assertEqual(lease["repository"]["github_repository_id"], self.repo.github_repository_id)
        self.assertEqual(lease["comparison_digest"], self.comparison)
        self.assertEqual(lease["workload"]["key"], "bundled-lab")
        self.assertIn("budgets", lease["policy"])
        self.assertNotIn(lease["capability"], str(self.state()))
        self.assertIsNotNone(self.rows("SELECT last_seen_at FROM proofmerge.runners WHERE org_id = :o",
                                       o=self.repo.org_id)[0]["last_seen_at"])
        idle = self.runner_client.post("/v1/runner/leases", headers={"Authorization": f"Bearer {self.runner_token}"})
        self.assertEqual((idle.status_code, idle.content), (204, b""))
        self.assertEqual(self.runner_call(lease, "heartbeat").status_code, 200)
        self.assertEqual(self.state()["state"], "running")
        response = self.runner_call(lease, "complete", outcome="evidence", evidence=self.evidence())
        self.assertEqual(response.json(), {"outcome": "completed"}, response.text)
        self.assertEqual((self.state()["state"], self.state()["verdict"]), ("complete", "fail"))
        repeat = self.runner_call(lease, "complete", outcome="evidence", evidence=self.evidence())
        assert_problem(self, repeat, 409, "lease_lost")
        assert_problem(self, self.runner_call(lease, "heartbeat"), 409, "lease_lost")

    def test_credentials(self):
        lease = self.claim()
        for headers in ({}, {"Authorization": "Basic abc"}, {"Authorization": f"Bearer {uuid4().hex}"}):
            assert_problem(self, self.runner_client.post("/v1/runner/leases", headers=headers), 401, "unauthenticated")
        wrong = {**lease, "capability": uuid4().hex}
        assert_problem(self, self.runner_call(wrong, "heartbeat"), 409, "lease_lost")
        with self.tx() as sql:
            sql("UPDATE proofmerge.runners SET revoked_at = now() WHERE org_id = :org", org=self.repo.org_id)
        response = self.runner_client.post(
            "/v1/runner/leases", headers={"Authorization": f"Bearer {self.runner_token}"}
        )
        assert_problem(self, response, 401, "unauthenticated")
        assert_problem(self, self.runner_call(lease, "heartbeat"), 409, "lease_lost")

    def test_stale_generation_changes_nothing(self):
        lease = self.claim()
        stale = {**lease, "generation": 2}
        assert_problem(self, self.runner_call(stale, "heartbeat"), 409, "lease_lost")
        response = self.runner_call(stale, "complete", outcome="evidence", evidence=self.evidence())
        assert_problem(self, response, 409, "lease_lost")
        with self.tx() as sql:
            sql("UPDATE proofmerge.runs SET lease_expires_at = now() - interval '1 second' WHERE id = :id", id=self.run_id)
        response = self.runner_call(lease, "complete", outcome="evidence", evidence=self.evidence())
        assert_problem(self, response, 409, "lease_lost")
        self.assertEqual(self.state()["state"], "leased")

    def test_invalid_evidence_is_recorded_as_a_failed_attempt(self):
        implausible = self.evidence()
        implausible["environment"] = {"sneaky field": "x"}
        for document in (implausible, self.evidence("f" * 64)):
            with self.tx() as sql:
                sql("UPDATE proofmerge.runs SET available_at = now() - interval '1 second' WHERE id = :id", id=self.run_id)
            lease = self.claim()
            response = self.runner_call(lease, "complete", outcome="evidence", evidence=document)
            assert_problem(self, response, 422, "invalid_evidence")
            self.assertNotIn("sneaky", response.text)
            self.assertEqual(self.state()["state"], "queued")
        self.assertEqual(self.state()["infrastructure_attempts"], 2)
        self.assertEqual(self.rows("SELECT 1 FROM proofmerge.artifacts WHERE run_id = :id", id=self.run_id), [])

    def test_infrastructure_errors_retry_twice_then_fail(self):
        for expected in ("requeued", "requeued", "failed"):
            with self.tx() as sql:
                sql("UPDATE proofmerge.runs SET available_at = now() - interval '1 second' WHERE id = :id", id=self.run_id)
            response = self.runner_call(self.claim(), "complete", outcome="infrastructure_error",
                                        reason_code="guest_unavailable")
            self.assertEqual(response.json(), {"outcome": expected}, response.text)
        self.assertEqual((self.state()["verdict"], self.state()["reason_code"]), ("inconclusive", "guest_unavailable"))
        detail = self.get(f"/v1/runs/{self.run_id}").json()
        self.assertEqual(detail["decision"]["exit_code"], 3)

    def test_cancellation_reaches_the_runner(self):
        lease = self.claim()
        assert_problem(self, self.runner_call(lease, "complete", outcome="cancelled"), 409, "lease_lost")
        self.assertEqual(self.post(f"/v1/runs/{self.run_id}/cancel", "maintainer").status_code, 202)
        assert_problem(self, self.runner_call(lease, "heartbeat"), 409, "cancel_requested")
        self.assertEqual(self.runner_call(lease, "complete", outcome="cancelled").json(), {"outcome": "cancelled"})
        self.assertEqual(self.state()["state"], "cancelled")

    def test_request_shape(self):
        lease = self.claim()
        assert_problem(self, self.runner_call(lease, "complete", outcome="evidence"), 422, "evidence_required")
        response = self.runner_call(lease, "complete", outcome="evidence", evidence={}, verdict="pass")
        assert_problem(self, response, 422, "invalid_request")
        self.assertEqual(self.state()["state"], "leased")


