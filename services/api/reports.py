"""Read one run: its report, its findings and its evidence artifacts."""

import json
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Request, Response
from sqlalchemy import Connection, text

from packages.core.policy import decide
from services.common.database import organization
from services.common.evidence_store import EvidenceUnavailable

from .access import READERS, require_run
from .auth import SignedIn
from .context import Context, context_of
from .etags import conditional
from .problems import Problem
from .runs import with_current
from .schemas import (
    Artifact,
    Decision,
    FindingDetail,
    FindingEvidence,
    FindingSummary,
    PairedAttempts,
    ReplayArguments,
    Revisions,
    RunDetail,
    Usage,
)

router = APIRouter(prefix="/v1", tags=["runs"])
EvidenceStatus = Literal["available", "expired", "unavailable"]

_RUN = text(with_current("""
    SELECT r.id, r.org_id, r.repo_id, r.comparison_id, r.state, r.verdict, r.reason_code, r.coverage, r.enforcement,
           r.attempt,
           r.parent_run_id, r.superseded_by_run_id, r.created_at, r.started_at, r.finished_at,
           r.cancel_requested_at IS NOT NULL AS cancel_requested, r.measurements, r.missingness, r.usage,
           c.pull_number, c.pull_author AS author, c.mode, c.base_sha, c.head_sha, c.target_sha,
           c.digest AS comparison_digest, p.version AS policy_version, w.workload_key,
           w.version AS workload_version, w.descriptor->>'kind' AS workload_kind
    FROM proofmerge.runs AS r
    JOIN proofmerge.comparisons AS c ON (c.org_id, c.repo_id, c.id) = (r.org_id, r.repo_id, r.comparison_id)
    JOIN proofmerge.policy_versions AS p ON (p.org_id, p.repo_id, p.id) = (c.org_id, c.repo_id, c.policy_version_id)
    JOIN proofmerge.workload_versions AS w
      ON (w.org_id, w.repo_id, w.id) = (c.org_id, c.repo_id, c.workload_version_id)
    WHERE r.org_id = :org_id AND r.repo_id = :repo_id AND r.id = :run_id
"""))
_FINDINGS = text("""
    SELECT evidence FROM proofmerge.findings
    WHERE org_id = :org_id AND repo_id = :repo_id AND run_id = :run_id ORDER BY finding_key
""")
_FINDING = text("""
    SELECT evidence FROM proofmerge.findings
    WHERE org_id = :org_id AND repo_id = :repo_id AND run_id = :run_id AND finding_key = :key
""")
_ARTIFACTS = text("""
    SELECT artifact_key, object_key, content_digest, byte_size, expires_at,
           deleted_at IS NOT NULL OR expires_at <= now() AS expired
    FROM proofmerge.artifacts
    WHERE org_id = :org_id AND repo_id = :repo_id AND run_id = :run_id ORDER BY artifact_key
""")


def _run_scope(connection: Connection, context: Context, user_id: int, run_id: UUID) -> dict:
    access = require_run(connection, context.org_id, user_id, run_id, READERS)
    return {"org_id": context.org_id, "repo_id": access.repo_id, "run_id": run_id}


def _decision(state: str, verdict: str | None, enforcement: str, *, withdrawn: bool) -> Decision | None:
    """A withdrawn result has no conclusion: GitHub no longer shows it for the pull request."""
    if state not in {"complete", "failed", "cancelled", "superseded"}:
        return None
    decision = decide(state, verdict)
    conclusion = decision.enforced if enforcement == "enforced" else decision.advisory
    return Decision.model_validate({
        "outcome": decision.outcome, "exit_code": decision.exit_code,
        "check_conclusion": None if withdrawn else conclusion,
    })


def _usage(stored: dict | None) -> Usage | None:
    """Send money as decimal strings so a browser never rounds it."""
    if stored is None:
        return None
    arms = {}
    for arm, summary in stored.items():
        total = summary["total_nano_usd"]
        arms[arm] = {**summary, "total_nano_usd": None if total is None else str(total)}
    return Usage.model_validate(arms)


