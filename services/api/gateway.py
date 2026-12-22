"""Runner-facing routes: claim work, keep the lease alive and hand back evidence.

Runners send observations, never verdicts. Every write is fenced by the lease
generation and a per-run capability.
"""

import secrets
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header, Request, Response
from pydantic import BaseModel, Field, StrictInt
from sqlalchemy import Connection, Engine, text

from packages.core.canonical import canonical_json, digest
from packages.core.evidence import parse_evidence
from services.common.database import organization
from services.common.evidence_store import EvidenceStore
from services.worker.completion import (
    Outcome,
    StoredArtifact,
    cancel_run,
    complete_run,
    fail_run,
    object_key,
)
from services.worker.leases import Lease, claim_lease, find_lease, heartbeat_lease

from .auth import token_digest
from .problems import Problem
from .schemas import RequestModel, Timestamp

HEARTBEAT_SECONDS = 20
router = APIRouter(prefix="/v1/runner", tags=["runner"])
Authorization = Annotated[str | None, Header()]
Generation = Annotated[StrictInt, Field(ge=1, le=2_147_483_647)]

_RUNNER = text("""
    SELECT id FROM proofmerge.runners
    WHERE org_id = :org_id AND token_digest = :digest AND revoked_at IS NULL
""")
_SEEN = text("UPDATE proofmerge.runners SET last_seen_at = now() WHERE org_id = :org_id AND id = :id")
_WORK = text("""
    SELECT repo.full_name, repo.github_repository_id, c.digest AS comparison_digest, c.manifest,
           p.document AS policy, w.workload_key AS key, w.version, w.bundle_digest AS digest
    FROM proofmerge.comparisons AS c
    JOIN proofmerge.repositories AS repo ON (repo.org_id, repo.id) = (c.org_id, c.repo_id)
    JOIN proofmerge.policy_versions AS p ON (p.org_id, p.repo_id, p.id) = (c.org_id, c.repo_id, c.policy_version_id)
    JOIN proofmerge.workload_versions AS w
      ON (w.org_id, w.repo_id, w.id) = (c.org_id, c.repo_id, c.workload_version_id)
    WHERE c.org_id = :org_id AND c.repo_id = :repo_id AND c.id = :comparison_id
""")
_RUNNING = text("""
    UPDATE proofmerge.runs SET state = 'running'
    WHERE org_id = :org_id AND repo_id = :repo_id AND id = :run_id AND state = 'leased'
""")
_CANCEL_REQUESTED = text("""
    SELECT cancel_requested_at IS NOT NULL FROM proofmerge.runs
    WHERE org_id = :org_id AND repo_id = :repo_id AND id = :run_id
""")


@dataclass(frozen=True)
class GatewayContext:
    engine: Engine
    org_id: UUID
    store: EvidenceStore


class LeasedRepository(BaseModel):
    full_name: str
    github_repository_id: int


class LeasedWorkload(BaseModel):
    key: str
    version: int
    digest: str


class LeasedRun(BaseModel):
    run_id: UUID
    generation: int
    capability: str
    expires_at: Timestamp
    heartbeat_seconds: int
    repository: LeasedRepository
    comparison_digest: str
    manifest: dict
    policy: dict
    workload: LeasedWorkload


class Heartbeat(RequestModel):
    generation: Generation


class Renewed(BaseModel):
    expires_at: Timestamp


class Completion(RequestModel):
    generation: Generation
    outcome: Literal["evidence", "infrastructure_error", "cancelled"]
    evidence: dict | None = None
    reason_code: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")] | None = None


class Completed(BaseModel):
    outcome: Literal["completed", "requeued", "failed", "cancelled"]


def _context(request: Request) -> GatewayContext:
    return request.app.state.context


def _bearer(authorization: str | None) -> str:
    """Return the digest of the presented secret; the secret itself is never stored."""
    scheme, _, secret = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not 16 <= len(secret) <= 256:
        raise Problem(401, "unauthenticated", "A valid bearer credential is required.",
                      headers={"WWW-Authenticate": "Bearer"})
    return token_digest(secret)


def _lease_lost() -> Problem:
    return Problem(409, "lease_lost", "This lease no longer allows changes to the run. Stop working on it.")


