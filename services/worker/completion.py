"""Finish a leased run in one fenced transaction.

Every function here locks the run, rechecks the owner, generation and deadline
after the lock is held, and then writes the terminal state with its findings and
publication intent. A stale or repeated caller changes nothing.
"""

import json
import secrets
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import Connection, text

from packages.core.canonical import digest
from packages.core.evidence import evaluate, parse_evidence
from packages.core.fields import ContractError
from packages.core.workload import parse_descriptor

from .leases import RUN_DEADLINE_SECONDS, Lease, lock_organization

MAX_INFRASTRUCTURE_RETRIES = 2
RETRY_BASE_SECONDS = 30
Outcome = Literal["completed", "requeued", "failed", "cancelled", "stale"]

_OWNED = text("""
    SELECT r.id FROM proofmerge.runs AS r
    WHERE r.org_id = :org_id AND r.repo_id = :repo_id AND r.id = :run_id
      AND r.lease_owner = :owner_id AND r.lease_generation = :generation
      AND r.state IN ('leased', 'running', 'analyzing')
    FOR UPDATE OF r
""")
# Read clocks only after obtaining the row lock, not in the locking SELECT's projection.
_RUN_STATE = text("""
    SELECT cancel_requested_at IS NOT NULL AS cancelled, infrastructure_attempts,
           lease_expires_at > clock_timestamp() AS live,
           COALESCE(started_at, created_at) <= clock_timestamp() - make_interval(secs => :deadline) AS overdue
    FROM proofmerge.runs
    WHERE org_id = :org_id AND repo_id = :repo_id AND id = :run_id
""")
_ACTIVE = text("""
    SELECT count(*) FROM proofmerge.repositories AS repo
    JOIN proofmerge.installations AS install ON (install.org_id, install.id) = (repo.org_id, repo.installation_id)
    WHERE repo.org_id = :org_id AND repo.id = :repo_id AND repo.revoked_at IS NULL AND install.revoked_at IS NULL
""")
_CONTEXT = text("""
    SELECT c.digest AS comparison_digest, p.document AS policy, p.artifact_retention_days, w.descriptor
    FROM proofmerge.comparisons AS c
    JOIN proofmerge.policy_versions AS p ON (p.org_id, p.repo_id, p.id) = (c.org_id, c.repo_id, c.policy_version_id)
    JOIN proofmerge.workload_versions AS w
      ON (w.org_id, w.repo_id, w.id) = (c.org_id, c.repo_id, c.workload_version_id)
    WHERE c.org_id = :org_id AND c.repo_id = :repo_id AND c.id = :comparison_id
""")
# The terminal UPDATE is the acceptance linearization point. A materialized
# decision CTE samples one database clock value for both eligibility and finish time.
_DECISION = "WITH decision AS MATERIALIZED (SELECT clock_timestamp() AS decided_at)"
_FENCE = """
    r.org_id = :org_id AND r.repo_id = :repo_id AND r.id = :run_id
      AND r.lease_owner = :owner_id AND r.lease_generation = :generation
      AND r.state IN ('leased', 'running', 'analyzing')
"""
_ELIGIBLE = """
    r.cancel_requested_at IS NULL
      AND (r.lease_expires_at <= decision.decided_at) = :expired
      AND COALESCE(r.started_at, r.created_at) > decision.decided_at - make_interval(secs => :deadline)
"""
_FINISH_FIELDS = """
    SET state = :state, verdict = :verdict, reason_code = :reason_code, coverage = CAST(:coverage AS jsonb),
        measurements = CAST(:measurements AS jsonb), missingness = CAST(:missingness AS jsonb),
        usage = CAST(:usage AS jsonb), finished_at = decision.decided_at,
        lease_owner = NULL, lease_expires_at = NULL, lease_capability_digest = NULL
"""
_FINISH_ELIGIBLE = text(f"""
    {_DECISION}
    UPDATE proofmerge.runs AS r {_FINISH_FIELDS}
    FROM decision
    WHERE {_FENCE} AND {_ELIGIBLE}
    RETURNING r.id
""")
_FINISH_DUE = text(f"""
    {_DECISION}
    UPDATE proofmerge.runs AS r {_FINISH_FIELDS}
    FROM decision
    WHERE {_FENCE}
      AND ((:state = 'cancelled' AND r.cancel_requested_at IS NOT NULL)
           OR (:state = 'failed' AND :reason_code = 'deadline_exceeded' AND r.cancel_requested_at IS NULL
               AND COALESCE(r.started_at, r.created_at) <= decision.decided_at - make_interval(secs => :deadline)))
    RETURNING r.id
""")
_REQUEUE = text(f"""
    {_DECISION}
    UPDATE proofmerge.runs AS r
    SET state = 'queued', infrastructure_attempts = infrastructure_attempts + 1,
        available_at = decision.decided_at + make_interval(secs => :delay),
        lease_owner = NULL, lease_expires_at = NULL, lease_capability_digest = NULL
    FROM decision
    WHERE {_FENCE} AND {_ELIGIBLE}
    RETURNING r.id
""")
_FINDING = text("""
    INSERT INTO proofmerge.findings (org_id, repo_id, run_id, finding_key, metric, evidence)
    VALUES (:org_id, :repo_id, :run_id, :key, :metric, CAST(:evidence AS jsonb))
""")
_ARTIFACT = text("""
    INSERT INTO proofmerge.artifacts
        (org_id, repo_id, run_id, artifact_key, object_key, content_digest, byte_size, expires_at)
    VALUES (:org_id, :repo_id, :run_id, :artifact_key, :object_key, :content_digest, :byte_size,
            now() + make_interval(days => :retention_days))
""")
_PUBLISH = text("""
    INSERT INTO proofmerge.publication_outbox (org_id, repo_id, comparison_id, run_id, event_kind)
    SELECT org_id, repo_id, comparison_id, :run_id, 'check_finalized'
    FROM proofmerge.check_runs
    WHERE org_id = :org_id AND repo_id = :repo_id AND comparison_id = :comparison_id
""")


