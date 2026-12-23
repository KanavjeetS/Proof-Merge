import unittest
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

try:
    import httpx
    import jwt  # noqa: F401
    import sqlalchemy  # noqa: F401
except ModuleNotFoundError:
    raise unittest.SkipTest("The worker dependencies are not installed") from None

from packages.core.canonical import digest
from services.common.database import organization
from services.worker.intake import MAX_ATTEMPTS, Intake
from services.worker.leases import claim_lease, heartbeat_lease
from services.worker.publisher import Publisher
from tests.support import DatabaseTestCase, requires_database
from tests.test_github_client import FakeGitHub

HEAD, NEXT_HEAD = "1" * 40, "2" * 40


class WorkerCase(DatabaseTestCase):
    """A seeded repository with one open pull request and a worker-role engine."""

    enforcement = "advisory"

    def setUp(self):
        super().setUp()
        self.worker = self.engine("proofmerge_worker")
        self.repo = self.seed_repository(enforcement=self.enforcement)
        self.name = self.rows("SELECT full_name FROM proofmerge.repositories WHERE id = :id",
                              id=self.repo.repo_id)[0]["full_name"]
        self.github = FakeGitHub()
        self.app = self.github.app()
        self.intake = Intake(self.worker, self.repo.org_id, self.app)
        self.publisher = Publisher(self.worker, self.repo.org_id, self.app, "https://proofmerge.test")
        self.open_pull(HEAD)

    def open_pull(self, head, number=5, **options):
        self.github.open_pull(self.name, number, self.repo.github_repository_id, head, **options)

    def receive(self, *, number=5, event="pull_request", action="synchronize", repository_ids=None):
        pull = event == "pull_request"
        with self.tx() as sql:
            sql("INSERT INTO proofmerge.webhook_receipts (delivery_id, org_id, installation_id, github_repository_id, "
                "pull_number, event_name, action, repository_ids) "
                "VALUES (:id, :org, :install, :repo, :pull, :event, :action, :ids)",
                id=uuid4(), org=self.repo.org_id, install=self.repo.installation_id,
                repo=self.repo.github_repository_id if pull else None, pull=number if pull else None,
                event=event, action=action, ids=repository_ids)

    def due(self):
        with self.tx() as sql:
            for table in ("webhook_receipts", "publication_outbox"):
                sql(f"UPDATE proofmerge.{table} SET available_at = now() - interval '1 second' WHERE org_id = :org",
                    org=self.repo.org_id)

    def drain(self, step):
        count = 0
        while step():
            count += 1
            self.assertLess(count, 50)
        return count

    def table(self, name, order="1"):
        return self.rows(f"SELECT * FROM proofmerge.{name} WHERE org_id = :org ORDER BY {order}", org=self.repo.org_id)

    def runs(self):
        return self.table("runs", "created_at, attempt")

    def finish(self, run_id, state="complete", verdict="pass"):
        """Stand in for the gateway: end a run and record its publication intent."""
        coverage = '{"required": 2, "observed": 2}' if state == "complete" else None
        with self.tx() as sql:
            sql("UPDATE proofmerge.runs SET state = :state, verdict = :verdict, coverage = CAST(:coverage AS jsonb), "
                "finished_at = now() WHERE id = :id", state=state, verdict=verdict, coverage=coverage, id=run_id)
            sql("INSERT INTO proofmerge.publication_outbox (org_id, repo_id, comparison_id, run_id, event_kind) "
                "SELECT org_id, repo_id, comparison_id, id, 'check_finalized' FROM proofmerge.runs WHERE id = :id",
                id=run_id)