@router.get("/runs/{run_id}", operation_id="getRun", response_model=RunDetail)
def get_run(request: Request, session: SignedIn, run_id: UUID) -> Response:
    context = context_of(request)
    with organization(context.engine, context.org_id) as connection:
        scope = _run_scope(connection, context, session.user_id, run_id)
        run = connection.execute(_RUN, scope).mappings().one()
        findings = connection.execute(_FINDINGS, scope).scalars().all()
        artifacts = connection.execute(_ARTIFACTS, scope).mappings().all()
    summaries = [FindingSummary.model_validate(finding) for finding in findings]
    summaries.sort(key=lambda item: (-abs(item.delta or 0), item.key))
    detail = RunDetail.model_validate({
        **run,
        "decision": _decision(
            run["state"], run["verdict"], run["enforcement"],
            withdrawn=run["pull_number"] is not None and not run["current"],
        ),
        "revisions": Revisions(mode=run["mode"], base=run["base_sha"], head=run["head_sha"], target=run["target_sha"]),
        "measurements": run["measurements"] or [],
        "missingness": run["missingness"] or [],
        "findings": summaries,
        "usage": _usage(run["usage"]),
        "artifacts": [
            Artifact(
                key=row["artifact_key"], size=row["byte_size"], digest=row["content_digest"],
                expires_at=row["expires_at"], expired=row["expired"],
            )
            for row in artifacts
        ],
    })
    return conditional(request, detail)


def _attempts(context: Context, artifacts: list, case: str) -> tuple[EvidenceStatus, PairedAttempts | None]:
    evidence = [row for row in artifacts if row["artifact_key"].startswith("evidence-")]
    if not evidence:
        return "unavailable", None
    if evidence[0]["expired"]:
        return "expired", None
    try:
        data = context.store.get(evidence[0]["object_key"], evidence[0]["content_digest"])
    except (EvidenceUnavailable, OSError):
        return "unavailable", None
    stored = json.loads(data)["cases"].get(case)
    if stored is None:
        return "unavailable", None
    return "available", PairedAttempts(base=stored["base"], head=stored["head"])


@router.get("/runs/{run_id}/findings/{key}", operation_id="getFinding", response_model=FindingDetail)
def get_finding(request: Request, session: SignedIn, run_id: UUID, key: str) -> FindingDetail:
    """The key holds percent escapes, so clients encode it once more as a path segment."""
    context = context_of(request)
    with organization(context.engine, context.org_id) as connection:
        scope = _run_scope(connection, context, session.user_id, run_id)
        stored = connection.execute(_FINDING, {**scope, "key": key}).scalar_one_or_none()
        if stored is None:
            raise Problem(404, "finding_not_found", "The finding was not found.")
        run = connection.execute(_RUN, scope).mappings().one()
        artifacts = connection.execute(_ARTIFACTS, scope).mappings().all()
    finding = FindingEvidence.model_validate(stored)
    status, attempts = _attempts(context, list(artifacts), finding.case)
    command = f"proofmerge compare --demo --case {finding.case}" if run["workload_kind"] == "bundled-lab" else None
    return FindingDetail(
        run_id=run_id,
        finding=finding,
        evidence_status=status,
        attempts=attempts,
        replay=ReplayArguments(
            case=finding.case, base=run["base_sha"], head=run["head_sha"], workload_key=run["workload_key"],
            workload_version=run["workload_version"], comparison_digest=run["comparison_digest"], command=command,
        ),
    )


@router.get(
    "/runs/{run_id}/artifacts/{key}",
    operation_id="downloadArtifact",
    response_class=Response,
    responses={200: {"content": {"application/json": {"schema": {"type": "string", "format": "binary"}}}}},
)
def download_artifact(request: Request, session: SignedIn, run_id: UUID, key: str) -> Response:
    context = context_of(request)
    with organization(context.engine, context.org_id) as connection:
        scope = _run_scope(connection, context, session.user_id, run_id)
        rows = connection.execute(_ARTIFACTS, scope).mappings().all()
    artifact = next((row for row in rows if row["artifact_key"] == key), None)
    if artifact is None:
        raise Problem(404, "artifact_not_found", "The artifact was not found.")
    if artifact["expired"]:
        raise Problem(410, "artifact_expired", "The artifact passed its retention period.")
    try:
        data = context.store.get(artifact["object_key"], artifact["content_digest"])
    except (EvidenceUnavailable, OSError):
        raise Problem(503, "artifact_unavailable", "The stored artifact cannot be read right now.") from None
    return Response(
        data,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{artifact["artifact_key"]}"'},
    )
