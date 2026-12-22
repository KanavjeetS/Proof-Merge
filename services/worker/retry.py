"""Claim bookkeeping shared by the receipt and outbox queues.

A claimed row is marked `in_flight` and hidden until its claim expires, so no
transaction stays open while GitHub is called and a crashed worker's row returns.
"""

import secrets
from uuid import UUID

from sqlalchemy import Connection, text

from .github import RateLimited

IN_FLIGHT = "in_flight"
CLAIM_SECONDS = 300
_RATE_LIMIT_ALLOWANCE = 5

_AUDIT = text("""
    INSERT INTO proofmerge.audit_events (org_id, repo_id, actor_kind, action, resource_id, reason_code)
    VALUES (:org_id, :repo_id, 'system', :action, :resource_id, :reason)
""")


def audit(
    connection: Connection, org_id: UUID, action: str, resource_id: UUID, reason: str, repo_id: UUID | None = None
) -> None:
    connection.execute(_AUDIT, {
        "org_id": org_id, "repo_id": repo_id, "action": action, "resource_id": resource_id, "reason": reason,
    })


def retry_delay(error: Exception, attempts: int, *, limit: int, cap: int) -> float | None:
    """Return the jittered wait before the next attempt, or None to give up.

    A rate limit says nothing about the request, so it is allowed many more attempts.
    """
    if isinstance(error, RateLimited):
        limit *= _RATE_LIMIT_ALLOWANCE
    if attempts >= limit:
        return None
    delay = min(cap, 15 * 2 ** min(attempts - 1, 12)) * (0.5 + secrets.randbelow(1000) / 1000)
    if isinstance(error, RateLimited):
        delay = max(delay, error.retry_after)
    return delay
