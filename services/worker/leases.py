"""PostgreSQL lease operations under a verified organization context."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import Integer, Uuid, bindparam, text
from sqlalchemy.engine import Connection

# One run gets a single execution budget from its first successful claim.
RUN_DEADLINE_SECONDS = 15 * 60


@dataclass(frozen=True, slots=True)
class Lease:
    org_id: UUID
    repo_id: UUID
    run_id: UUID
    comparison_id: UUID
    owner_id: UUID
    generation: int
    expires_at: datetime
    state: str


_SCOPE = text("""
    SELECT pg_catalog.set_config('proofmerge.org_id', :scope, true)
    WHERE NULLIF(pg_catalog.current_setting('proofmerge.org_id', true), '') IS NULL
       OR pg_catalog.current_setting('proofmerge.org_id', true) = :scope
""")
_LOCK = text("""
    SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(:scope, 673449249))
""")
_RETURNING = """
    RETURNING r.org_id, r.repo_id, r.id AS run_id, r.comparison_id,
              r.lease_owner AS owner_id, r.lease_generation AS generation,
              r.lease_expires_at AS expires_at, r.state
"""
_CLAIM = text("""
    WITH live AS MATERIALIZED (
        SELECT repo_id, count(*) AS leases
        FROM proofmerge.runs
        WHERE org_id = :org_id AND lease_owner IS NOT NULL
          AND lease_expires_at > statement_timestamp()
        GROUP BY repo_id
    ), candidate AS MATERIALIZED (
        SELECT r.org_id, r.repo_id, r.id
        FROM proofmerge.runs AS r
        JOIN proofmerge.repositories AS repo ON (repo.org_id, repo.id) = (r.org_id, r.repo_id)
        JOIN proofmerge.installations AS install
          ON (install.org_id, install.id) = (repo.org_id, repo.installation_id)
        LEFT JOIN live ON live.repo_id = r.repo_id
        WHERE r.org_id = :org_id AND r.state = 'queued' AND r.cancel_requested_at IS NULL
          AND r.available_at <= statement_timestamp()
          AND (r.started_at IS NULL OR r.started_at > statement_timestamp() - make_interval(secs => :deadline))
          AND repo.revoked_at IS NULL AND install.revoked_at IS NULL
          AND COALESCE(live.leases, 0) < 2
          AND COALESCE((SELECT sum(leases) FROM live), 0) < 10
        ORDER BY r.created_at, r.id
        LIMIT 1
        FOR UPDATE OF r SKIP LOCKED
    )
    UPDATE proofmerge.runs AS r
    SET state = 'leased', lease_owner = :owner_id, lease_generation = r.lease_generation + 1,
        lease_capability_digest = :capability_digest, started_at = COALESCE(r.started_at, statement_timestamp()),
        lease_expires_at = LEAST(statement_timestamp() + interval '90 seconds',
                                 COALESCE(r.started_at, statement_timestamp()) + make_interval(secs => :deadline))
    FROM candidate
    WHERE (r.org_id, r.repo_id, r.id) = (candidate.org_id, candidate.repo_id, candidate.id)
""" + _RETURNING).bindparams(bindparam("org_id", type_=Uuid), bindparam("owner_id", type_=Uuid))

_OWNED = """
    r.org_id = :org_id AND r.repo_id = :repo_id AND r.id = :run_id
      AND r.lease_owner = :owner_id AND r.lease_generation = :generation
      AND r.state IN ('leased', 'running', 'analyzing')
"""
_LEASE_BINDINGS = (
    bindparam("org_id", type_=Uuid),
    bindparam("repo_id", type_=Uuid),
    bindparam("run_id", type_=Uuid),
    bindparam("owner_id", type_=Uuid),
    bindparam("generation", type_=Integer),
)
_LOCK_OWNED = text(f"""
    SELECT r.id FROM proofmerge.runs AS r WHERE {_OWNED} FOR UPDATE OF r
