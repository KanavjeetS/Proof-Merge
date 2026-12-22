"""Shared fixtures for tests that need a migrated disposable PostgreSQL database."""

import json
import os
import unittest
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import create_engine, event, text

from evals.lab.workloads import LAB_KEY, lab_descriptor
from packages.core.canonical import digest
from packages.core.policy import DEFAULT_POLICY, policy_digest

DATABASE_URL = os.environ.get("PROOFMERGE_TEST_DATABASE_URL")
requires_database = unittest.skipUnless(
    DATABASE_URL, "Set PROOFMERGE_TEST_DATABASE_URL to a migrated disposable PostgreSQL database"
)
OWNER, MAINTAINER, READER, FINANCE, STRANGER = 11, 12, 13, 14, 15
ROLES = {OWNER: "owner", MAINTAINER: "maintainer", READER: "reader", FINANCE: "finance"}


@dataclass(frozen=True)
class Repository:
    org_id: UUID
    installation_id: UUID
    github_installation_id: int
    repo_id: UUID
    github_repository_id: int
    policy_id: UUID
    workload_id: UUID


def role_engine(role: str | None = None):
    """Connect as an administrator, or with every session restricted to one runtime role."""
    engine = create_engine(DATABASE_URL, isolation_level="READ COMMITTED")
    if role is not None:
        @event.listens_for(engine, "connect")
        def assume(connection, _):
            with connection.cursor() as cursor:
                cursor.execute(f"SET ROLE {role}")
            connection.commit()
    return engine


class DatabaseTestCase(unittest.TestCase):
    """Each test creates its own organisation, so tests never need to clean up rows."""

    def setUp(self):
        self.admin = role_engine()
        self.addCleanup(self.admin.dispose)

    def engine(self, role: str):
        engine = role_engine(role)
        self.addCleanup(engine.dispose)
        return engine

    @contextmanager
    def tx(self):
        with self.admin.begin() as connection:
            yield lambda statement, **values: connection.execute(text(statement), values)

    def rows(self, statement: str, **values) -> list[dict]:
        with self.tx() as sql:
            return [dict(row) for row in sql(statement, **values).mappings()]

    def seed_repository(
        self, org_id: UUID | None = None, *, cases: tuple[str, ...] = ("orders-20",), enforcement: str = "advisory"
    ) -> Repository:
        new_org = org_id is None
        org_id = org_id or uuid4()
        repo = Repository(org_id, uuid4(), uuid4().int % 2**62 + 1, uuid4(), uuid4().int % 2**62 + 1, uuid4(), uuid4())
        ids = {"org": org_id, "install": repo.installation_id, "repo": repo.repo_id}
        with self.tx() as sql:
            if new_org:
                sql("INSERT INTO proofmerge.organizations (id, slug) VALUES (:org, :slug)", org=org_id,
                    slug=f"org-{org_id.hex[:20]}")
            sql("INSERT INTO proofmerge.installations (org_id, id, github_installation_id) VALUES (:org, :install, :gh)",
                gh=repo.github_installation_id, org=org_id, install=repo.installation_id)
            sql("INSERT INTO proofmerge_ingress.installation_routes VALUES (:gh, :org, :install)",
                gh=repo.github_installation_id, org=org_id, install=repo.installation_id)
            sql("INSERT INTO proofmerge.repositories (org_id, id, installation_id, github_repository_id, full_name) "
                "VALUES (:org, :repo, :install, :gh, :name)", gh=repo.github_repository_id,
                name=f"acme/repo-{repo.repo_id.hex[:8]}", **ids)
            sql("INSERT INTO proofmerge.policy_versions (org_id, repo_id, id, version, schema_version, digest, document, "
                "enforcement, created_by) VALUES (:org, :repo, :id, 1, 1, :digest, CAST(:document AS jsonb), :mode, 1)",
                id=repo.policy_id, digest=policy_digest(DEFAULT_POLICY), document=json.dumps(DEFAULT_POLICY),
                mode=enforcement, org=org_id, repo=repo.repo_id)
            descriptor = lab_descriptor(cases)
            sql("INSERT INTO proofmerge.workload_versions (org_id, repo_id, id, workload_key, version, bundle_digest, "
                "descriptor, created_by) VALUES (:org, :repo, :id, :key, 1, :digest, CAST(:descriptor AS jsonb), 1)",
                id=repo.workload_id, key=LAB_KEY, digest=digest(descriptor), descriptor=json.dumps(descriptor),
                org=org_id, repo=repo.repo_id)
            sql("UPDATE proofmerge.repositories SET approved_policy_version_id = :policy, "
                "default_workload_version_id = :workload WHERE org_id = :org AND id = :repo",
                policy=repo.policy_id, workload=repo.workload_id, org=org_id, repo=repo.repo_id)
            for user, role in ROLES.items():
                sql("INSERT INTO proofmerge.repository_members (org_id, repo_id, github_user_id, role, verified_at) "
                    "VALUES (:org, :repo, :user, :role, now())", user=user, role=role, org=org_id, repo=repo.repo_id)
        return repo

    def seed_run(self, repo: Repository, *, pull: int | None = None, head: str | None = None, check: bool = False):
        """Queue one run and return (run_id, comparison_id, comparison_digest)."""
        run_id, comparison_id = uuid4(), uuid4()
        manifest = {"schema": 1, "seed": comparison_id.hex}
        with self.tx() as sql:
            sql("INSERT INTO proofmerge.comparisons (org_id, repo_id, id, policy_version_id, workload_version_id, "
                "pull_number, base_sha, head_sha, mode, digest, manifest) VALUES (:org, :repo, :id, :policy, :workload, "
                ":pull, :base, :head, :mode, :digest, CAST(:manifest AS jsonb))",
                org=repo.org_id, repo=repo.repo_id, id=comparison_id, policy=repo.policy_id, workload=repo.workload_id,
                pull=pull, base="a" * 40, head=head or uuid4().hex + "0" * 8,
                mode="merge_base" if pull else "explicit", digest=digest(manifest), manifest=json.dumps(manifest))
            sql("INSERT INTO proofmerge.runs (org_id, repo_id, id, comparison_id) VALUES (:org, :repo, :id, :comparison)",
                org=repo.org_id, repo=repo.repo_id, id=run_id, comparison=comparison_id)
            if check:
                sql("INSERT INTO proofmerge.check_runs (org_id, repo_id, comparison_id) VALUES (:org, :repo, :id)",
                    org=repo.org_id, repo=repo.repo_id, id=comparison_id)
        return run_id, comparison_id, digest(manifest)

    def seed_runner(self, org_id: UUID, token_digest: str | None = None) -> UUID:
        runner_id = uuid4()
        with self.tx() as sql:
            sql("INSERT INTO proofmerge.runners (org_id, id, name, token_digest) VALUES (:org, :id, :name, :digest)",
                org=org_id, id=runner_id, name=f"runner-{runner_id.hex[:8]}",
                digest=token_digest or uuid4().hex * 2)
        return runner_id
