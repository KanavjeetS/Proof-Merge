"""Turn recorded webhook receipts into comparisons, runs and check intents.

A receipt carries no commit IDs, so the current pull request is read from GitHub.
Claims hold back other receipts of the same pull request, which keeps a slow
worker from overwriting a newer head with an older one. Installation receipts
are applied strictly in the order they arrived.
"""

import json
import logging
import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text

from packages.core.canonical import digest
from services.common.comparisons import comparison_manifest
from services.common.database import organization

from .access import apply_access_change
from .github import GitHubApp, GitHubError, NotFound, PullRequest, Target
from .leases import lock_organization
from .retry import CLAIM_SECONDS, IN_FLIGHT, audit, retry_delay

MAX_ATTEMPTS = 8
BACKOFF_CAP_SECONDS = 900
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\[\]-]{0,99}")
_LOG = logging.getLogger(__name__)

_CLAIM = text("""
    UPDATE proofmerge.webhook_receipts AS w
    SET attempts = w.attempts + 1, last_error_code = :in_flight,
        available_at = clock_timestamp() + make_interval(secs => :claim)
    WHERE w.org_id = :org_id AND w.delivery_id = (
        SELECT r.delivery_id FROM proofmerge.webhook_receipts AS r
        WHERE r.org_id = :org_id AND r.processed_at IS NULL AND r.available_at <= clock_timestamp()
          AND NOT EXISTS (
              SELECT 1 FROM proofmerge.webhook_receipts AS busy
              WHERE busy.org_id = r.org_id AND busy.github_repository_id = r.github_repository_id
                AND busy.pull_number = r.pull_number AND busy.processed_at IS NULL
                AND busy.last_error_code = :in_flight AND busy.available_at > clock_timestamp())
          AND (r.event_name = 'pull_request' OR NOT EXISTS (
              SELECT 1 FROM proofmerge.webhook_receipts AS earlier
              WHERE earlier.org_id = r.org_id AND earlier.installation_id = r.installation_id
                AND earlier.event_name <> 'pull_request' AND earlier.processed_at IS NULL
                AND (earlier.received_at, earlier.delivery_id) < (r.received_at, r.delivery_id)))
        ORDER BY r.received_at, r.delivery_id
        LIMIT 1
        FOR UPDATE OF r SKIP LOCKED)
    RETURNING w.delivery_id, w.installation_id, w.github_repository_id, w.pull_number, w.event_name,
              w.action, w.repository_ids, w.received_at, w.attempts
""")
_HELD = text("""
    SELECT 1 FROM proofmerge.webhook_receipts
    WHERE org_id = :org_id AND delivery_id = :delivery_id AND processed_at IS NULL
      AND attempts = :attempts AND available_at > clock_timestamp()
    FOR UPDATE
""")
_PROCESSED = text("""
    UPDATE proofmerge.webhook_receipts SET processed_at = clock_timestamp(), last_error_code = :error
    WHERE org_id = :org_id AND delivery_id = :delivery_id
""")
_RETRY = text("""
    UPDATE proofmerge.webhook_receipts
    SET available_at = clock_timestamp() + make_interval(secs => :delay), last_error_code = :error
    WHERE org_id = :org_id AND delivery_id = :delivery_id
""")
_REPOSITORY = text("""
    SELECT repo.id AS repo_id, repo.full_name, repo.github_repository_id, install.github_installation_id,
           repo.revoked_at IS NOT NULL AS repository_revoked, install.revoked_at IS NOT NULL AS installation_revoked,
           p.id AS policy_id, p.version AS policy_version, p.digest AS policy_digest, p.enforcement,
           w.id AS workload_id, w.workload_key, w.version AS workload_version, w.bundle_digest
    FROM proofmerge.repositories AS repo
    JOIN proofmerge.installations AS install ON (install.org_id, install.id) = (repo.org_id, repo.installation_id)
    LEFT JOIN proofmerge.policy_versions AS p
      ON (p.org_id, p.repo_id, p.id) = (repo.org_id, repo.id, repo.approved_policy_version_id)
    LEFT JOIN proofmerge.workload_versions AS w
      ON (w.org_id, w.repo_id, w.id) = (repo.org_id, repo.id, repo.default_workload_version_id)
    WHERE repo.org_id = :org_id AND repo.installation_id = :installation_id
      AND repo.github_repository_id = :github_repository_id
""")
_INSERT_COMPARISON = text("""
    INSERT INTO proofmerge.comparisons
        (org_id, repo_id, policy_version_id, workload_version_id, pull_number, pull_author,
         target_sha, base_sha, head_sha, mode, digest, manifest)
    VALUES (:org_id, :repo_id, :policy_id, :workload_id, :pull_number, :author,
            :target, :base, :head, 'merge_base', :digest, CAST(:manifest AS jsonb))
    ON CONFLICT (org_id, repo_id, digest) DO NOTHING
""")
_COMPARISON = text("""
    SELECT id FROM proofmerge.comparisons WHERE org_id = :org_id AND repo_id = :repo_id AND digest = :digest
""")
_CHECK = text("""
    INSERT INTO proofmerge.check_runs (org_id, repo_id, comparison_id)
    VALUES (:org_id, :repo_id, :comparison_id)
    ON CONFLICT (org_id, repo_id, comparison_id) DO UPDATE SET selected_at = clock_timestamp()
""")
_LATEST = text("""
    SELECT id, attempt, state FROM proofmerge.runs
    WHERE org_id = :org_id AND repo_id = :repo_id AND comparison_id = :comparison_id
    ORDER BY attempt DESC LIMIT 1
""")
_INSERT_RUN = text("""
    INSERT INTO proofmerge.runs (org_id, repo_id, id, comparison_id, attempt, parent_run_id, enforcement)
    VALUES (:org_id, :repo_id, :run_id, :comparison_id, :attempt, :parent, :enforcement)
""")
# A comparison can become current again after its result was withdrawn, so a delivered intent is re-armed.
# For one in flight, the attempt count changes so that the older delivery cannot mark it done.
_OUTBOX = text("""
    INSERT INTO proofmerge.publication_outbox AS o (org_id, repo_id, comparison_id, run_id, event_kind)
    VALUES (:org_id, :repo_id, :comparison_id, :run_id, :kind)
    ON CONFLICT (org_id, repo_id, run_id, event_kind) DO UPDATE SET
        delivered_at = NULL,
        attempts = CASE WHEN o.last_error_code = :in_flight THEN o.attempts + 1 ELSE 0 END,
        available_at = CASE WHEN o.last_error_code = :in_flight THEN o.available_at ELSE clock_timestamp() END,
        last_error_code = CASE WHEN o.last_error_code = :in_flight THEN o.last_error_code END
""")
_OBSOLETE = text("""
    SELECT r.id AS run_id, r.comparison_id
    FROM proofmerge.runs AS r
    JOIN proofmerge.comparisons AS c ON (c.org_id, c.repo_id, c.id) = (r.org_id, r.repo_id, r.comparison_id)
    WHERE r.org_id = :org_id AND r.repo_id = :repo_id AND c.pull_number = :pull_number AND c.id <> :comparison_id
      AND r.state IN ('queued', 'leased', 'running', 'analyzing')
    FOR UPDATE OF r
""")
_SUPERSEDE = text("""
    UPDATE proofmerge.runs
    SET state = 'superseded', superseded_by_run_id = :successor, reason_code = 'superseded_comparison',
        lease_owner = NULL, lease_expires_at = NULL, lease_capability_digest = NULL,
        finished_at = clock_timestamp()
    WHERE org_id = :org_id AND repo_id = :repo_id AND id = :run_id
""")
_FINALIZE_IF_CHECKED = text("""
    INSERT INTO proofmerge.publication_outbox (org_id, repo_id, comparison_id, run_id, event_kind)
    SELECT org_id, repo_id, comparison_id, :run_id, 'check_finalized' FROM proofmerge.check_runs
    WHERE org_id = :org_id AND repo_id = :repo_id AND comparison_id = :comparison_id
    ON CONFLICT (org_id, repo_id, run_id, event_kind) DO NOTHING
""")


