"""Deliver check intents to GitHub at least once, keeping one logical check per comparison."""

import logging
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Engine, text

from services.common.database import organization

from .check_output import CHECK_NAME, final_fields, queued_fields
from .github import GitHubApp, GitHubError, Target
from .leases import lock_organization
from .retry import CLAIM_SECONDS, IN_FLIGHT, audit, retry_delay

MAX_ATTEMPTS = 20
BACKOFF_CAP_SECONDS = 3600
_TERMINAL = frozenset({"complete", "failed", "cancelled", "superseded"})
_LOG = logging.getLogger(__name__)

# One delivery per comparison at a time keeps a slow "queued" update from landing after the result.
_CLAIM = text("""
    UPDATE proofmerge.publication_outbox AS o
    SET attempts = o.attempts + 1, last_error_code = :in_flight,
        available_at = clock_timestamp() + make_interval(secs => :claim)
    WHERE o.org_id = :org_id AND (o.repo_id, o.id) = (
        SELECT p.repo_id, p.id FROM proofmerge.publication_outbox AS p
        WHERE p.org_id = :org_id AND p.delivered_at IS NULL AND p.available_at <= clock_timestamp()
          AND NOT EXISTS (
              SELECT 1 FROM proofmerge.publication_outbox AS busy
              WHERE (busy.org_id, busy.repo_id, busy.comparison_id) = (p.org_id, p.repo_id, p.comparison_id)
                AND busy.delivered_at IS NULL AND busy.last_error_code = :in_flight
                AND busy.available_at > clock_timestamp())
        ORDER BY p.available_at, p.created_at, p.id
        LIMIT 1
        FOR UPDATE OF p SKIP LOCKED)
    RETURNING o.id, o.repo_id, o.comparison_id, o.run_id, o.event_kind, o.attempts,
              EXTRACT(EPOCH FROM clock_timestamp() - o.created_at) AS age
""")
_RUN = text("""
    SELECT r.state, r.verdict, r.reason_code, r.coverage, r.missingness, r.enforcement, r.attempt,
           c.base_sha, c.head_sha, c.target_sha, c.pull_number,
           k.external_id, k.github_check_id,
           repo.full_name, repo.github_repository_id, install.github_installation_id,
           repo.revoked_at IS NOT NULL OR install.revoked_at IS NOT NULL AS revoked,
           EXISTS (SELECT 1 FROM proofmerge.runs AS n
                   WHERE (n.org_id, n.repo_id, n.comparison_id) = (r.org_id, r.repo_id, r.comparison_id)
                     AND n.attempt > r.attempt) AS has_newer,
           EXISTS (SELECT 1 FROM proofmerge.runs AS n
                   JOIN proofmerge.publication_outbox AS sent
                     ON (sent.org_id, sent.repo_id, sent.run_id) = (n.org_id, n.repo_id, n.id)
                   WHERE (n.org_id, n.repo_id, n.comparison_id) = (r.org_id, r.repo_id, r.comparison_id)
                     AND n.attempt > r.attempt AND sent.event_kind = 'check_finalized'
                     AND sent.delivered_at IS NOT NULL) AS newer_published
    FROM proofmerge.runs AS r
    JOIN proofmerge.comparisons AS c ON (c.org_id, c.repo_id, c.id) = (r.org_id, r.repo_id, r.comparison_id)
    JOIN proofmerge.check_runs AS k
      ON (k.org_id, k.repo_id, k.comparison_id) = (r.org_id, r.repo_id, r.comparison_id)
    JOIN proofmerge.repositories AS repo ON (repo.org_id, repo.id) = (r.org_id, r.repo_id)
    JOIN proofmerge.installations AS install ON (install.org_id, install.id) = (repo.org_id, repo.installation_id)
    WHERE r.org_id = :org_id AND r.repo_id = :repo_id AND r.id = :run_id
""")
_FINDINGS = text("""
    SELECT evidence FROM proofmerge.findings
    WHERE org_id = :org_id AND repo_id = :repo_id AND run_id = :run_id ORDER BY finding_key LIMIT 200
""")
_REMEMBER = text("""
    UPDATE proofmerge.check_runs SET github_check_id = :check_id
    WHERE org_id = :org_id AND repo_id = :repo_id AND comparison_id = :comparison_id AND github_check_id IS NULL
""")
_DELIVERED = text("""
    UPDATE proofmerge.publication_outbox SET delivered_at = clock_timestamp(), last_error_code = :error
    WHERE org_id = :org_id AND repo_id = :repo_id AND id = :id AND delivered_at IS NULL
""")
_RETRY = text("""
    UPDATE proofmerge.publication_outbox
    SET available_at = clock_timestamp() + make_interval(secs => :delay), last_error_code = :error
    WHERE org_id = :org_id AND repo_id = :repo_id AND id = :id AND attempts = :attempts AND delivered_at IS NULL
""")


