import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

try:
    import sqlalchemy  # noqa: F401
    from sqlalchemy import event
except ModuleNotFoundError:
    raise unittest.SkipTest("The control extra is not installed") from None

from evals.lab.workloads import lab_evidence
from packages.core.canonical import canonical_json, digest
from packages.core.evidence import evaluate
from packages.core.fields import ContractError
from services.common.database import organization
from services.common.evidence_store import EvidenceUnavailable, FilesystemStore
from services.worker.completion import StoredArtifact, cancel_run, complete_run, fail_run
from services.worker.leases import claim_lease, find_lease, heartbeat_lease
from services.worker.maintenance import Maintenance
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

    def age_first_claim(self, seconds):
        with self.tx() as sql:
            sql("UPDATE proofmerge.runs SET started_at = clock_timestamp() - make_interval(secs => :seconds) "
                "WHERE id = :id", seconds=seconds, id=self.run_id)

    def finalized_once_without_evidence(self):
        self.assertEqual(self.rows("SELECT 1 FROM proofmerge.findings WHERE run_id = :id", id=self.run_id), [])
        self.assertEqual(self.rows("SELECT 1 FROM proofmerge.artifacts WHERE run_id = :id", id=self.run_id), [])
        self.assertEqual(self.rows("SELECT event_kind FROM proofmerge.publication_outbox WHERE run_id = :id", id=self.run_id),
                         [{"event_kind": "check_finalized"}])

    def test_late_completion_cannot_commit_even_with_live_lease_before_sweep(self):
        lease = self.claim()
        self.age_first_claim(16 * 60)
        self.assertEqual(self.call(complete_run, lease, *self.upload()), "failed")
        run = self.state()
        self.assertEqual((run["state"], run["verdict"], run["reason_code"], run["lease_owner"]),
                         ("failed", "inconclusive", "deadline_exceeded", None))
        self.assertEqual(self.call(complete_run, lease, *self.upload()), "stale")
        self.finalized_once_without_evidence()

    def test_scoring_cannot_accept_evidence_after_deadline_crosses_while_locked(self):
        lease = self.claim()
        self.age_first_claim(14 * 60 + 57)

        def slow_score(*args):
            report = evaluate(*args)
            # The transaction acquired the run before the deadline; validation now crosses it.
            time.sleep(3.1)
            return report

        with patch("services.worker.completion.evaluate", side_effect=slow_score) as score:
            self.assertEqual(self.call(complete_run, lease, *self.upload()), "failed")
            score.assert_called_once()
        self.assertEqual(self.state()["reason_code"], "deadline_exceeded")
        self.finalized_once_without_evidence()

    def delay_statement(self, marker, seconds):
        """Delay the actual database statement after the worker has decided to issue it."""
        calls = []

        def delay(_connection, cursor, statement, _parameters, _context, _executemany):
            if marker.casefold() in statement.casefold():
                calls.append(statement)
                cursor.execute("SELECT pg_sleep(%s)", (seconds,))

        event.listen(self.gateway, "before_cursor_execute", delay)
        self.addCleanup(event.remove, self.gateway, "before_cursor_execute", delay)
        return calls

    def test_delayed_artifact_insert_rolls_back_at_actual_deadline_fence(self):
        lease = self.claim()
        delay = self.delay_statement("INSERT INTO proofmerge.artifacts", 3.3)
        self.age_first_claim(897)
        self.assertEqual(self.call(complete_run, lease, *self.upload()), "failed")
        self.assertEqual(len(delay), 1)
        self.assertEqual(self.state()["reason_code"], "deadline_exceeded")
        self.finalized_once_without_evidence()

    def test_delayed_finding_insert_rolls_back_preceding_artifact(self):
        lease = self.claim()
        delay = self.delay_statement("INSERT INTO proofmerge.findings", 3.3)
        self.age_first_claim(897)
        self.assertEqual(self.call(complete_run, lease, *self.upload()), "failed")
        self.assertEqual(len(delay), 1)
        self.assertEqual(self.state()["reason_code"], "deadline_exceeded")
        self.finalized_once_without_evidence()

    def test_delayed_artifact_insert_after_lease_expiry_is_stale_without_publication(self):
        lease = self.claim()
        delay = self.delay_statement("INSERT INTO proofmerge.artifacts", 1.7)
        with self.tx() as sql:
            sql("UPDATE proofmerge.runs SET lease_expires_at = clock_timestamp() + interval '1.5 seconds' WHERE id = :id",
                id=self.run_id)
        self.assertEqual(self.call(complete_run, lease, *self.upload()), "stale")
        self.assertEqual(len(delay), 1)
        self.assertEqual(self.state()["state"], "leased")
        for table in ("artifacts", "findings", "publication_outbox"):
            self.assertEqual(self.rows(f"SELECT 1 FROM proofmerge.{table} WHERE run_id = :id", id=self.run_id), [])

    def test_delayed_requeue_at_deadline_finalizes_without_retry(self):
        lease = self.claim()
        delay = self.delay_statement("SET state = 'queued'", 3.3)
        self.age_first_claim(897)
        self.assertEqual(self.call(fail_run, lease, "runner_error"), "failed")
        self.assertEqual(len(delay), 1)
        self.assertEqual((self.state()["reason_code"], self.state()["infrastructure_attempts"]),
                         ("deadline_exceeded", 0))
        self.finalized_once_without_evidence()

    def test_late_failure_never_requeues_even_with_live_lease(self):
        lease = self.claim()
        self.age_first_claim(16 * 60)
        self.assertEqual(self.call(fail_run, lease, "runner_error"), "failed")
        run = self.state()
        self.assertEqual((run["state"], run["reason_code"], run["infrastructure_attempts"]),
                         ("failed", "deadline_exceeded", 0))
        self.finalized_once_without_evidence()

    def test_expired_lease_recovery_after_hard_deadline_never_requeues(self):
        lease = self.claim()
        self.age_first_claim(16 * 60)
        self.expire()
        self.assertEqual(self.call(lambda c: fail_run(c, lease, "lease_expired", expired=True)), "failed")
        self.assertEqual(self.state()["reason_code"], "deadline_exceeded")
        self.assertEqual(self.state()["infrastructure_attempts"], 0)
        self.finalized_once_without_evidence()

    def test_retry_and_heartbeat_share_first_claim_deadline(self):
        first = self.claim()
        self.age_first_claim(14 * 60)
        started = self.state()["started_at"]
        self.assertEqual(self.call(fail_run, first, "runner_error"), "requeued")
        self.make_available()
        second = self.claim()
        self.assertEqual(second.generation, first.generation + 1)
        self.assertEqual(self.state()["started_at"], started)
        self.assertLessEqual(second.expires_at, started + timedelta(minutes=15))
        renewed = self.call(heartbeat_lease, second)
        self.assertIsNotNone(renewed)
        self.assertLessEqual(renewed.expires_at, started + timedelta(minutes=15))
        self.age_first_claim(16 * 60)
        self.assertIsNone(self.call(heartbeat_lease, second))

    def test_overdue_completion_and_sweep_race_finalizes_once(self):
        lease = self.claim()
        self.age_first_claim(16 * 60)
        with tempfile.TemporaryDirectory() as directory:
            maintenance = Maintenance(self.engine("proofmerge_worker"), self.repo.org_id, FilesystemStore(Path(directory)))
            upload = self.upload()
            with ThreadPoolExecutor(2) as pool:
                result = pool.submit(self.call, complete_run, lease, *upload)
                sweep = pool.submit(maintenance.enforce_deadline)
                outcomes = (result.result(), sweep.result())
            self.assertIn(outcomes, (("failed", 0), ("stale", 1)))
        self.assertEqual(self.state()["reason_code"], "deadline_exceeded")
        self.finalized_once_without_evidence()

    def test_overdue_cancellation_ack_wins_over_completion(self):
        lease = self.claim()
        self.age_first_claim(16 * 60)
        with self.tx() as sql:
            sql("UPDATE proofmerge.runs SET cancel_requested_at = now() WHERE id = :id", id=self.run_id)
        self.expire()
        self.assertEqual(self.call(complete_run, lease, *self.upload()), "cancelled")
        self.assertEqual((self.state()["state"], self.state()["reason_code"]), ("cancelled", "cancel_requested"))
        self.finalized_once_without_evidence()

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
