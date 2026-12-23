"""Apply uninstall, suspension and repository selection changes reported by GitHub.

Receipts of one installation are applied in the order they arrived. A revocation
made here is stamped with its receipt's arrival time, so only the matching GitHub
event can lift it and a revocation made by an operator stays.
"""

import logging
from uuid import UUID

from sqlalchemy import Connection, text

from .retry import audit

REPOSITORY_ID_LIMIT = 1000
_LOG = logging.getLogger(__name__)

_REVOKE_INSTALLATION = text("""
    UPDATE proofmerge.installations SET revoked_at = :received_at
    WHERE org_id = :org_id AND id = :installation_id AND revoked_at IS NULL
""")
_DELETED = text("""
    SELECT EXISTS (SELECT 1 FROM proofmerge.webhook_receipts
                   WHERE org_id = :org_id AND installation_id = :installation_id
                     AND event_name = 'installation' AND action = 'deleted')
""")
_RESTORE_INSTALLATION = text("""
    UPDATE proofmerge.installations SET revoked_at = NULL
    WHERE org_id = :org_id AND id = :installation_id AND revoked_at IN (
        SELECT received_at FROM proofmerge.webhook_receipts
        WHERE org_id = :org_id AND installation_id = :installation_id
          AND event_name = 'installation' AND action = 'suspend')
""")
_REVOKE_REPOSITORIES = text("""
    UPDATE proofmerge.repositories SET revoked_at = :received_at
    WHERE org_id = :org_id AND installation_id = :installation_id
      AND github_repository_id = ANY(:repository_ids) AND revoked_at IS NULL
    RETURNING id
""")
_RESTORE_REPOSITORIES = text("""
    UPDATE proofmerge.repositories AS repo SET revoked_at = NULL
    WHERE repo.org_id = :org_id AND repo.installation_id = :installation_id
      AND repo.github_repository_id = ANY(:repository_ids)
      AND EXISTS (
          SELECT 1 FROM proofmerge.webhook_receipts AS w
          WHERE w.org_id = repo.org_id AND w.installation_id = repo.installation_id
            AND w.event_name = 'installation_repositories' AND w.action = 'removed'
            AND w.received_at = repo.revoked_at)
    RETURNING id
""")
# No outbox row follows: without access there is no check left to update.
_CANCEL = """
    UPDATE proofmerge.runs AS r
    SET state = 'cancelled', reason_code = 'access_revoked', finished_at = clock_timestamp(),
        lease_owner = NULL, lease_expires_at = NULL, lease_capability_digest = NULL
    FROM proofmerge.repositories AS repo
    WHERE (repo.org_id, repo.id) = (r.org_id, r.repo_id) AND r.org_id = :org_id
      AND r.state IN ('queued', 'leased', 'running', 'analyzing') AND {scope}
    RETURNING r.repo_id, r.id
"""
_CANCEL_INSTALLATION = text(_CANCEL.format(scope="repo.installation_id = :installation_id"))
_CANCEL_REPOSITORIES = text(_CANCEL.format(
    scope="repo.installation_id = :installation_id AND repo.github_repository_id = ANY(:repository_ids)"
))


def apply_access_change(connection: Connection, org_id: UUID, receipt: dict) -> None:
    """Change access for one installation receipt. The caller holds the organisation lock."""
    event, action = receipt["event_name"], receipt["action"]
    installation_id = receipt["installation_id"]
    values = {
        "org_id": org_id, "installation_id": installation_id, "received_at": receipt["received_at"],
        "repository_ids": receipt["repository_ids"] or [],
    }
    if event == "installation" and action in ("deleted", "suspend"):
        if connection.execute(_REVOKE_INSTALLATION, values).rowcount:
            audit(connection, org_id, "installation.revoked", installation_id, action)
        _cancel(connection, org_id, _CANCEL_INSTALLATION, values)
    elif event == "installation" and action == "unsuspend":
        if connection.execute(_DELETED, values).scalar_one():
            audit(connection, org_id, "installation.restore_refused", installation_id, "installation_deleted")
        elif connection.execute(_RESTORE_INSTALLATION, values).rowcount:
            audit(connection, org_id, "installation.restored", installation_id, action)
    elif event == "installation_repositories" and action in ("removed", "added"):
        statement = _REVOKE_REPOSITORIES if action == "removed" else _RESTORE_REPOSITORIES
        change = "repository.revoked" if action == "removed" else "repository.restored"
        for repo_id in connection.execute(statement, values).scalars():
            audit(connection, org_id, change, repo_id, action, repo_id)
        if action == "removed":
            _cancel(connection, org_id, _CANCEL_REPOSITORIES, values)
        if len(values["repository_ids"]) >= REPOSITORY_ID_LIMIT:
            audit(connection, org_id, "repository.list_truncated", installation_id, "limit_reached")
            _LOG.warning("repository change needs operator review", extra={"reason": "limit_reached"})
    else:
        audit(connection, org_id, f"{event}.received", installation_id, action or "unknown")


def _cancel(connection: Connection, org_id: UUID, statement, values: dict) -> None:
    for run in connection.execute(statement, values).all():
        audit(connection, org_id, "run.cancelled", run.id, "access_revoked", run.repo_id)
