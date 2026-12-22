"""Worker lease tests. Database cases require a migrated disposable PostgreSQL database."""

import os
import unittest
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

try:
    from sqlalchemy import create_engine, text
except ModuleNotFoundError:
    create_engine = None

if create_engine is not None:
    from services.worker.leases import claim_lease, heartbeat_lease


@unittest.skipUnless(create_engine is not None, "SQLAlchemy is optional")
class LeaseConnectionTests(unittest.TestCase):
    def test_requires_postgresql(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            with self.assertRaisesRegex(ValueError, "active PostgreSQL transaction"):
                claim_lease(connection, uuid4(), uuid4())


@unittest.skipUnless(
    create_engine is not None and os.environ.get("PROOFMERGE_TEST_DATABASE_URL"),
    "Set PROOFMERGE_TEST_DATABASE_URL to a migrated disposable PostgreSQL database",
)
class PostgreSQLLeaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(os.environ["PROOFMERGE_TEST_DATABASE_URL"], isolation_level="READ COMMITTED")
        cls.addClassCleanup(cls.engine.dispose)

    def setUp(self):
        self.connection = self.engine.connect()
        self.addCleanup(self.connection.close)
        self.transaction = self.connection.begin()
        self.addCleanup(self.transaction.rollback)
        self.owner = uuid4()

    def sql(self, statement, **bindings):
        return self.connection.execute(text(statement), bindings)

    def worker_scope(self):
        self.connection.exec_driver_sql("SET LOCAL ROLE proofmerge_worker")

    def seed(self, *runs_per_repo):
        """Seed distinct queued candidate comparisons with stable ordering."""
        org_id = uuid4()
        self.sql(
            "INSERT INTO proofmerge.organizations (id, slug) VALUES (:org, :slug)",
            org=org_id, slug=f"lease-{org_id.hex}",
        )
        repositories = []
        runs = []
        for position, run_count in enumerate(runs_per_repo):
            installation, repo, policy, workload = (uuid4() for _ in range(4))
            self.sql("""
                INSERT INTO proofmerge.installations (org_id, id, github_installation_id)
                VALUES (:org, :install, :github_install)
            """, org=org_id, install=installation, github_install=(installation.int % (2**63 - 1)) + 1)
            self.sql("""
                INSERT INTO proofmerge.repositories (org_id, id, installation_id, github_repository_id, full_name)
                VALUES (:org, :repo, :install, 1, 'fixture/fixture')
            """, org=org_id, repo=repo, install=installation)
            self.sql("""
                INSERT INTO proofmerge.policy_versions
                    (org_id, repo_id, id, version, schema_version, digest, document, created_by)
                VALUES (:org, :repo, :id, 1, 1, repeat('a', 64), '{}', 1)
            """, org=org_id, repo=repo, id=policy)
            self.sql("""
                INSERT INTO proofmerge.workload_versions
                    (org_id, repo_id, id, workload_key, version, bundle_digest, created_by)
                VALUES (:org, :repo, :id, 'fixture', 1, repeat('b', 64), 1)
            """, org=org_id, repo=repo, id=workload)
            repo_runs = self.sql("""
                WITH comparisons AS (
                    INSERT INTO proofmerge.comparisons (
                        org_id, repo_id, policy_version_id, workload_version_id, base_sha, head_sha,
                        mode, digest, manifest, created_at
                    )
                    SELECT :org, :repo, :policy, :workload, repeat('a', 40), repeat('b', 40), 'explicit',
                           lpad(to_hex(case_number), 64, '0'), '{}'::jsonb,
                           TIMESTAMPTZ '2026-01-01 00:00:00+00' + ((100 * :position + case_number) * interval '1 second')
                    FROM generate_series(1, :runs) AS cases(case_number)
                    RETURNING id, created_at
                ), seeded AS (
                    INSERT INTO proofmerge.runs (org_id, repo_id, comparison_id, created_at)
                    SELECT :org, :repo, id, created_at FROM comparisons
                    RETURNING id, created_at
                )
                SELECT id FROM seeded ORDER BY created_at
            """, org=org_id, repo=repo, policy=policy, workload=workload, position=position, runs=run_count)
            repositories.append(repo)
            runs.append(tuple(repo_runs.scalars()))
        return org_id, repositories, runs

    def test_atomically_claims_in_order_with_repo_and_org_caps(self):
        org, repositories, runs = self.seed(3, 3, 3, 3, 3, 3)
        other_org, _, _ = self.seed(1)
        self.worker_scope()
        clock_before = self.sql("SELECT clock_timestamp()").scalar_one()
        leases = [claim_lease(self.connection, org, self.owner) for _ in range(10)]
        clock_after = self.sql("SELECT clock_timestamp()").scalar_one()

        self.assertEqual([lease.run_id for lease in leases], [run for group in runs[:5] for run in group[:2]])
        self.assertEqual([lease.repo_id for lease in leases], [repo for repo in repositories[:5] for _ in range(2)])
        for lease in leases:
            self.assertEqual((lease.org_id, lease.owner_id, lease.state, lease.generation), (org, self.owner, "leased", 1))
            self.assertGreaterEqual(lease.expires_at, clock_before + timedelta(seconds=90))
            self.assertLessEqual(lease.expires_at, clock_after + timedelta(seconds=90))
        self.assertIsNone(claim_lease(self.connection, org, self.owner))
        with self.assertRaisesRegex(ValueError, "another organization"):
            claim_lease(self.connection, other_org, self.owner)

    def test_skips_revoked_cancelled_and_does_not_count_expired_capacity(self):
        org, repositories, runs = self.seed(1, 1, 4)
        self.sql("""
            UPDATE proofmerge.installations SET revoked_at = now()
            WHERE id = (SELECT installation_id FROM proofmerge.repositories WHERE id = :id AND org_id = :org)
        """, org=org, id=repositories[0])
        self.sql("UPDATE proofmerge.repositories SET revoked_at = now() WHERE id = :id", id=repositories[1])
        self.sql("UPDATE proofmerge.runs SET cancel_requested_at = now() WHERE id = :id", id=runs[2][0])
        self.sql("""
            UPDATE proofmerge.runs SET state = 'leased', lease_owner = :owner, lease_generation = 1,
                lease_expires_at = now() - interval '1 second'
            WHERE id IN (:first, :second)
        """, owner=self.owner, first=runs[2][1], second=runs[2][2])
        self.worker_scope()

        lease = claim_lease(self.connection, org, self.owner)
        self.assertEqual(lease.run_id, runs[2][3])
        self.assertIsNone(claim_lease(self.connection, org, self.owner))

    def test_heartbeat_uses_fences_and_denies_cancellation_revocation_and_expiry(self):
        org, repositories, _ = self.seed(2)
        self.worker_scope()
        lease = claim_lease(self.connection, org, self.owner)
        other = claim_lease(self.connection, org, self.owner)
        self.assertIsNone(heartbeat_lease(self.connection, replace(lease, owner_id=uuid4())))
        self.assertIsNone(heartbeat_lease(self.connection, replace(lease, generation=lease.generation + 1)))
        self.assertIsNone(heartbeat_lease(self.connection, replace(lease, repo_id=uuid4())))
        renewed = heartbeat_lease(self.connection, lease)
        self.assertGreaterEqual(renewed.expires_at, lease.expires_at)
        self.assertEqual(renewed.generation, lease.generation)

        self.connection.exec_driver_sql("SET LOCAL ROLE NONE")
        self.sql("UPDATE proofmerge.runs SET cancel_requested_at = now() WHERE id = :id", id=lease.run_id)
        self.sql("UPDATE proofmerge.runs SET lease_expires_at = now() WHERE id = :id", id=other.run_id)
        self.worker_scope()
        self.assertIsNone(heartbeat_lease(self.connection, lease))
        self.assertIsNone(heartbeat_lease(self.connection, other))

        self.connection.exec_driver_sql("SET LOCAL ROLE NONE")
        self.sql("UPDATE proofmerge.runs SET cancel_requested_at = NULL WHERE id = :id", id=lease.run_id)
        self.sql("UPDATE proofmerge.repositories SET revoked_at = now() WHERE id = :id", id=repositories[0])
        self.worker_scope()
        self.assertIsNone(heartbeat_lease(self.connection, lease))

    def test_requires_active_read_committed_transaction(self):
        self.transaction.rollback()
        with self.assertRaisesRegex(ValueError, "active PostgreSQL transaction"):
            claim_lease(self.connection, uuid4(), self.owner)
        with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection:
            with connection.begin(), self.assertRaisesRegex(ValueError, "READ COMMITTED"):
                claim_lease(connection, uuid4(), self.owner)
        with self.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            with connection.begin(), self.assertRaisesRegex(ValueError, "autocommit"):
                claim_lease(connection, uuid4(), self.owner)