@dataclass(frozen=True, slots=True)
class StoredArtifact:
    digest: str
    byte_size: int


def artifact_key(content_digest: str) -> str:
    """Name evidence by content, so a stale runner can never overwrite accepted evidence."""
    return f"evidence-{content_digest[:32]}.json"


def object_key(lease: Lease, content_digest: str) -> str:
    return f"{lease.org_id}/{lease.repo_id}/{lease.run_id}/{artifact_key(content_digest)}"


def _scope(lease: Lease) -> dict:
    return {"org_id": lease.org_id, "repo_id": lease.repo_id, "run_id": lease.run_id}


def _lock(connection: Connection, lease: Lease) -> dict | None:
    lock_organization(connection, lease.org_id)
    if connection.execute(
        _OWNED, {**_scope(lease), "owner_id": lease.owner_id, "generation": lease.generation}
    ).scalar_one_or_none() is None:
        return None
    return _run_state(connection, lease)


def _run_state(connection: Connection, lease: Lease) -> dict:
    """Read the clock after the caller owns the row lock."""
    return dict(connection.execute(
        _RUN_STATE, {**_scope(lease), "deadline": RUN_DEADLINE_SECONDS}
    ).mappings().one())


def _binding(lease: Lease) -> dict:
    return {**_scope(lease), "owner_id": lease.owner_id, "generation": lease.generation,
            "deadline": RUN_DEADLINE_SECONDS}


def _finish(
    connection: Connection, lease: Lease, state: str, reason: str | None,
    report: dict | None = None, *, eligible: bool = False, expired: bool = False,
) -> bool:
    def encoded(field: str) -> str | None:
        return json.dumps(report[field]) if report is not None else None

    updated = connection.execute(_FINISH_ELIGIBLE if eligible else _FINISH_DUE, {
        **_binding(lease),
        "expired": expired,
        "state": state,
        "verdict": report["verdict"] if report else "inconclusive" if state == "failed" else None,
        "reason_code": reason,
        "coverage": encoded("coverage"),
        "measurements": encoded("measurements"),
        "missingness": encoded("missingness"),
        "usage": encoded("usage"),
    }).scalar_one_or_none()
    if updated is None:
        return False
    connection.execute(_PUBLISH, {**_scope(lease), "comparison_id": lease.comparison_id})
    return True


