import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

try:
    import sqlalchemy  # noqa: F401
except ModuleNotFoundError:
    raise unittest.SkipTest("The control extra is not installed") from None

from evals.lab.workloads import lab_evidence
from packages.core.canonical import canonical_json, digest
from packages.core.fields import ContractError
from services.common.database import organization
from services.common.evidence_store import EvidenceUnavailable, FilesystemStore
from services.worker.completion import StoredArtifact, cancel_run, complete_run, fail_run
from services.worker.leases import claim_lease, find_lease, heartbeat_lease
from tests.support import DatabaseTestCase, requires_database

CAPABILITY = "c" * 64


@requires_database
class CompletionTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.gateway = self.engine("proofmerge_gateway")
        self.repo = self.seed_repository()
        self.run_id, self.comparison_id, self.comparison = self.seed_run(self.repo, check=True)
        self.runner = self.seed_runner(self.repo.org_id)

    def call(self, function, *arguments):
        with organization(self.gateway, self.repo.org_id) as connection:
            return function(connection, *arguments)

    def claim(self):
        return self.call(claim_lease, self.repo.org_id, self.runner, CAPABILITY)

    def upload(self, comparison=None, case="orders-20"):
        document = lab_evidence(comparison or self.comparison, case)
        return document, StoredArtifact(digest(document), len(canonical_json(document)))

    def state(self):
        return self.rows("SELECT * FROM proofmerge.runs WHERE id = :id", id=self.run_id)[0]

    def expire(self):
        with self.tx() as sql:
            sql("UPDATE proofmerge.runs SET lease_expires_at = now() - interval '1 second' WHERE id = :id", id=self.run_id)

    def make_available(self):
        with self.tx() as sql:
            sql("UPDATE proofmerge.runs SET available_at = now() - interval '1 second' WHERE id = :id", id=self.run_id)

    def test_completion_atomically_records_the_server_side_verdict(self):
        lease = self.claim()
        self.assertEqual(self.call(complete_run, lease, *self.upload()), "completed")
        run = self.state()
        self.assertEqual((run["state"], run["verdict"], run["coverage"]), ("complete", "fail", {"required": 2, "observed": 2}))
        self.assertIsNone(run["lease_owner"])
        findings = self.rows("SELECT * FROM proofmerge.findings WHERE run_id = :id", id=self.run_id)
        self.assertEqual([row["finding_key"] for row in findings], ["orders-20:sql.select.count"])
        self.assertEqual(findings[0]["evidence"]["head"], 21)
        self.assertEqual(len(self.rows("SELECT 1 FROM proofmerge.artifacts WHERE run_id = :id", id=self.run_id)), 1)
        outbox = self.rows("SELECT event_kind FROM proofmerge.publication_outbox WHERE run_id = :id", id=self.run_id)
        self.assertEqual(outbox, [{"event_kind": "check_finalized"}])
        self.assertEqual(self.call(complete_run, lease, *self.upload()), "stale")

    def test_concurrent_completions_store_one_result(self):
        lease = self.claim()
        upload = self.upload()
        with ThreadPoolExecutor(4) as pool:
            outcomes = list(pool.map(lambda _: self.call(complete_run, lease, *upload), range(4)))
        self.assertEqual(sorted(outcomes), ["completed", "stale", "stale", "stale"])

    def test_expired_and_superseded_generations_cannot_complete(self):
        old = self.claim()
        self.expire()
        self.assertEqual(self.call(complete_run, old, *self.upload()), "stale")
        self.assertIsNone(self.call(heartbeat_lease, old))
        self.assertEqual(self.call(fail_run, old, "runner_error"), "stale")
        self.assertEqual(self.call(lambda c: fail_run(c, old, "lease_expired", expired=True)), "requeued")
        self.assertIsNone(self.claim(), "A requeued run waits for its backoff")
        self.make_available()
        new = self.claim()
        self.assertEqual(new.generation, old.generation + 1)
        self.assertEqual(self.call(complete_run, old, *self.upload()), "stale")
        self.assertEqual(self.call(complete_run, new, *self.upload()), "completed")

    def test_foreign_or_altered_evidence_rolls_back(self):
        lease = self.claim()
        with self.assertRaisesRegex(ContractError, "another comparison"):
            self.call(complete_run, lease, *self.upload("f" * 64))
        with self.assertRaisesRegex(ContractError, "outside the approved workload"):
            self.call(complete_run, lease, *self.upload(case="orders-5"))
        document, artifact = self.upload()
        with self.assertRaisesRegex(ContractError, "does not match"):
            self.call(complete_run, lease, document, StoredArtifact("0" * 64, artifact.byte_size))
        self.assertEqual(self.state()["state"], "leased")
        self.assertEqual(self.rows("SELECT 1 FROM proofmerge.findings WHERE run_id = :id", id=self.run_id), [])

    def test_infrastructure_errors_retry_twice_then_fail_visibly(self):
        for expected in ("requeued", "requeued", "failed"):
            self.make_available()
            self.assertEqual(self.call(fail_run, self.claim(), "guest_unavailable"), expected)
        run = self.state()
        self.assertEqual((run["state"], run["verdict"], run["reason_code"]), ("failed", "inconclusive", "guest_unavailable"))

    def test_cancellation_wins_over_a_finished_measurement(self):
        lease = self.claim()
        self.assertEqual(self.call(cancel_run, lease), "stale")
        with self.tx() as sql:
            sql("UPDATE proofmerge.runs SET cancel_requested_at = now() WHERE id = :id", id=self.run_id)
        self.assertEqual(self.call(complete_run, lease, *self.upload()), "cancelled")
        self.assertIsNone(self.state()["verdict"])

    def test_capability_resolves_only_its_own_live_generation(self):
        lease = self.claim()
        org = self.repo.org_id
        self.assertEqual(self.call(find_lease, org, self.run_id, 1, CAPABILITY).run_id, lease.run_id)
        self.assertIsNone(self.call(find_lease, org, self.run_id, 1, "d" * 64))
        self.assertIsNone(self.call(find_lease, org, self.run_id, 2, CAPABILITY))
        other = self.seed_repository()
        with organization(self.gateway, other.org_id) as connection:
            self.assertIsNone(find_lease(connection, other.org_id, self.run_id, 1, CAPABILITY))
        with self.tx() as sql:
            sql("UPDATE proofmerge.runners SET revoked_at = now() WHERE id = :id", id=self.runner)
        self.assertIsNone(self.call(find_lease, org, self.run_id, 1, CAPABILITY))


class EvidenceStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = FilesystemStore(Path(directory.name) / "evidence")
        self.key = f"{uuid4()}/{uuid4()}/{uuid4()}/evidence.json"

    def test_round_trip_detects_changes_and_missing_objects(self):
        checksum = self.store.put(self.key, b"{}")
        self.assertEqual(self.store.get(self.key, checksum), b"{}")
        self.assertEqual([key for key, _ in self.store.list_objects()], [self.key])
        with self.assertRaises(EvidenceUnavailable):
            self.store.get(self.key, "0" * 64)
        self.store.delete(self.key)
        self.store.delete(self.key)
        with self.assertRaises(EvidenceUnavailable):
            self.store.get(self.key, checksum)

    def test_rejects_keys_outside_the_layout(self):
        prefix = self.key.rsplit("/", 1)[0]
        for key in ("../x", "/etc/passwd", f"{prefix}/../x", f"{prefix}/..", f"{prefix}/a/b", self.key + "\n"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.store.put(key, b"")
