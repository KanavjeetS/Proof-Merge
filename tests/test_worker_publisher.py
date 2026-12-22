import unittest
from concurrent.futures import ThreadPoolExecutor

try:
    import httpx
    import jwt  # noqa: F401
    import sqlalchemy  # noqa: F401
except ModuleNotFoundError:
    raise unittest.SkipTest("The worker dependencies are not installed") from None

from services.worker.publisher import MAX_ATTEMPTS, Publisher
from tests.support import requires_database
from tests.test_worker_intake import HEAD, NEXT_HEAD, WorkerCase


@requires_database
class PublisherTests(WorkerCase):
    def setUp(self):
        super().setUp()
        self.receive(action="opened")
        self.drain(self.intake.process_next)
        self.run_id = self.runs()[0]["id"]

    def publish(self):
        self.due()
        return self.drain(self.publisher.deliver_next)

    def check(self):
        self.assertEqual(len(self.github.checks), 1)
        return next(iter(self.github.checks.values()))

    def test_queued_then_completed_on_one_check(self):
        self.publish()
        check = self.check()
        external_id = str(self.table("check_runs")[0]["external_id"])
        self.assertEqual((check["status"], check["external_id"], check["name"]), ("queued", external_id, "ProofMerge"))
        self.assertEqual(check["details_url"], f"https://proofmerge.test/runs/{self.run_id}")
        self.assertEqual(self.table("check_runs")[0]["github_check_id"], check["id"])
        self.finish(self.run_id)
        self.publish()
        self.assertEqual(self.check()["conclusion"], "success")
        self.assertTrue(all(row["delivered_at"] for row in self.table("publication_outbox")))

    def test_a_lost_create_response_never_makes_a_second_check(self):
        self.github.lose_create_response = True
        self.publish()
        row = self.table("publication_outbox")[0]
        self.assertEqual((row["delivered_at"], row["last_error_code"]), (None, "github_transient"))
        self.publish()
        self.assertEqual(len(self.github.calls("POST", "/check-runs$")), 1)
        self.assertEqual(self.table("check_runs")[0]["github_check_id"], self.check()["id"])
        self.assertIsNone(self.table("publication_outbox")[0]["last_error_code"])

    def test_racing_publishers_create_one_check(self):
        self.finish(self.run_id)
        other = Publisher(self.engine("proofmerge_worker"), self.repo.org_id, self.app, "https://proofmerge.test")
        raced = []
        self.github.before("POST", "/check-runs$", lambda: raced.append(other.deliver_next()))
        self.drain(self.publisher.deliver_next)
        self.assertEqual(raced, [False], "A comparison is delivered by one worker at a time")
        self.due()
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(self.drain, (self.publisher.deliver_next, other.deliver_next)))
        self.assertEqual(self.check()["conclusion"], "success")

    def test_a_stale_queued_intent_cannot_overwrite_the_result(self):
        self.finish(self.run_id)
        with self.tx() as sql:
            sql("UPDATE proofmerge.publication_outbox SET available_at = now() + interval '1 hour' "
                "WHERE org_id = :org AND event_kind = 'check_queued'", org=self.repo.org_id)
        self.drain(self.publisher.deliver_next)
        self.publish()
        self.assertEqual((self.check()["status"], self.check()["conclusion"]), ("completed", "success"))
        self.assertEqual(self.github.calls("PATCH", "/check-runs/"), [])

    def test_a_head_that_moved_before_publication_cannot_pass(self):
        self.finish(self.run_id)
        self.open_pull(NEXT_HEAD)
        self.publish()
        self.assertEqual(self.check()["conclusion"], "cancelled")

    def test_a_newer_attempt_withdraws_the_older_pass(self):
        self.finish(self.run_id)
        with self.tx() as sql:
            sql("INSERT INTO proofmerge.runs (org_id, repo_id, comparison_id, attempt, parent_run_id) "
                "SELECT org_id, repo_id, comparison_id, 2, id FROM proofmerge.runs WHERE id = :id", id=self.run_id)
        self.publish()
        self.assertEqual(self.check()["conclusion"], "cancelled")

    def test_the_head_must_be_readable_before_a_success(self):
        self.finish(self.run_id)
        self.github.fail("GET", "/pulls/", httpx.Response(500))
        self.publish()
        self.assertEqual(self.github.checks, {})
        self.publish()
        self.assertEqual(self.check()["conclusion"], "success")
        self.assertEqual(self.check()["head_sha"], HEAD)

    def test_rate_limited_delivery_waits_and_does_not_rerun_work(self):
        self.github.fail("POST", "/check-runs$", httpx.Response(403, headers={
            "x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(self.github.clock()) + 2000)}))
        self.publisher.deliver_next()
        row = self.rows("SELECT EXTRACT(EPOCH FROM available_at - now()) AS wait, last_error_code, delivered_at "
                        "FROM proofmerge.publication_outbox WHERE org_id = :org", org=self.repo.org_id)[0]
        self.assertGreater(row["wait"], 1900)
        self.assertEqual((row["last_error_code"], row["delivered_at"]), ("github_rate_limited", None))
        self.assertFalse(self.publisher.deliver_next())
        self.github.clock.now += 2001
        self.publish()
        self.assertEqual((len(self.runs()), self.check()["status"]), (1, "queued"))

    def test_permanent_rejection_is_abandoned_with_an_audit_event(self):
        self.github.fail("POST", "/check-runs$", httpx.Response(422))
        with self.tx() as sql:
            sql("UPDATE proofmerge.publication_outbox SET attempts = :n WHERE org_id = :org",
                n=MAX_ATTEMPTS - 1, org=self.repo.org_id)
        self.publisher.deliver_next()
        row = self.table("publication_outbox")[0]
        self.assertEqual(row["last_error_code"], "abandoned_github_rejected")
        self.assertIsNotNone(row["delivered_at"])
        self.assertEqual(self.table("audit_events")[0]["action"], "publication.abandoned")

    def test_a_revoked_installation_is_not_called(self):
        with self.tx() as sql:
            sql("UPDATE proofmerge.installations SET revoked_at = now() WHERE id = :id", id=self.repo.installation_id)
        sent = len(self.github.requests)
        self.publish()
        self.assertEqual(len(self.github.requests), sent)
        self.assertEqual(self.table("publication_outbox")[0]["last_error_code"], "installation_revoked")


@requires_database
class EnforcedPublicationTests(WorkerCase):
    enforcement = "enforced"

    def test_the_run_keeps_its_enforced_conclusion(self):
        self.receive()
        self.drain(self.intake.process_next)
        self.finish(self.runs()[0]["id"], "complete", "inconclusive")
        self.drain(self.publisher.deliver_next)
        self.due()
        self.drain(self.publisher.deliver_next)
        self.assertEqual([check["conclusion"] for check in self.github.checks.values()], ["failure"])
