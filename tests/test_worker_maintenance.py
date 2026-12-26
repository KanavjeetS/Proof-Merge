import os
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

try:
    import sqlalchemy  # noqa: F401
except ModuleNotFoundError:
    raise unittest.SkipTest("The control extra is not installed") from None

from services.common.database import organization
from services.common.evidence_store import FilesystemStore
from services.worker.completion import fail_run
from services.worker.leases import claim_lease
from services.worker.maintenance import Maintenance
from tests.support import DatabaseTestCase, requires_database


@requires_database
class MaintenanceTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = FilesystemStore(self.root)
        self.worker = self.engine("proofmerge_worker")
        self.repo = self.seed_repository()
        self.run_id, self.comparison_id, _ = self.seed_run(self.repo, check=True)
        self.runner = self.seed_runner(self.repo.org_id)
        self.maintenance = Maintenance(self.worker, self.repo.org_id, self.store)

    def sweep(self):
        return [sweep() for sweep in self.maintenance.sweeps()]

    def claim(self):
        with organization(self.engine("proofmerge_gateway"), self.repo.org_id) as connection:
            return claim_lease(connection, self.repo.org_id, self.runner, "c" * 64)

    def change(self, statement, **values):
        with self.tx() as sql:
            sql(statement, **values)

    def run_row(self):
        return self.rows("SELECT * FROM proofmerge.runs WHERE id = :id", id=self.run_id)[0]

    def outbox(self):
        return [row["event_kind"] for row in self.rows(
            "SELECT event_kind FROM proofmerge.publication_outbox WHERE run_id = :id", id=self.run_id)]

    def test_expired_leases_are_requeued_then_fail_visibly(self):
        for _ in range(3):
            self.change("UPDATE proofmerge.runs SET available_at = now() - interval '1 second' WHERE id = :id",
                        id=self.run_id)
            self.assertIsNotNone(self.claim())
            self.change("UPDATE proofmerge.runs SET lease_expires_at = now() - interval '1 second' WHERE id = :id",
                        id=self.run_id)
            self.assertEqual(self.maintenance.reclaim_leases(), 1)
            self.assertEqual(self.maintenance.reclaim_leases(), 0)
        run = self.run_row()
        self.assertEqual((run["state"], run["verdict"], run["reason_code"]), ("failed", "inconclusive", "lease_expired"))
        self.assertEqual(self.outbox(), ["check_finalized"])

    def test_live_leases_are_left_alone(self):
        self.claim()
        self.assertEqual(sum(self.sweep()), 0)
        self.assertEqual(self.run_row()["state"], "leased")

    def test_a_queued_cancellation_is_finished_once(self):
        self.change("UPDATE proofmerge.runs SET cancel_requested_at = now() WHERE id = :id", id=self.run_id)
        self.assertEqual(self.maintenance.cancel_queued(), 1)
        self.assertEqual(self.maintenance.cancel_queued(), 0)
        run = self.run_row()
        self.assertEqual((run["state"], run["reason_code"], run["verdict"]), ("cancelled", "cancel_requested", None))
        self.assertIsNotNone(run["finished_at"])
        self.assertEqual(self.outbox(), ["check_finalized"])

    def test_the_deadline_ends_a_heartbeating_run_without_a_retry(self):
        self.claim()
        self.change("UPDATE proofmerge.runs SET started_at = now() - interval '16 minutes' WHERE id = :id",
                    id=self.run_id)
        self.assertEqual(self.maintenance.enforce_deadline(), 1)
        run = self.run_row()
        self.assertEqual((run["state"], run["verdict"], run["reason_code"], run["lease_owner"]),
                         ("failed", "inconclusive", "deadline_exceeded", None))
        self.assertEqual(run["infrastructure_attempts"], 0)
        self.assertEqual(self.outbox(), ["check_finalized"])

    def test_queued_retry_past_first_claim_deadline_is_not_claimable(self):
        lease = self.claim()
        with organization(self.worker, self.repo.org_id) as connection:
            self.assertEqual(fail_run(connection, lease, "runner_error"), "requeued")
        self.change("UPDATE proofmerge.runs SET started_at = now() - interval '16 minutes', "
                    "available_at = now() - interval '1 second' WHERE id = :id", id=self.run_id)
        self.assertIsNone(self.claim())
        self.assertEqual(self.maintenance.enforce_deadline(), 1)
        self.assertEqual(self.maintenance.enforce_deadline(), 0)
        run = self.run_row()
        self.assertEqual((run["state"], run["reason_code"], run["infrastructure_attempts"]),
                         ("failed", "deadline_exceeded", 1))
        self.assertEqual(self.outbox(), ["check_finalized"])

    def test_deadline_sweep_honors_pending_cancellation_even_when_called_alone(self):
        self.claim()
        self.change("UPDATE proofmerge.runs SET started_at = now() - interval '16 minutes', "
                    "cancel_requested_at = now() WHERE id = :id", id=self.run_id)
        self.assertEqual(self.maintenance.enforce_deadline(), 1)
        self.assertEqual(self.maintenance.enforce_deadline(), 0)
        run = self.run_row()
        self.assertEqual((run["state"], run["reason_code"], run["verdict"]),
                         ("cancelled", "cancel_requested", None))
        self.assertEqual(self.outbox(), ["check_finalized"])

    def add_artifact(self, name, *, expires="1 day", deleted=False):
        key = f"{self.repo.org_id}/{self.repo.repo_id}/{self.run_id}/{name}"
        self.store.put(key, b"{}")
        self.change(
            "INSERT INTO proofmerge.artifacts (org_id, repo_id, run_id, artifact_key, object_key, content_digest, "
            "byte_size, created_at, expires_at, deleted_at) VALUES (:org, :repo, :run, :name, :key, :digest, 2, "
            "now() - interval '30 days', now() + CAST(:expires AS interval), "
            "CASE WHEN :deleted THEN now() END)",
            org=self.repo.org_id, repo=self.repo.repo_id, run=self.run_id, name=name, key=key, digest="0" * 64,
            expires=expires, deleted=deleted)
        return key

    def stored(self):
        return {key for key, _ in self.store.list_objects()}

    def age(self, key):
        os.utime(self.root.joinpath(*key.split("/")), (1_000_000, 1_000_000))

    def test_expired_artifacts_are_deleted_and_tombstoned(self):
        expired = self.add_artifact("old.json", expires="-1 second")
        kept = self.add_artifact("new.json")
        self.assertEqual(self.maintenance.expire_artifacts(), 1)
        self.assertEqual(self.maintenance.expire_artifacts(), 0)
        self.assertEqual(self.stored(), {kept})
        rows = self.rows("SELECT object_key, deleted_at FROM proofmerge.artifacts WHERE run_id = :id", id=self.run_id)
        self.assertEqual({row["object_key"]: row["deleted_at"] is not None for row in rows},
                         {expired: True, kept: False})

    def test_orphans_and_restored_deletions_are_removed(self):
        kept = self.add_artifact("kept.json")
        restored = self.add_artifact("deleted.json", deleted=True)
        prefix = f"{self.repo.org_id}/{self.repo.repo_id}/{self.run_id}"
        orphan, recent, foreign = f"{prefix}/orphan.json", f"{prefix}/recent.json", f"{uuid4()}/{uuid4()}/{uuid4()}/x"
        for key in (orphan, recent, foreign):
            self.store.put(key, b"{}")
        for key in (kept, restored, orphan, foreign):
            self.age(key)
        self.assertEqual(self.maintenance.collect_orphans(), 2)
        self.assertEqual(self.stored(), {kept, recent, foreign})

    def test_old_sessions_and_audit_events_are_pruned(self):
        for days_expired, revoked_days in ((8, None), (6, None), (-1, 8), (-1, None)):
            self.change(
                "INSERT INTO proofmerge.web_sessions (org_id, token_digest, github_user_id, github_login, created_at, "
                "expires_at, revoked_at) VALUES (:org, :digest, 1, 'octocat', now() - interval '30 days', "
                "now() - make_interval(days => :expired), now() - make_interval(days => CAST(:revoked AS integer)))",
                org=self.repo.org_id, digest=uuid4().hex * 2, expired=days_expired, revoked=revoked_days)
        for days in (181, 179):
            self.change(
                "INSERT INTO proofmerge.audit_events (org_id, actor_kind, action, resource_id, reason_code, "
                "created_at) VALUES (:org, 'system', 'test.event', :id, 'test', now() - make_interval(days => :days))",
                org=self.repo.org_id, id=uuid4(), days=days)
        self.assertEqual(self.maintenance.prune_records(), 3)
        self.assertEqual(self.maintenance.prune_records(), 0)
