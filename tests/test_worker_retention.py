"""Run summaries and webhook receipts leave after 90 days, and nothing else does."""

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

try:
    import sqlalchemy
except ModuleNotFoundError:
    raise unittest.SkipTest("The control extra is not installed") from None

from services.common.database import organization
from services.common.evidence_store import FilesystemStore
from services.worker.maintenance import Maintenance
from tests.support import DatabaseTestCase, requires_database


@requires_database
class RetentionTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.worker = self.engine("proofmerge_worker")
        self.repo = self.seed_repository()
        self.maintenance = Maintenance(self.worker, self.repo.org_id, FilesystemStore(Path(directory.name)))

    def change(self, statement, **values):
        with self.tx() as sql:
            sql(statement, **values)

    def finish(self, run_id, days, state="complete"):
        verdict, coverage = ("pass", "{}") if state == "complete" else (None, None)
        self.change(
            "UPDATE proofmerge.runs SET state = :state, verdict = :verdict, coverage = CAST(:coverage AS jsonb), "
            "finished_at = now() - make_interval(days => :days) WHERE id = :id",
            state=state, verdict=verdict, coverage=coverage, days=days, id=run_id)

    def old_run(self, days=91, **options):
        run_id, comparison_id, _ = self.seed_run(self.repo, **options)
        self.finish(run_id, days)
        return run_id, comparison_id

    def attach(self, run_id, comparison_id, *, deleted=True):
        key = f"{self.repo.org_id}/{self.repo.repo_id}/{run_id}/e.json"
        scope = {"org": self.repo.org_id, "repo": self.repo.repo_id, "run": run_id}
        self.change(
            "INSERT INTO proofmerge.artifacts (org_id, repo_id, run_id, artifact_key, object_key, content_digest, "
            "byte_size, created_at, expires_at, deleted_at) VALUES (:org, :repo, :run, 'e.json', :key, :digest, 2, "
            "now() - interval '100 days', now() - interval '90 days', CASE WHEN :deleted THEN now() END)",
            key=key, digest="0" * 64, deleted=deleted, **scope)
        self.change("INSERT INTO proofmerge.findings VALUES (:org, :repo, :run, 'a:b', 'm', '{}')", **scope)
        self.change("INSERT INTO proofmerge.idempotency_keys (org_id, repo_id, actor_github_user_id, operation, key, "
                    "payload_digest, run_id) VALUES (:org, :repo, 1, 'replay', :key, :digest, :run)",
                    key=uuid4().hex, digest="0" * 64, **scope)
        self.change("INSERT INTO proofmerge.publication_outbox (org_id, repo_id, comparison_id, run_id, event_kind) "
                    "VALUES (:org, :repo, :comparison, :run, 'check_finalized')", comparison=comparison_id, **scope)

    def replay(self, parent_id, comparison_id):
        child = uuid4()
        self.change(
            "INSERT INTO proofmerge.runs (org_id, repo_id, id, comparison_id, attempt, parent_run_id) "
            "VALUES (:org, :repo, :id, :comparison, 2, :parent)",
            org=self.repo.org_id, repo=self.repo.repo_id, id=child, comparison=comparison_id, parent=parent_id)
        return child

    def remaining(self, table="runs", column="id"):
        statement = f"SELECT {column} AS v FROM proofmerge.{table} WHERE org_id = :org"
        return {row["v"] for row in self.rows(statement, org=self.repo.org_id)}

    def test_an_old_comparison_leaves_with_everything_attached(self):
        run_id, comparison_id = self.old_run(check=True)
        self.attach(run_id, comparison_id)
        child = self.replay(run_id, comparison_id)
        self.finish(child, 90 + 1)
        recent, recent_comparison = self.old_run(days=89)
        self.assertEqual(self.maintenance.prune_runs(), 2)
        self.assertEqual(self.maintenance.prune_runs(), 0)
        self.assertEqual(self.remaining(), {recent})
        self.assertEqual(self.remaining("comparisons"), {recent_comparison})
        for table, column in (("findings", "run_id"), ("artifacts", "run_id"), ("idempotency_keys", "run_id"),
                              ("publication_outbox", "run_id"), ("check_runs", "comparison_id")):
            with self.subTest(table=table):
                self.assertEqual(self.remaining(table, column), set())

    def test_stored_objects_live_runs_and_recent_replays_hold_a_comparison(self):
        stored, comparison_id = self.old_run(check=True)
        self.attach(stored, comparison_id, deleted=False)
        live, *_ = self.seed_run(self.repo)
        parent, parent_comparison = self.old_run()
        child = self.replay(parent, parent_comparison)
        self.assertEqual(self.maintenance.prune_runs(), 0)
        self.finish(child, 1)
        self.assertEqual(self.maintenance.prune_runs(), 0)
        self.assertEqual(self.remaining(), {stored, live, parent, child})

    def test_a_kept_run_loses_its_pointer_to_a_pruned_successor(self):
        successor, _ = self.old_run()
        kept, comparison_id, _ = self.seed_run(self.repo)
        self.change("UPDATE proofmerge.runs SET state = 'superseded', superseded_by_run_id = :next, "
                    "finished_at = now() - interval '100 days' WHERE id = :id", next=successor, id=kept)
        child = self.replay(kept, comparison_id)
        self.assertEqual(self.maintenance.prune_runs(), 1)
        self.assertEqual(self.remaining(), {kept, child})
        self.assertEqual(self.remaining(column="superseded_by_run_id"), {None})

    def test_the_selected_comparison_of_a_pull_request_leaves_last(self):
        """Pruning it first would make an older, recently replayed comparison the current one."""
        older, older_comparison = self.old_run(pull=7, check=True)
        selected, selected_comparison = self.old_run(pull=7, check=True)
        other_pull, _ = self.old_run(pull=8, check=True)
        child = self.replay(older, older_comparison)
        self.finish(child, 1)
        self.assertEqual(self.maintenance.prune_runs(), 1)
        self.assertEqual(self.remaining(), {older, child, selected})
        self.assertNotIn(other_pull, self.remaining())
        self.finish(child, 91)
        self.assertEqual(self.maintenance.prune_runs(), 2)
        self.assertEqual(self.remaining(), {selected})
        self.assertEqual(self.remaining("check_runs", "comparison_id"), {selected_comparison})
        self.assertEqual(self.maintenance.prune_runs(), 1)
        self.assertEqual(self.remaining(), set())

    def test_batches_are_bounded(self):
        for _ in range(3):
            self.old_run()
        from services.worker.retention import prune_runs

        self.assertEqual([prune_runs(self.worker, self.repo.org_id, 2) for _ in range(3)], [2, 1, 0])

    def test_a_concurrent_replay_wins_over_pruning(self):
        """The API holds the repository lock while it replays; pruning waits and then sees the new attempt."""
        parent, comparison_id = self.old_run()
        api = self.engine("proofmerge_api")
        finished = threading.Event()
        with ThreadPoolExecutor(1) as pool, organization(api, self.repo.org_id) as connection:
            connection.execute(sqlalchemy.text(
                "SELECT pg_advisory_xact_lock(hashtextextended(:s, 0))"), {"s": f"runs:{self.repo.repo_id}"})
            connection.execute(sqlalchemy.text(
                "INSERT INTO proofmerge.runs (org_id, repo_id, id, comparison_id, attempt, parent_run_id) "
                "VALUES (:org, :repo, :id, :comparison, 2, :parent)"),
                {"org": self.repo.org_id, "repo": self.repo.repo_id, "id": uuid4(), "comparison": comparison_id,
                 "parent": parent})
            pruned = pool.submit(self.maintenance.prune_runs)
            pruned.add_done_callback(lambda _: finished.set())
            self.assertFalse(finished.wait(0.5), "pruning must wait for the repository lock")
            connection.commit()
            self.assertEqual(pruned.result(timeout=10), 0)
        self.assertEqual(len(self.remaining()), 2)

    def test_the_worker_cannot_delete_recent_or_stored_rows(self):
        recent, _ = self.old_run(days=89)
        stored, comparison_id = self.old_run(check=True)
        self.attach(stored, comparison_id, deleted=False)
        live, *_ = self.seed_run(self.repo)
        scope = {"org": self.repo.org_id}
        with organization(self.worker, self.repo.org_id) as connection:
            for run_id in (recent, live):
                self.assertEqual(connection.execute(sqlalchemy.text(
                    "DELETE FROM proofmerge.runs WHERE org_id = :org AND id = :id"),
                    {**scope, "id": run_id}).rowcount, 0)
            self.assertEqual(connection.execute(sqlalchemy.text(
                "DELETE FROM proofmerge.artifacts WHERE org_id = :org"), scope).rowcount, 0)
        for role, table in (("proofmerge_api", "runs"), ("proofmerge_gateway", "findings"),
                            ("proofmerge_worker", "repositories")):
            with self.subTest(role=role, table=table), self.assertRaises(sqlalchemy.exc.ProgrammingError):
                with organization(self.engine(role), self.repo.org_id) as connection:
                    connection.execute(sqlalchemy.text(f"DELETE FROM proofmerge.{table}"))

    def receipt(self, days, event="pull_request", action="opened", processed=True):
        delivery = uuid4()
        self.change(
            "INSERT INTO proofmerge.webhook_receipts (delivery_id, org_id, installation_id, event_name, action, "
            "received_at, processed_at) VALUES (:id, :org, :install, :event, :action, "
            "now() - make_interval(days => :days), CASE WHEN :processed THEN now() - make_interval(days => :days) END)",
            id=delivery, org=self.repo.org_id, install=self.repo.installation_id, event=event, action=action,
            days=days, processed=processed)
        return delivery

    def test_old_receipts_are_pruned_unless_access_decisions_need_them(self):
        kept = {self.receipt(89), self.receipt(100, processed=False),
                self.receipt(200, "installation", "deleted")}
        suspend = self.receipt(120, "installation", "suspend")
        self.change("UPDATE proofmerge.installations SET revoked_at = (SELECT received_at FROM "
                    "proofmerge.webhook_receipts WHERE delivery_id = :id) WHERE org_id = :org",
                    id=suspend, org=self.repo.org_id)
        self.receipt(91)
        self.receipt(120, "installation", "unsuspend")
        self.assertEqual(self.maintenance.prune_records(), 2)
        self.assertEqual(self.remaining("webhook_receipts", "delivery_id"), kept | {suspend})
        self.change("UPDATE proofmerge.installations SET revoked_at = NULL WHERE org_id = :org", org=self.repo.org_id)
        self.assertEqual(self.maintenance.prune_records(), 1)
        self.assertEqual(self.remaining("webhook_receipts", "delivery_id"), kept)