@dataclass(frozen=True, slots=True)
class Intake:
    engine: Engine
    org_id: UUID
    github: GitHubApp

    def process_next(self) -> bool:
        """Handle one due receipt. Return False when none is due."""
        with organization(self.engine, self.org_id) as connection:
            lock_organization(connection, self.org_id)
            receipt = connection.execute(
                _CLAIM, {"org_id": self.org_id, "claim": CLAIM_SECONDS, "in_flight": IN_FLIGHT}
            ).mappings().one_or_none()
        if receipt is None:
            return False
        try:
            if receipt["event_name"] == "pull_request":
                self._pull_request(dict(receipt))
            else:
                self._access_change(dict(receipt))
        except Exception as error:
            self._failed(dict(receipt), error)
        return True

    def _access_change(self, receipt: dict) -> None:
        with organization(self.engine, self.org_id) as connection:
            lock_organization(connection, self.org_id)
            if self._hold(connection, receipt):
                apply_access_change(connection, self.org_id, receipt)
                self._done(connection, receipt)

    def reschedule(self, installation_id: UUID, github_repository_id: int, number: int) -> None:
        """Queue work for the pull request as it is now, when no webhook announced the change."""
        source = {"installation_id": installation_id, "github_repository_id": github_repository_id}
        with organization(self.engine, self.org_id) as connection:
            repository = self._repository(connection, source)
        if _refusal(repository):
            return
        assert repository is not None
        pull, merge_base = self._read(repository, number)
        if merge_base is None:
            return
        with organization(self.engine, self.org_id) as connection:
            lock_organization(connection, self.org_id)
            current = self._repository(connection, source)
            if current is not None and not _refusal(current):
                self._schedule(connection, current, number, pull, merge_base)

    def _pull_request(self, receipt: dict) -> None:
        with organization(self.engine, self.org_id) as connection:
            repository = self._repository(connection, receipt)
            reason = _refusal(repository)
            if reason:
                self._skip(connection, receipt, repository, reason)
                return
        assert repository is not None
        try:
            pull, merge_base = self._read(repository, receipt["pull_number"])
        except NotFound:
            with organization(self.engine, self.org_id) as connection:
                self._skip(connection, receipt, repository, "github_not_found")
            return
        with organization(self.engine, self.org_id) as connection:
            lock_organization(connection, self.org_id)
            if not self._hold(connection, receipt):
                return
            # Policy, workload or access may have changed while GitHub was being read.
            current = self._repository(connection, receipt)
            reason = _refusal(current)
            if reason:
                self._skip(connection, receipt, current, reason)
                return
            assert current is not None
            if merge_base is not None:
                self._schedule(connection, current, receipt["pull_number"], pull, merge_base)
            self._done(connection, receipt)

    def _read(self, repository: dict, number: int) -> tuple[PullRequest, str | None]:
        """Read the pull request and, while it is open, its merge base."""
        target = Target(
            repository["github_installation_id"], repository["github_repository_id"], repository["full_name"]
        )
        pull = self.github.pull_request(target, number)
        if pull.base_repository_id != target.repository_id:
            raise NotFound("The pull request belongs to another repository")
        if pull.state != "open":
            return pull, None
        return pull, self.github.merge_base(target, pull.base_sha, pull.head_sha)

    def _schedule(
        self, connection: Connection, repository: dict, number: int, pull: PullRequest, merge_base: str
    ) -> None:
        manifest = comparison_manifest(
            mode="merge_base", github_repository_id=repository["github_repository_id"], base=merge_base,
            head=pull.head_sha, target=pull.base_sha,
            workload={
                "workload_key": repository["workload_key"], "version": repository["workload_version"],
                "bundle_digest": repository["bundle_digest"],
            },
            policy={"version": repository["policy_version"], "digest": repository["policy_digest"]},
            fork=pull.fork,
        )
        scope: dict[str, Any] = {"org_id": self.org_id, "repo_id": repository["repo_id"]}
        author = pull.author if pull.author and _LOGIN.fullmatch(pull.author) else None
        connection.execute(_INSERT_COMPARISON, {
            **scope, "policy_id": repository["policy_id"], "workload_id": repository["workload_id"],
            "pull_number": number, "author": author, "target": pull.base_sha, "base": merge_base,
            "head": pull.head_sha, "digest": digest(manifest), "manifest": json.dumps(manifest),
        })
        comparison_id = connection.execute(_COMPARISON, {**scope, "digest": digest(manifest)}).scalar_one()
        scope["comparison_id"] = comparison_id
        # The publisher treats the comparison selected last as the pull request's current one.
        connection.execute(_CHECK, scope)
        latest = connection.execute(_LATEST, scope).mappings().one_or_none()
        if latest is None or latest["state"] == "superseded":
            # A head that returns after being superseded needs fresh work, linked to the old attempt.
            run_id = uuid4()
            connection.execute(_INSERT_RUN, {
                **scope, "run_id": run_id, "attempt": latest["attempt"] + 1 if latest else 1,
                "parent": latest["id"] if latest else None, "enforcement": repository["enforcement"],
            })
            kind = "check_queued"
        else:
            run_id = latest["id"]
            live = latest["state"] in {"queued", "leased", "running", "analyzing"}
            kind = "check_queued" if live else "check_finalized"
        connection.execute(_OUTBOX, {**scope, "run_id": run_id, "kind": kind, "in_flight": IN_FLIGHT})
        obsolete = connection.execute(_OBSOLETE, {**scope, "pull_number": number}).mappings().all()
        for row in obsolete:
            values = {**scope, "run_id": row["run_id"], "comparison_id": row["comparison_id"]}
            connection.execute(_SUPERSEDE, {**values, "successor": run_id})
            connection.execute(_FINALIZE_IF_CHECKED, values)

    def _repository(self, connection: Connection, receipt: dict) -> dict | None:
        row = connection.execute(_REPOSITORY, {
            "org_id": self.org_id, "installation_id": receipt["installation_id"],
            "github_repository_id": receipt["github_repository_id"],
        }).mappings().one_or_none()
        return dict(row) if row is not None else None

    def _hold(self, connection: Connection, receipt: dict) -> bool:
        """Lock the receipt and confirm this claim is still the live one."""
        return connection.execute(_HELD, {
            "org_id": self.org_id, "delivery_id": receipt["delivery_id"], "attempts": receipt["attempts"],
        }).scalar_one_or_none() is not None

    def _done(self, connection: Connection, receipt: dict, error: str | None = None) -> None:
        connection.execute(
            _PROCESSED, {"org_id": self.org_id, "delivery_id": receipt["delivery_id"], "error": error}
        )

    def _skip(self, connection: Connection, receipt: dict, repository: dict | None, reason: str) -> None:
        """Finish a receipt that cannot produce work, leaving an audit event to explain why."""
        if not self._hold(connection, receipt):
            return
        repo_id = repository["repo_id"] if repository else None
        audit(connection, self.org_id, "intake.skipped", repo_id or receipt["installation_id"], reason, repo_id)
        self._done(connection, receipt)
        _LOG.info("receipt produced no work", extra={"reason": reason})

    def _failed(self, receipt: dict, error: Exception) -> None:
        code = error.code if isinstance(error, GitHubError) else "internal_error"
        delay = retry_delay(
            error, receipt["attempts"], limit=MAX_ATTEMPTS, cap=BACKOFF_CAP_SECONDS
        )
        _LOG.warning("receipt processing failed", extra={"reason": code, "error_type": type(error).__name__})
        with organization(self.engine, self.org_id) as connection:
            if not self._hold(connection, receipt):
                return
            if delay is None:
                audit(connection, self.org_id, "intake.abandoned", receipt["installation_id"], code)
                self._done(connection, receipt, f"abandoned_{code}")
            else:
                connection.execute(_RETRY, {
                    "org_id": self.org_id, "delivery_id": receipt["delivery_id"], "delay": delay, "error": code,
                })


def _refusal(repository: dict | None) -> str | None:
    if repository is None:
        return "repository_unknown"
    if repository["installation_revoked"]:
        return "installation_revoked"
    if repository["repository_revoked"]:
        return "repository_revoked"
    if repository["policy_id"] is None:
        return "policy_missing"
    if repository["workload_id"] is None:
        return "workload_missing"
    return None
