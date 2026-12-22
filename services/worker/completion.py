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

from .leases import Lease, lock_organization

MAX_INFRASTRUCTURE_RETRIES = 2
RETRY_BASE_SECONDS = 30
Outcome = Literal["completed", "requeued", "failed", "cancelled", "stale"]

_OWNED = text("""
    SELECT r.cancel_requested_at IS NOT NULL AS cancelled, r.infrastructure_attempts,
           r.lease_expires_at > clock_timestamp() AS live
    FROM proofmerge.runs AS r
    WHERE r.org_id = :org_id AND r.repo_id = :repo_id AND r.id = :run_id
      AND r.lease_owner = :owner_id AND r.lease_generation = :generation
      AND r.state IN ('leased', 'running', 'analyzing')
    FOR UPDATE OF r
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
_FINISH = text("""
    UPDATE proofmerge.runs
    SET state = :state, verdict = :verdict, reason_code = :reason_code, coverage = CAST(:coverage AS jsonb),
        measurements = CAST(:measurements AS jsonb), missingness = CAST(:missingness AS jsonb),
        usage = CAST(:usage AS jsonb), finished_at = clock_timestamp(),
        lease_owner = NULL, lease_expires_at = NULL, lease_capability_digest = NULL
    WHERE org_id = :org_id AND repo_id = :repo_id AND id = :run_id
""")
_REQUEUE = text("""
    UPDATE proofmerge.runs
    SET state = 'queued', infrastructure_attempts = infrastructure_attempts + 1,
        available_at = clock_timestamp() + make_interval(secs => :delay),
        lease_owner = NULL, lease_expires_at = NULL, lease_capability_digest = NULL
    WHERE org_id = :org_id AND repo_id = :repo_id AND id = :run_id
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
    row = connection.execute(
        _OWNED, {**_scope(lease), "owner_id": lease.owner_id, "generation": lease.generation}
    ).mappings().one_or_none()
    return dict(row) if row is not None else None


def _finish(connection: Connection, lease: Lease, state: str, reason: str | None, report: dict | None = None) -> None:
    def encoded(field: str) -> str | None:
        return json.dumps(report[field]) if report is not None else None

    connection.execute(_FINISH, {
        **_scope(lease),
        "state": state,
        "verdict": report["verdict"] if report else "inconclusive" if state == "failed" else None,
        "reason_code": reason,
        "coverage": encoded("coverage"),
        "measurements": encoded("measurements"),
        "missingness": encoded("missingness"),
        "usage": encoded("usage"),
    })
    connection.execute(_PUBLISH, {**_scope(lease), "comparison_id": lease.comparison_id})


def complete_run(connection: Connection, lease: Lease, document: dict, artifact: StoredArtifact) -> Outcome:
    """Evaluate uploaded evidence with the comparison's approved policy and store the result.

    Raises ContractError for evidence that is invalid or belongs to another
    comparison. The caller should then report an infrastructure failure.
    """
    owned = _lock(connection, lease)
    if owned is None or not owned["live"]:
        return "stale"
    if connection.execute(_ACTIVE, _scope(lease)).scalar_one() != 1:
        return "stale"
    if owned["cancelled"]:
        _finish(connection, lease, "cancelled", "cancel_requested")
        return "cancelled"

    context = connection.execute(_CONTEXT, {**_scope(lease), "comparison_id": lease.comparison_id}).mappings().one()
    evidence = parse_evidence(document)
    if evidence.comparison_digest != context["comparison_digest"]:
        raise ContractError("Evidence belongs to another comparison")
    if artifact.digest != digest(document):
        raise ContractError("The stored object does not match the evidence")
    report = evaluate(evidence, context["policy"], parse_descriptor(context["descriptor"]))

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
    _finish(connection, lease, "complete", reason, report)
    return "completed"


def fail_run(connection: Connection, lease: Lease, reason_code: str, *, expired: bool = False) -> Outcome:
    """Requeue an infrastructure failure at most twice, then record an inconclusive failure.

    The worker passes `expired=True` when it reclaims a lease whose owner went away.
    """
    owned = _lock(connection, lease)
    if owned is None or owned["live"] == expired:
        return "stale"
    if owned["cancelled"]:
        _finish(connection, lease, "cancelled", "cancel_requested")
        return "cancelled"
    attempts = owned["infrastructure_attempts"]
    if attempts < MAX_INFRASTRUCTURE_RETRIES:
        delay = RETRY_BASE_SECONDS * 2**attempts * (0.5 + secrets.randbelow(1000) / 1000)
        connection.execute(_REQUEUE, {**_scope(lease), "delay": delay})
        return "requeued"
    _finish(connection, lease, "failed", reason_code)
    return "failed"


def cancel_run(connection: Connection, lease: Lease) -> Outcome:
    """Acknowledge that the owner stopped after a cancellation request."""
    owned = _lock(connection, lease)
    if owned is None or not owned["cancelled"]:
        return "stale"
    _finish(connection, lease, "cancelled", "cancel_requested")
    return "cancelled"