@dataclass(frozen=True, slots=True)
class Publisher:
    engine: Engine
    org_id: UUID
    github: GitHubApp
    public_url: str

    def deliver_next(self) -> bool:
        """Deliver one due intent. Return False when none is due."""
        with organization(self.engine, self.org_id) as connection:
            lock_organization(connection, self.org_id)
            intent = connection.execute(
                _CLAIM, {"org_id": self.org_id, "claim": CLAIM_SECONDS, "in_flight": IN_FLIGHT}
            ).mappings().one_or_none()
        if intent is None:
            return False
        try:
            self._deliver(dict(intent))
        except Exception as error:
            self._failed(dict(intent), error)
        return True

    def _deliver(self, intent: dict) -> None:
        scope = {"org_id": self.org_id, "repo_id": intent["repo_id"], "run_id": intent["run_id"]}
        with organization(self.engine, self.org_id) as connection:
            run = connection.execute(_RUN, scope).mappings().one()
            findings = [row.evidence for row in connection.execute(_FINDINGS, scope)]
        if run["revoked"]:
            self._delivered(intent, "installation_revoked")
            return
        queued = intent["event_kind"] == "check_queued"
        # Never let an older intent replace what a later state or attempt has to say.
        if (queued and (run["state"] in _TERMINAL or run["has_newer"])) or (not queued and run["newer_published"]):
            self._delivered(intent)
            return
        target = Target(run["github_installation_id"], run["github_repository_id"], run["full_name"])
        if queued:
            fields = queued_fields(dict(run))
        else:
            passing = run["state"] == "complete" and run["verdict"] == "pass"
            if run["has_newer"] and not passing:
                self._delivered(intent)
                return
            stale = passing and (run["has_newer"] or self._head_moved(target, dict(run)))
            fields = final_fields(dict(run), findings, superseded=stale)
        # A check created now would be the newest one and could hide its successor on the same commit.
        create = run["state"] != "superseded"
        self._write_check(intent, target, dict(run), fields, create)
        self._delivered(intent)

    def _head_moved(self, target: Target, run: dict) -> bool:
        if run["pull_number"] is None:
            return False
        return self.github.pull_request(target, run["pull_number"]).head_sha != run["head_sha"]

    def _write_check(self, intent: dict, target: Target, run: dict, fields: dict, create: bool) -> None:
        external_id = str(run["external_id"])
        fields = {**fields, "external_id": external_id, "details_url": f"{self.public_url}/runs/{intent['run_id']}"}
        check_id = run["github_check_id"]
        if check_id is None:
            # An earlier create may have succeeded even though its response was lost.
            existing = self.github.find_check_run(target, run["head_sha"], CHECK_NAME, external_id)
            if existing is None and not create:
                return
            if existing is None:
                created = self.github.create_check_run(
                    target, {**fields, "name": CHECK_NAME, "head_sha": run["head_sha"]}
                )
                self._remember(intent, created)
                return
            check_id = existing.id
            self._remember(intent, check_id)
        self.github.update_check_run(target, check_id, fields)

    def _remember(self, intent: dict, check_id: int) -> None:
        with organization(self.engine, self.org_id) as connection:
            connection.execute(_REMEMBER, {
                "org_id": self.org_id, "repo_id": intent["repo_id"],
                "comparison_id": intent["comparison_id"], "check_id": check_id,
            })

    def _delivered(self, intent: dict, error: str | None = None) -> None:
        with organization(self.engine, self.org_id) as connection:
            connection.execute(_DELIVERED, {
                "org_id": self.org_id, "repo_id": intent["repo_id"], "id": intent["id"], "error": error,
            })

    def _failed(self, intent: dict, error: Exception) -> None:
        code = error.code if isinstance(error, GitHubError) else "internal_error"
        delay = retry_delay(
            error, intent["attempts"], float(intent["age"]), limit=MAX_ATTEMPTS, cap=BACKOFF_CAP_SECONDS
        )
        _LOG.warning("check delivery failed", extra={"reason": code, "error_type": type(error).__name__})
        if delay is None:
            self._delivered(intent, f"abandoned_{code}")
            with organization(self.engine, self.org_id) as connection:
                audit(connection, self.org_id, "publication.abandoned", intent["run_id"], code, intent["repo_id"])
            return
        with organization(self.engine, self.org_id) as connection:
            connection.execute(_RETRY, {
                "org_id": self.org_id, "repo_id": intent["repo_id"], "id": intent["id"],
                "attempts": intent["attempts"], "delay": delay, "error": code,
            })