@requires_database
class IntakeTests(WorkerCase):
    def test_a_pull_request_becomes_one_pinned_run_and_check_intent(self):
        self.open_pull(HEAD, head_repository_id=1234, author="dependabot[bot]")
        self.receive(action="opened")
        self.assertEqual(self.drain(self.intake.process_next), 1)
        comparison = self.table("comparisons")[0]
        self.assertEqual(comparison["manifest"], {
            "schema": 1, "mode": "merge_base", "github_repository_id": self.repo.github_repository_id,
            "base": "b" * 40, "head": HEAD, "target": "c" * 40, "fork": True,
            "workload": comparison["manifest"]["workload"], "policy_version": 1,
            "policy_digest": comparison["manifest"]["policy_digest"], "pairs": 3, "seed": 0,
        })
        self.assertEqual(comparison["digest"], digest(comparison["manifest"]))
        self.assertEqual((comparison["pull_number"], comparison["pull_author"]), (5, "dependabot[bot]"))
        self.assertEqual([(run["state"], run["enforcement"]) for run in self.runs()], [("queued", "advisory")])
        self.assertEqual(len(self.table("check_runs")), 1)
        self.assertEqual([row["event_kind"] for row in self.table("publication_outbox")], ["check_queued"])
        self.assertIsNotNone(self.table("webhook_receipts")[0]["processed_at"])

    def test_duplicate_deliveries_give_one_run_and_one_check(self):
        for _ in range(3):
            self.receive()
        self.drain(self.intake.process_next)
        self.drain(self.publisher.deliver_next)
        self.assertEqual((len(self.runs()), len(self.table("check_runs")), len(self.github.checks)), (1, 1, 1))

    def test_racing_workers_cannot_split_a_pull_request(self):
        self.receive()
        self.receive()
        other = Intake(self.engine("proofmerge_worker"), self.repo.org_id, self.app)
        raced = []
        self.github.before("GET", "/pulls/", lambda: raced.append(other.process_next()))
        self.assertTrue(self.intake.process_next())
        self.assertEqual(raced, [False], "The same pull request must wait for the first claim")
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(self.drain, (self.intake.process_next, other.process_next)))
        self.assertEqual(len(self.runs()), 1)

    def test_a_worker_that_outlives_its_claim_writes_nothing(self):
        self.receive()
        other = Intake(self.engine("proofmerge_worker"), self.repo.org_id, self.app)

        def take_over():
            self.due()
            self.open_pull(NEXT_HEAD)
            other.process_next()
            self.open_pull(HEAD)  # The slow worker still sees the old head.

        self.github.before("GET", "/compare/", take_over)
        self.intake.process_next()
        self.assertEqual([row["head_sha"] for row in self.table("comparisons")], [NEXT_HEAD])

    def test_a_new_head_supersedes_queued_and_active_runs(self):
        self.receive()
        self.drain(self.intake.process_next)
        gateway = self.engine("proofmerge_gateway")
        runner = self.seed_runner(self.repo.org_id)
        with organization(gateway, self.repo.org_id) as connection:
            lease = claim_lease(connection, self.repo.org_id, runner, "c" * 64)
        self.open_pull(NEXT_HEAD)
        self.receive()
        self.drain(self.intake.process_next)
        old, new = self.runs()
        self.assertEqual((old["state"], old["superseded_by_run_id"], old["lease_owner"]), ("superseded", new["id"], None))
        self.assertIsNotNone(old["finished_at"])
        with organization(gateway, self.repo.org_id) as connection:
            self.assertIsNone(heartbeat_lease(connection, lease))
        self.drain(self.publisher.deliver_next)
        conclusions = {check["head_sha"]: check["conclusion"] for check in self.github.checks.values()}
        self.assertEqual(conclusions, {NEXT_HEAD: None}, "A run never shown on GitHub needs no cancelled check")

        self.open_pull("3" * 40)
        self.receive()
        self.drain(self.intake.process_next)
        self.assertEqual([run["state"] for run in self.runs()], ["superseded", "superseded", "queued"])

    def test_a_published_check_is_cancelled_when_only_the_base_moves(self):
        self.receive()
        self.drain(self.intake.process_next)
        self.drain(self.publisher.deliver_next)
        self.github.merge_base = "d" * 40
        self.open_pull(HEAD, base="e" * 40)
        self.receive()
        self.drain(self.intake.process_next)
        self.assertEqual([run["state"] for run in self.runs()], ["superseded", "queued"])
        self.drain(self.publisher.deliver_next)
        checks = [(check["head_sha"], check["conclusion"]) for _, check in sorted(self.github.checks.items())]
        self.assertEqual(checks, [(HEAD, "cancelled"), (HEAD, None)])

    def test_a_returning_head_gets_a_new_linked_attempt_on_the_same_check(self):
        for head in (HEAD, NEXT_HEAD, HEAD):
            self.open_pull(head)
            self.receive()
            self.drain(self.intake.process_next)
            self.drain(self.publisher.deliver_next)
        first = self.runs()[0]
        latest = self.runs()[-1]
        self.assertEqual((latest["attempt"], latest["parent_run_id"], latest["state"]), (2, first["id"], "queued"))
        self.assertEqual(len(self.table("comparisons")), 2)
        self.assertEqual(len(self.github.checks), 2)
        self.assertEqual({check["head_sha"] for check in self.github.checks.values()}, {HEAD, NEXT_HEAD})

    def test_closed_pull_requests_create_nothing(self):
        self.open_pull(HEAD, state="closed")
        self.receive(action="reopened")
        self.drain(self.intake.process_next)
        self.assertEqual(self.runs(), [])
        self.assertIsNotNone(self.table("webhook_receipts")[0]["processed_at"])

    def test_missing_configuration_and_revocation_are_audited(self):
        setups = [
            ("policy_missing", "UPDATE proofmerge.repositories SET approved_policy_version_id = NULL WHERE id = :id"),
            ("workload_missing", "UPDATE proofmerge.repositories SET approved_policy_version_id = :policy, "
                                 "default_workload_version_id = NULL WHERE id = :id"),
            ("repository_revoked", "UPDATE proofmerge.repositories SET revoked_at = now() WHERE id = :id"),
        ]
        for reason, statement in setups:
            with self.tx() as sql:
                sql(statement, id=self.repo.repo_id, policy=self.repo.policy_id)
            self.receive()
            self.drain(self.intake.process_next)
            self.assertIn(("intake.skipped", reason),
                          [(row["action"], row["reason_code"]) for row in self.table("audit_events")])
        self.assertEqual(self.runs(), [])
        self.assertEqual(self.github.requests, [])

    def test_an_installation_github_no_longer_knows_ends_the_receipt(self):
        self.github.revoked.add(self.repo.github_installation_id)
        self.receive()
        self.drain(self.intake.process_next)
        self.assertEqual(self.table("audit_events")[0]["reason_code"], "github_not_found")
        self.assertIsNotNone(self.table("webhook_receipts")[0]["processed_at"])

    def test_transient_failures_back_off_and_stop_after_the_limit(self):
        self.github.fail("GET", "/pulls/", *[httpx.Response(503)] * MAX_ATTEMPTS)
        self.receive()
        self.assertEqual(self.drain(self.intake.process_next), 1)
        receipt = self.table("webhook_receipts")[0]
        self.assertEqual((receipt["attempts"], receipt["last_error_code"], receipt["processed_at"]),
                         (1, "github_transient", None))
        for _ in range(MAX_ATTEMPTS - 1):
            self.due()
            self.intake.process_next()
        receipt = self.table("webhook_receipts")[0]
        self.assertEqual(receipt["last_error_code"], "abandoned_github_transient")
        self.assertIsNotNone(receipt["processed_at"])

    def test_rate_limits_delay_without_using_up_the_attempts(self):
        self.github.fail("GET", "/pulls/", httpx.Response(429, headers={"retry-after": "1200"}))
        self.receive()
        with self.tx() as sql:
            sql("UPDATE proofmerge.webhook_receipts SET attempts = 30 WHERE org_id = :org", org=self.repo.org_id)
        self.intake.process_next()
        wait = self.rows("SELECT EXTRACT(EPOCH FROM available_at - now()) AS wait, processed_at "
                         "FROM proofmerge.webhook_receipts WHERE org_id = :org", org=self.repo.org_id)[0]
        self.assertGreater(wait["wait"], 1150)
        self.assertIsNone(wait["processed_at"])