""").bindparams(*_LEASE_BINDINGS)

_RENEW = text(f"""
    UPDATE proofmerge.runs AS r
    SET lease_expires_at = LEAST(statement_timestamp() + interval '90 seconds',
                                 COALESCE(r.started_at, r.created_at) + make_interval(secs => :deadline))
    FROM proofmerge.repositories AS repo
    JOIN proofmerge.installations AS install
      ON (install.org_id, install.id) = (repo.org_id, repo.installation_id)
    WHERE {_OWNED}
      AND (repo.org_id, repo.id) = (r.org_id, r.repo_id)
      AND repo.revoked_at IS NULL AND install.revoked_at IS NULL
      AND r.cancel_requested_at IS NULL
      AND r.lease_expires_at > statement_timestamp()
      AND COALESCE(r.started_at, r.created_at) > statement_timestamp() - make_interval(secs => :deadline)
    {_RETURNING}
""").bindparams(*_LEASE_BINDINGS)


def lock_organization(connection: Connection, org_id: UUID) -> None:
    """Bind the caller's verified scope and serialize lease changes until commit.

    Revocation and lease recovery should use this lock before modifying their
    rows. The caller should commit promptly before starting or resuming work.
    """
    if connection.dialect.name != "postgresql" or not connection.in_transaction():
        raise ValueError("Lease operations require an active PostgreSQL transaction")
    if getattr(connection.connection.dbapi_connection, "autocommit", False):
        raise ValueError("Lease operations require autocommit to be disabled")
    if connection.get_isolation_level() != "READ COMMITTED":
        raise ValueError("Lease operations require READ COMMITTED isolation")
    if not isinstance(org_id, UUID):
        raise TypeError("Expected a verified organization UUID")

    scope = {"scope": str(org_id)}
    if connection.execute(_SCOPE, scope).scalar_one_or_none() is None:
        raise ValueError("The transaction is already scoped to another organization")
    connection.execute(_LOCK, scope).close()


def claim_lease(
    connection: Connection, org_id: UUID, worker_id: UUID, capability_digest: str | None = None
) -> Lease | None:
    """Claim the oldest eligible queued run with capacity in the verified organization.

    `capability_digest` is the SHA-256 digest of the secret that the claimant must
    present for this run. Only the digest is stored.
    """
    lock_organization(connection, org_id)
    row = connection.execute(
        _CLAIM, {"org_id": org_id, "owner_id": worker_id, "capability_digest": capability_digest,
                 "deadline": RUN_DEADLINE_SECONDS}
    ).mappings().one_or_none()
    return Lease(**row) if row is not None else None


def heartbeat_lease(connection: Connection, lease: Lease) -> Lease | None:
    """Renew a current lease. Return None when it should stop processing."""
    lock_organization(connection, lease.org_id)
    binding = {
        "org_id": lease.org_id,
        "repo_id": lease.repo_id,
        "run_id": lease.run_id,
        "owner_id": lease.owner_id,
        "generation": lease.generation,
    }
    # Take the row lock before testing the deadline so a lock wait cannot revive an expired lease.
    if connection.execute(_LOCK_OWNED, binding).scalar_one_or_none() is None:
        return None
    row = connection.execute(_RENEW, {**binding, "deadline": RUN_DEADLINE_SECONDS}).mappings().one_or_none()
    return Lease(**row) if row is not None else None


_FIND = text("""
    SELECT r.org_id, r.repo_id, r.id AS run_id, r.comparison_id, r.lease_owner AS owner_id,
           r.lease_generation AS generation, r.lease_expires_at AS expires_at, r.state
    FROM proofmerge.runs AS r
    JOIN proofmerge.runners AS runner ON (runner.org_id, runner.id) = (r.org_id, r.lease_owner)
    WHERE r.org_id = :org_id AND r.id = :run_id AND r.lease_generation = :generation
      AND r.lease_capability_digest = :capability_digest AND runner.revoked_at IS NULL
""").bindparams(bindparam("org_id", type_=Uuid), bindparam("run_id", type_=Uuid))


def find_lease(
    connection: Connection, org_id: UUID, run_id: UUID, generation: int, capability_digest: str
) -> Lease | None:
    """Resolve a presented capability to its lease. Expiry is checked by the operation that follows."""
    lock_organization(connection, org_id)
    row = connection.execute(
        _FIND,
        {"org_id": org_id, "run_id": run_id, "generation": generation, "capability_digest": capability_digest},
    ).mappings().one_or_none()
    return Lease(**row) if row is not None else None