def _finalize_due(connection: Connection, lease: Lease, owned: dict | None = None) -> Outcome:
    """After a guarded transition misses, finalize a due termination or leave a stale owner untouched."""
    current = owned if owned is not None else _run_state(connection, lease)
    if current["cancelled"]:
        return "cancelled" if _finish(connection, lease, "cancelled", "cancel_requested") else "stale"
    if current["overdue"]:
        return "failed" if _finish(connection, lease, "failed", "deadline_exceeded") else "stale"
    return "stale"


def complete_run(connection: Connection, lease: Lease, document: dict, artifact: StoredArtifact) -> Outcome:
    """Evaluate uploaded evidence with the comparison's approved policy and store the result.

    Raises ContractError for evidence that is invalid or belongs to another
    comparison. The caller should then report an infrastructure failure.
    """
    owned = _lock(connection, lease)
    if owned is None or (not owned["live"] and not owned["overdue"]):
        return "stale"
    if connection.execute(_ACTIVE, _scope(lease)).scalar_one() != 1:
        return "stale"
    if owned["cancelled"] or owned["overdue"]:
        return _finalize_due(connection, lease, owned)

    context = connection.execute(_CONTEXT, {**_scope(lease), "comparison_id": lease.comparison_id}).mappings().one()
    evidence = parse_evidence(document)
    if evidence.comparison_digest != context["comparison_digest"]:
        raise ContractError("Evidence belongs to another comparison")
    if artifact.digest != digest(document):
        raise ContractError("The stored object does not match the evidence")
    report = evaluate(evidence, context["policy"], parse_descriptor(context["descriptor"]))

    # Avoid writing rows already known to be past the deadline, but this is only
    # an optimization: a slow artifact/finding insert may consume the remaining budget.
    current = _run_state(connection, lease)
    if current["cancelled"] or current["overdue"] or not current["live"]:
        return _finalize_due(connection, lease, current)

    # Keep speculative evidence in a savepoint. The outer transaction retains the
    # original organization/row locks if the terminal fence misses and we roll back.
    with connection.begin_nested() as savepoint:
        connection.execute(_ARTIFACT, {
            **_scope(lease), "artifact_key": artifact_key(artifact.digest),
            "object_key": object_key(lease, artifact.digest),
            "content_digest": artifact.digest, "byte_size": artifact.byte_size,
            "retention_days": context["artifact_retention_days"],
        })
        for finding in report["findings"]:
            connection.execute(_FINDING, {
                **_scope(lease), "key": finding["key"], "metric": finding["metric"], "evidence": json.dumps(finding),
            })
        reason = {"pass": None, "fail": "budget_exceeded", "inconclusive": "evidence_incomplete"}[report["verdict"]]
        accepted = _finish(connection, lease, "complete", reason, report, eligible=True)
        if not accepted:
            savepoint.rollback()
    return "completed" if accepted else _finalize_due(connection, lease)


def fail_run(connection: Connection, lease: Lease, reason_code: str, *, expired: bool = False) -> Outcome:
    """Requeue an infrastructure failure at most twice, then record an inconclusive failure.

    The worker passes `expired=True` when it reclaims a lease whose owner went away.
    """
    owned = _lock(connection, lease)
    if owned is None or (owned["live"] == expired and not owned["overdue"]):
        return "stale"
    if owned["cancelled"] or owned["overdue"]:
        return _finalize_due(connection, lease, owned)
    attempts = owned["infrastructure_attempts"]
    if attempts < MAX_INFRASTRUCTURE_RETRIES:
        delay = RETRY_BASE_SECONDS * 2**attempts * (0.5 + secrets.randbelow(1000) / 1000)
        updated = connection.execute(
            _REQUEUE, {**_binding(lease), "delay": delay, "expired": expired}
        ).scalar_one_or_none()
        return "requeued" if updated is not None else _finalize_due(connection, lease)
    if _finish(connection, lease, "failed", reason_code, eligible=True, expired=expired):
        return "failed"
    return _finalize_due(connection, lease)


def cancel_run(connection: Connection, lease: Lease) -> Outcome:
    """Acknowledge that the owner stopped after a cancellation request."""
    owned = _lock(connection, lease)
    if owned is None or not owned["cancelled"]:
        return "stale"
    return _finalize_due(connection, lease, owned)

