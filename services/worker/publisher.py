"""Deliver check intents to GitHub at least once, keeping one logical check per comparison.

GitHub does not document which of two same-named checks on a commit branch
protection reads. So an intent does not publish its own run: it brings every
check of the pull request on that commit up to the current comparison's state.
While that is pending, the others show cancelled, which never satisfies a
required check; once it is final, all of them show the same conclusion.
"""

import logging
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Engine, text

from services.common.database import organization

from .check_output import CHECK_NAME, final_fields, queued_fields
from .github import GitHubApp, GitHubError, Target
from .intake import Intake
from .leases import lock_organization
from .retry import CLAIM_SECONDS, IN_FLIGHT, audit, retry_delay

MAX_ATTEMPTS = 20
BACKOFF_CAP_SECONDS = 3600
_TERMINAL = frozenset({"complete", "failed", "cancelled", "superseded"})
_LOG = logging.getLogger(__name__)

# One delivery per commit at a time keeps a slow update from landing after a newer one.
_CLAIM = text("""
    UPDATE proofmerge.publication_outbox AS o
    SET attempts = o.attempts + 1, last_error_code = :in_flight,
        available_at = clock_timestamp() + make_interval(secs => :claim)
    WHERE o.org_id = :org_id AND (o.repo_id, o.id) = (
        SELECT p.repo_id, p.id FROM proofmerge.publication_outbox AS p
        WHERE p.org_id = :org_id AND p.delivered_at IS NULL AND p.available_at <= clock_timestamp()
          AND NOT EXISTS (
              SELECT 1 FROM proofmerge.publication_outbox AS busy
              JOIN proofmerge.comparisons AS theirs
                ON (theirs.org_id, theirs.repo_id, theirs.id) = (busy.org_id, busy.repo_id, busy.comparison_id)
              JOIN proofmerge.comparisons AS mine ON (mine.org_id, mine.repo_id, mine.head_sha)
                = (theirs.org_id, theirs.repo_id, theirs.head_sha)
              WHERE (mine.org_id, mine.repo_id, mine.id) = (p.org_id, p.repo_id, p.comparison_id)
                AND busy.org_id = p.org_id AND busy.repo_id = p.repo_id
                AND busy.delivered_at IS NULL AND busy.last_error_code = :in_flight
                AND busy.available_at > clock_timestamp())
        ORDER BY p.available_at, p.created_at, p.id
        LIMIT 1
        FOR UPDATE OF p SKIP LOCKED)
    RETURNING o.id, o.repo_id, o.comparison_id, o.run_id, o.attempts
""")
_RUN = """
    SELECT r.id AS run_id, r.comparison_id, r.state, r.verdict, r.reason_code, r.coverage, r.missingness,
           r.enforcement, c.base_sha, c.head_sha, c.target_sha, c.pull_number, k.external_id,
           repo.full_name, repo.github_repository_id, repo.installation_id, install.github_installation_id,
           repo.revoked_at IS NOT NULL OR install.revoked_at IS NOT NULL AS revoked
    FROM proofmerge.runs AS r
    JOIN proofmerge.comparisons AS c ON (c.org_id, c.repo_id, c.id) = (r.org_id, r.repo_id, r.comparison_id)
    JOIN proofmerge.check_runs AS k
      ON (k.org_id, k.repo_id, k.comparison_id) = (r.org_id, r.repo_id, r.comparison_id)
    JOIN proofmerge.repositories AS repo ON (repo.org_id, repo.id) = (r.org_id, r.repo_id)
    JOIN proofmerge.installations AS install ON (install.org_id, install.id) = (repo.org_id, repo.installation_id)
    WHERE r.org_id = :org_id AND r.repo_id = :repo_id
"""
_INTENDED = text(_RUN + " AND r.id = :run_id")
_LATEST = text(_RUN + " AND r.comparison_id = :comparison_id ORDER BY r.attempt DESC LIMIT 1")
_CURRENT = text("""
    SELECT c.id FROM proofmerge.check_runs AS k
    JOIN proofmerge.comparisons AS c ON (c.org_id, c.repo_id, c.id) = (k.org_id, k.repo_id, k.comparison_id)
    WHERE k.org_id = :org_id AND k.repo_id = :repo_id AND c.pull_number = :pull_number
    ORDER BY k.selected_at DESC LIMIT 1
""")
_SIBLINGS = text("""
    SELECT k.external_id FROM proofmerge.check_runs AS k
    JOIN proofmerge.comparisons AS c ON (c.org_id, c.repo_id, c.id) = (k.org_id, k.repo_id, k.comparison_id)
    WHERE k.org_id = :org_id AND k.repo_id = :repo_id AND c.head_sha = :head_sha
      AND c.pull_number IS NOT DISTINCT FROM :pull_number
""")
_FINDINGS = text("""
    SELECT evidence FROM proofmerge.findings
    WHERE org_id = :org_id AND repo_id = :repo_id AND run_id = :run_id ORDER BY finding_key LIMIT 200
""")
_REMEMBER = text("""
    UPDATE proofmerge.check_runs SET github_check_id = :check_id
    WHERE org_id = :org_id AND repo_id = :repo_id AND comparison_id = :comparison_id
""")
_DELIVERED = text("""
    UPDATE proofmerge.publication_outbox SET delivered_at = clock_timestamp(), last_error_code = :error
    WHERE org_id = :org_id AND repo_id = :repo_id AND id = :id AND attempts = :attempts AND delivered_at IS NULL
""")
_RELEASE = text("""
    UPDATE proofmerge.publication_outbox SET available_at = clock_timestamp(), last_error_code = NULL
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
        scope = {"org_id": self.org_id, "repo_id": intent["repo_id"]}
        with organization(self.engine, self.org_id) as connection:
            own = dict(connection.execute(_INTENDED, {**scope, "run_id": intent["run_id"]}).mappings().one())
            current_id = own["comparison_id"]
            if own["pull_number"] is not None:
                current_id = connection.execute(
                    _CURRENT, {**scope, "pull_number": own["pull_number"]}
                ).scalar_one()
            current = dict(
                connection.execute(_LATEST, {**scope, "comparison_id": current_id}).mappings().one()
            )
            siblings = {str(row.external_id) for row in connection.execute(_SIBLINGS, {
                **scope, "head_sha": own["head_sha"], "pull_number": own["pull_number"],
            })}
            findings = [row.evidence for row in connection.execute(
                _FINDINGS, {**scope, "run_id": current["run_id"]}
            )]
        if own["revoked"]:
            self._delivered(intent, "installation_revoked")
            return
        target = Target(own["github_installation_id"], own["github_repository_id"], own["full_name"])
        if current["head_sha"] != own["head_sha"]:
            self._sync(intent, target, own, siblings, final_fields(own, [], superseded=True), create=False)
        elif current["state"] not in _TERMINAL:
            self._sync(intent, target, current, siblings, queued_fields(current), create=True)
        elif self._outdated(target, current):
            self._sync(intent, target, current, siblings, final_fields(current, [], superseded=True), create=True)
            # A moved base sends no pull request event, so fresh work has to be queued from here.
            Intake(self.engine, self.org_id, self.github).reschedule(
                current["installation_id"], current["github_repository_id"], current["pull_number"]
            )
        else:
            fields = final_fields(current, findings)
            self._sync(intent, target, current, siblings, fields, create=current["state"] != "superseded")
        self._delivered(intent)

    def _outdated(self, target: Target, run: dict) -> bool:
        """Say whether the pull request no longer is what this run compared.

        The target branch tip moves all the time, so a new tip matters only when it changes the merge base.
        """
        if run["pull_number"] is None or run["state"] in ("cancelled", "superseded"):
            return False
        pull = self.github.pull_request(target, run["pull_number"])
        if pull.head_sha != run["head_sha"]:
            return True
        if pull.state != "open" or pull.base_sha == run["target_sha"]:
            return False
        return self.github.merge_base(target, pull.base_sha, pull.head_sha) != run["base_sha"]

    def _sync(
        self, intent: dict, target: Target, run: dict, siblings: set[str], fields: dict, *, create: bool
    ) -> None:
        """Write `run`'s state to its own check and to the other checks of this pull request on the commit."""
        own_id = str(run["external_id"])
        details = {"details_url": f"{self.public_url}/runs/{run['run_id']}"}
        others = fields
        if fields["status"] == "queued":
            others = final_fields(run, [], superseded=True)
        # Listing first also finds a check whose create response was lost, so none is made twice.
        existing = self.github.check_runs(target, run["head_sha"], CHECK_NAME)
        written = None
        for check in existing:
            if check.external_id == own_id:
                self.github.update_check_run(target, check.id, {**fields, **details})
                written = check.id
            elif check.external_id in siblings:
                self.github.update_check_run(target, check.id, {**others, **details})
        if written is None and create:
            written = self.github.create_check_run(target, {
                **fields, **details, "external_id": own_id, "name": CHECK_NAME, "head_sha": run["head_sha"],
            })
        if written is not None:
            with organization(self.engine, self.org_id) as connection:
                connection.execute(_REMEMBER, {
                    "org_id": self.org_id, "repo_id": intent["repo_id"],
                    "comparison_id": run["comparison_id"], "check_id": written,
                })

    def _delivered(self, intent: dict, error: str | None = None) -> None:
        values = {"org_id": self.org_id, "repo_id": intent["repo_id"], "id": intent["id"]}
        with organization(self.engine, self.org_id) as connection:
            done = connection.execute(_DELIVERED, {**values, "attempts": intent["attempts"], "error": error})
            if not done.rowcount:
                # Intake re-armed the intent meanwhile, so it is due again at once.
                connection.execute(_RELEASE, values)

    def _failed(self, intent: dict, error: Exception) -> None:
        code = error.code if isinstance(error, GitHubError) else "internal_error"
        delay = retry_delay(
            error, intent["attempts"], limit=MAX_ATTEMPTS, cap=BACKOFF_CAP_SECONDS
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