@router.post("/leases", operation_id="claimLease", response_model=LeasedRun, responses={204: {"description": "Idle"}})
def claim(request: Request, authorization: Authorization = None) -> LeasedRun | Response:
    context = _context(request)
    presented = _bearer(authorization)
    with organization(context.engine, context.org_id) as connection:
        runner_id = connection.execute(
            _RUNNER, {"org_id": context.org_id, "digest": presented}
        ).scalar_one_or_none()
        if runner_id is None:
            raise Problem(401, "unauthenticated", "A valid bearer credential is required.",
                          headers={"WWW-Authenticate": "Bearer"})
        connection.execute(_SEEN, {"org_id": context.org_id, "id": runner_id})
    capability = secrets.token_urlsafe(32)
    with organization(context.engine, context.org_id) as connection:
        lease = claim_lease(connection, context.org_id, runner_id, token_digest(capability))
        if lease is None:
            return Response(status_code=204)
        work = connection.execute(_WORK, {
            "org_id": lease.org_id, "repo_id": lease.repo_id, "comparison_id": lease.comparison_id,
        }).mappings().one()
    return LeasedRun.model_validate({
        "run_id": lease.run_id,
        "generation": lease.generation,
        "capability": capability,
        "expires_at": lease.expires_at,
        "heartbeat_seconds": HEARTBEAT_SECONDS,
        "repository": {"full_name": work["full_name"], "github_repository_id": work["github_repository_id"]},
        "comparison_digest": work["comparison_digest"],
        "manifest": work["manifest"],
        "policy": work["policy"],
        "workload": {"key": work["key"], "version": work["version"], "digest": work["digest"]},
    })


def _resolve(connection: Connection, context: GatewayContext, run_id: UUID, generation: int, presented: str) -> Lease:
    lease = find_lease(connection, context.org_id, run_id, generation, presented)
    if lease is None:
        raise _lease_lost()
    connection.execute(_SEEN, {"org_id": context.org_id, "id": lease.owner_id})
    return lease


@router.post("/leases/{run_id}/heartbeat", operation_id="heartbeatLease", response_model=Renewed)
def heartbeat(request: Request, run_id: UUID, body: Heartbeat, authorization: Authorization = None) -> Renewed:
    context = _context(request)
    presented = _bearer(authorization)
    cancelled = False
    with organization(context.engine, context.org_id) as connection:
        lease = _resolve(connection, context, run_id, body.generation, presented)
        scope = {"org_id": lease.org_id, "repo_id": lease.repo_id, "run_id": lease.run_id}
        renewed = heartbeat_lease(connection, lease)
        if renewed is None:
            cancelled = connection.execute(_CANCEL_REQUESTED, scope).scalar_one()
        else:
            connection.execute(_RUNNING, scope)
    if cancelled:
        raise Problem(409, "cancel_requested", "Cancellation was requested. Stop and report it.")
    if renewed is None:
        raise _lease_lost()
    return Renewed(expires_at=renewed.expires_at)


@router.post("/leases/{run_id}/complete", operation_id="completeLease", response_model=Completed)
def complete(request: Request, run_id: UUID, body: Completion, authorization: Authorization = None) -> Completed:
    context = _context(request)
    presented = _bearer(authorization)
    if body.outcome == "evidence" and body.evidence is None:
        raise Problem(422, "evidence_required", "An evidence outcome needs an evidence document.")
    with organization(context.engine, context.org_id) as connection:
        lease = _resolve(connection, context, run_id, body.generation, presented)

    if body.outcome == "evidence" and body.evidence is not None:
        outcome = _accept(context, lease, body.evidence)
    else:
        with organization(context.engine, context.org_id) as connection:
            if body.outcome == "cancelled":
                outcome = cancel_run(connection, lease)
            else:
                outcome = fail_run(connection, lease, body.reason_code or "runner_error")
    if outcome == "stale":
        raise _lease_lost()
    return Completed(outcome=outcome)


def _accept(context: GatewayContext, lease: Lease, document: dict) -> Outcome:
    """Validate, store and then record. An object left by a failed transaction is collected by the worker."""
    try:
        parse_evidence(document)
        data = canonical_json(document)
        artifact = StoredArtifact(digest(document), len(data))
        context.store.put(object_key(lease, artifact.digest), data)
        with organization(context.engine, context.org_id) as connection:
            return complete_run(connection, lease, document, artifact)
    except ValueError:
        # Covers contract violations, implausible usage and oversized documents.
        with organization(context.engine, context.org_id) as connection:
            if fail_run(connection, lease, "invalid_evidence") == "stale":
                raise _lease_lost() from None
        raise Problem(422, "invalid_evidence", "The evidence was rejected and recorded as a failed attempt.") from None
