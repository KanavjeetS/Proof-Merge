import unittest

try:
    import jwt  # noqa: F401
    import sqlalchemy  # noqa: F401
except ModuleNotFoundError:
    raise unittest.SkipTest("The worker dependencies are not installed") from None

from packages.core.canonical import canonical_json, digest
from services.common.database import organization
from services.worker.completion import StoredArtifact, complete_run
from services.worker.leases import claim_lease, heartbeat_lease
from tests.support import requires_database
from tests.test_worker_intake import WorkerCase


@requires_database
class AccessChangeTests(WorkerCase):
    def setUp(self):
        super().setUp()
        self.receive(action="opened")
        self.drain(self.intake.process_next)
        self.gateway = self.engine("proofmerge_gateway")

    def change(self, action, *, event="installation", ids=None):
        self.receive(event=event, action=action, repository_ids=ids)
        self.drain(self.intake.process_next)

    def repositories(self, action, ids=None):
        self.change(action, event="installation_repositories",
                    ids=[self.repo.github_repository_id] if ids is None else ids)

    def revoked(self, table):
        identifier = self.repo.installation_id if table == "installations" else self.repo.repo_id
        return self.rows(f"SELECT revoked_at FROM proofmerge.{table} WHERE id = :id", id=identifier)[0]["revoked_at"]

    def audited(self):
        return [(row["action"], row["reason_code"]) for row in self.table("audit_events", "created_at")]

    def claim(self):
        runner = self.seed_runner(self.repo.org_id)
        with organization(self.gateway, self.repo.org_id) as connection:
            return claim_lease(connection, self.repo.org_id, runner, "c" * 64)

    def assert_runner_is_cut_off(self, lease):
        run = self.runs()[0]
        self.assertEqual((run["state"], run["reason_code"], run["lease_owner"], run["verdict"]),
                         ("cancelled", "access_revoked", None, None))
        self.assertIsNotNone(run["finished_at"])
        with organization(self.gateway, self.repo.org_id) as connection:
            self.assertIsNone(heartbeat_lease(connection, lease))
            artifact = StoredArtifact(digest({}), len(canonical_json({})))
            self.assertEqual(complete_run(connection, lease, {}, artifact), "stale")
        self.assertEqual([row["event_kind"] for row in self.table("publication_outbox")], ["check_queued"])

    def test_uninstall_revokes_cancels_and_cannot_be_unsuspended(self):
        lease = self.claim()
        self.change("deleted")
        self.assertIsNotNone(self.revoked("installations"))
        self.assert_runner_is_cut_off(lease)
        self.change("unsuspend")
        self.assertIsNotNone(self.revoked("installations"))
        for event in (("installation.revoked", "deleted"), ("run.cancelled", "access_revoked"),
                      ("installation.restore_refused", "installation_deleted")):
            self.assertIn(event, self.audited())

    def test_suspension_is_lifted_by_unsuspend(self):
        self.change("suspend")
        self.assertIsNotNone(self.revoked("installations"))
        self.assertEqual(self.runs()[0]["state"], "cancelled")
        self.change("unsuspend")
        self.assertIsNone(self.revoked("installations"))
        self.assertIn(("installation.restored", "unsuspend"), self.audited())

    def test_an_operator_revocation_is_never_lifted_by_github(self):
        with self.tx() as sql:
            sql("UPDATE proofmerge.installations SET revoked_at = now() - interval '1 day' WHERE id = :id",
                id=self.repo.installation_id)
            sql("UPDATE proofmerge.repositories SET revoked_at = now() - interval '1 day' WHERE id = :id",
                id=self.repo.repo_id)
        self.change("suspend")
        self.change("unsuspend")
        self.repositories("removed")
        self.repositories("added")
        self.assertIsNotNone(self.revoked("installations"))
        self.assertIsNotNone(self.revoked("repositories"))

    def test_removed_repositories_are_cut_off_until_added_again(self):
        lease = self.claim()
        other = self.seed_repository(self.repo.org_id)
        other_run, _, _ = self.seed_run(other)
        self.repositories("removed", [self.repo.github_repository_id, other.github_repository_id])
        self.assertIsNotNone(self.revoked("repositories"))
        self.assert_runner_is_cut_off(lease)
        untouched = self.rows("SELECT state FROM proofmerge.runs WHERE id = :id", id=other_run)
        self.assertEqual(untouched, [{"state": "queued"}], "Another installation is out of reach")
        self.repositories("added", [self.repo.github_repository_id, 123])
        self.assertIsNone(self.revoked("repositories"))
        for event in (("repository.revoked", "removed"), ("repository.restored", "added")):
            self.assertIn(event, self.audited())

    def test_receipts_apply_in_arrival_order_even_when_one_is_delayed(self):
        self.receive(event="installation", action="suspend")
        self.receive(event="installation", action="unsuspend")
        with self.tx() as sql:
            sql("UPDATE proofmerge.webhook_receipts SET available_at = now() + interval '1 hour' "
                "WHERE org_id = :org AND action = 'suspend'", org=self.repo.org_id)
        self.assertFalse(self.intake.process_next(), "The later change waits for the earlier one")
        self.due()
        self.assertEqual(self.drain(self.intake.process_next), 2)
        self.assertIsNone(self.revoked("installations"))

    def test_other_actions_and_a_truncated_list_are_recorded(self):
        self.change("new_permissions_accepted")
        self.repositories("removed", list(range(1, 1001)))
        self.assertIn(("installation.received", "new_permissions_accepted"), self.audited())
        self.assertIn(("repository.list_truncated", "limit_reached"), self.audited())
        self.assertIsNone(self.revoked("installations"))
