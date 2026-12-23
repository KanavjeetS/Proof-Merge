"""Repository deletion: access ends first, every step can be repeated, and receipts replay."""

import json
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest import mock
from uuid import UUID, uuid4

if not all(find_spec(package) for package in ("fastapi", "sqlalchemy")):
    raise unittest.SkipTest("The control extra is not installed")

import sqlalchemy

from services.admin import deletion
from services.admin.__main__ import AdminError, run
from services.common.database import organization
from services.common.evidence_store import FilesystemStore
from services.worker.leases import claim_lease, heartbeat_lease
from tests.support import DatabaseTestCase, requires_database


@requires_database
class DeletionTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.engine("proofmerge_owner")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = FilesystemStore(self.root / "evidence")
        self.repo = self.seed_repository()
        self.other = self.seed_repository(self.repo.org_id)
        self.keys = {repo: self.populate(repo) for repo in (self.repo, self.other)}

    def change(self, statement, **values):
        with self.tx() as sql:
            sql(statement, **values)

    def populate(self, repo):
        """A queued run, a superseded pair, evidence, an audit event and a webhook receipt."""
        run_id, comparison_id, _ = self.seed_run(repo, check=True)
        old, *_ = self.seed_run(repo)
        self.change("UPDATE proofmerge.runs SET state = 'superseded', superseded_by_run_id = :next, "
                    "finished_at = now() WHERE id = :id", next=run_id, id=old)
        scope = {"org": repo.org_id, "repo": repo.repo_id, "run": run_id}
        key = f"{repo.org_id}/{repo.repo_id}/{run_id}/e.json"
        self.store.put(key, b"{}")
        self.change(
            "INSERT INTO proofmerge.artifacts (org_id, repo_id, run_id, artifact_key, object_key, content_digest, "
            "byte_size, expires_at) VALUES (:org, :repo, :run, 'e.json', :key, :digest, 2, now() + interval '1 day')",
            key=key, digest="0" * 64, **scope)
        self.change("INSERT INTO proofmerge.findings VALUES (:org, :repo, :run, 'a:b', 'm', '{}')", **scope)
        self.change("INSERT INTO proofmerge.publication_outbox (org_id, repo_id, comparison_id, run_id, event_kind) "
                    "VALUES (:org, :repo, :comparison, :run, 'check_queued')", comparison=comparison_id, **scope)
        self.change("INSERT INTO proofmerge.audit_events (org_id, repo_id, actor_kind, action, resource_id, "
                    "reason_code) VALUES (:org, :repo, 'system', 'test.event', :run, 'test')", **scope)
        self.change("INSERT INTO proofmerge.webhook_receipts (delivery_id, org_id, installation_id, "
                    "github_repository_id, pull_number, event_name, action) "
                    "VALUES (:id, :org, :install, :gh, 1, 'pull_request', 'opened')", id=uuid4(), org=repo.org_id,
                    install=repo.installation_id, gh=repo.github_repository_id)
        return key

    def command(self, *arguments):
        return run(self.owner, [*arguments, "--evidence-dir", str(self.root / "evidence")])

    def delete(self):
        return self.command("delete-repository", "--repo", str(self.repo.repo_id), "--reason", "customer_request",
                            "--org", str(self.repo.org_id))

    def count(self, table, repo):
        column = "id" if table == "repositories" else "repo_id"
        return self.rows(f"SELECT count(*) AS n FROM proofmerge.{table} WHERE {column} = :repo", repo=repo.repo_id)[0]["n"]

    def assert_gone(self):
        for table in ("repositories", "runs", "comparisons", "findings", "artifacts", "check_runs",
                      "publication_outbox", "policy_versions", "workload_versions", "repository_members",
                      "audit_events"):
            with self.subTest(table=table):
                self.assertEqual(self.count(table, self.repo), 0)
        self.assertFalse((self.root / "evidence" / str(self.repo.org_id) / str(self.repo.repo_id)).exists())
        self.assertEqual({key for key, _ in self.store.list_objects()}, {self.keys[self.other]})
        self.assertEqual(self.count("runs", self.other), 2)
        self.assertEqual(self.count("repositories", self.other), 1)

    def test_deletion_returns_a_receipt_without_names_and_keeps_the_audit_trail(self):
        receipt = self.delete()
        self.assertEqual(set(receipt), {"org_id", "repo_id", "github_repository_id", "counts", "deleted_at"})
        self.assertEqual((receipt["repo_id"], receipt["github_repository_id"]),
                         (str(self.repo.repo_id), self.repo.github_repository_id))
        self.assertEqual({name: receipt["counts"][name] for name in ("runs", "artifacts", "webhook_receipts")},
                         {"runs": 2, "artifacts": 1, "webhook_receipts": 1})
        self.assertNotIn("acme", json.dumps(receipt))
        self.assert_gone()
        actions = [row["action"] for row in self.rows(
            "SELECT action FROM proofmerge.audit_events WHERE org_id = :org AND repo_id IS NULL",
            org=self.repo.org_id)]
        self.assertLessEqual({"test.event", "run.cancelled", "repository.deletion_started", "repository.deleted"},
                             set(actions))
        self.assertEqual(self.delete(), receipt)

    def test_access_ends_before_anything_is_removed(self):
        runner = self.seed_runner(self.repo.org_id)
        gateway = self.engine("proofmerge_gateway")
        with organization(gateway, self.repo.org_id) as connection:
            leases = [claim_lease(connection, self.repo.org_id, runner, "c" * 64) for _ in range(2)]
        lease = next(item for item in leases if item.repo_id == self.repo.repo_id)
        with mock.patch.object(FilesystemStore, "delete_repository", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.delete()
        runs = self.rows("SELECT state, reason_code FROM proofmerge.runs WHERE id = :id", id=lease.run_id)
        self.assertEqual(runs, [{"state": "cancelled", "reason_code": "access_revoked"}])
        with organization(gateway, self.repo.org_id) as connection:
            self.assertIsNone(heartbeat_lease(connection, lease))
        self.assertEqual(self.count("artifacts", self.repo), 1)
        self.delete()
        self.assert_gone()

    def test_a_crash_after_the_objects_or_after_the_rows_is_finished_by_a_rerun(self):
        with mock.patch.object(deletion, "delete_rows", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.delete()
        self.assertEqual(self.count("runs", self.repo), 2)
        receipt = self.delete()
        self.assert_gone()
        # A crash after the final commit loses only the printed output, and leftovers are removed.
        self.store.put(self.keys[self.repo], b"{}")
        self.assertEqual(self.delete(), receipt)
        self.assert_gone()

    def test_receipts_replay_onto_restored_rows_and_are_idempotent(self):
        receipt = self.delete()
        path = self.root / "receipts.jsonl"
        forged = {**receipt, "repo_id": str(self.other.repo_id)}
        path.write_text(json.dumps(forged) + "\n")
        with self.assertRaisesRegex(AdminError, "GitHub ID"):
            self.command("replay-deletions", "--receipts", str(path))
        self.assertEqual(self.count("runs", self.other), 2)
        # Stand in for a restore: a repository that exists again although a receipt says it was deleted.
        restored = {
            "org_id": str(self.other.org_id), "repo_id": str(self.other.repo_id),
            "github_repository_id": self.other.github_repository_id, "counts": {"runs": 2},
            "deleted_at": "2026-01-02T03:04:05+00:00",
        }
        path.write_text(json.dumps(receipt) + "\n\n" + json.dumps(restored) + "\n")
        self.assertEqual(self.command("replay-deletions", "--receipts", str(path)),
                         {"deleted": 1, "already_absent": 1, "unknown_organization": 0})
        self.assertEqual(self.command("replay-deletions", "--receipts", str(path)),
                         {"deleted": 0, "already_absent": 2, "unknown_organization": 0})
        self.assertEqual(self.count("repositories", self.other), 0)
        self.assertEqual(list(self.store.list_objects()), [])
        stored = self.rows("SELECT counts FROM proofmerge.deletion_receipts WHERE repo_id = :id",
                           id=self.other.repo_id)
        self.assertEqual(stored, [{"counts": {"runs": 2}}])
        path.write_text(json.dumps(receipt) + "\nnot json\n")
        with self.assertRaisesRegex(AdminError, "Line 2"):
            self.command("replay-deletions", "--receipts", str(path))

    def test_refusals(self):
        with self.assertRaisesRegex(AdminError, "No repository"):
            self.command("delete-repository", "--repo", str(uuid4()), "--reason", "x", "--org", str(self.repo.org_id))
        with self.assertRaisesRegex(AdminError, "evidence"):
            run(self.owner, ["delete-repository", "--repo", str(self.repo.repo_id), "--reason", "x", "--org",
                             str(self.repo.org_id), "--evidence-dir", str(self.root / "missing")])
        # Another organisation cannot delete it.
        with self.assertRaisesRegex(AdminError, "No repository"):
            self.command("delete-repository", "--repo", str(self.repo.repo_id), "--reason", "x", "--org",
                         str(UUID(int=1)))
        self.assertEqual(self.count("runs", self.repo), 2)
        for role in ("proofmerge_api", "proofmerge_worker", "proofmerge_gateway"):
            with self.subTest(role=role), self.assertRaises(sqlalchemy.exc.ProgrammingError):
                with organization(self.engine(role), self.repo.org_id) as connection:
                    connection.execute(sqlalchemy.text("SELECT 1 FROM proofmerge.deletion_receipts"))
