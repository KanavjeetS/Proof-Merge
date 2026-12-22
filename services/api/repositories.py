"""Repository overview, setup checks and approved workloads."""

from uuid import UUID

from fastapi import APIRouter, Request
from sqlalchemy import text

from services.common.database import organization

from .access import ANY_MEMBER, READERS, require_repository
from .auth import SignedIn
from .context import context_of
from .schemas import Repository, RunnerStatus, Setup, SetupItem, Workload, WorkloadCase, WorkloadList

RUNNER_FRESH_SECONDS = 120
router = APIRouter(prefix="/v1", tags=["repositories"])

_CONFIGURATION = text("""
    SELECT approved_policy_version_id IS NOT NULL AS policy, default_workload_version_id IS NOT NULL AS workload
    FROM proofmerge.repositories WHERE org_id = :org_id AND id = :repo_id
""")
_RUNNERS = text("""
    SELECT name, last_seen_at,
           COALESCE(last_seen_at > now() - make_interval(secs => :fresh), false) AS ok
    FROM proofmerge.runners WHERE org_id = :org_id AND revoked_at IS NULL ORDER BY name
""")
_WORKLOADS = text("""
    SELECT w.id, w.workload_key AS key, w.version, w.bundle_digest AS digest, w.descriptor, w.created_at,
           w.id IS NOT DISTINCT FROM repo.default_workload_version_id AS is_default
    FROM proofmerge.workload_versions AS w
    JOIN proofmerge.repositories AS repo ON (repo.org_id, repo.id) = (w.org_id, w.repo_id)
    WHERE w.org_id = :org_id AND w.repo_id = :repo_id
    ORDER BY w.workload_key, w.version DESC
""")


def _item(ok: bool, code: str, remedy: str) -> SetupItem:
    return SetupItem(ok=ok, code="ready" if ok else code, remedy=None if ok else remedy)


@router.get("/repos/{repo_id}", operation_id="getRepository", response_model=Repository)
def get_repository(request: Request, session: SignedIn, repo_id: UUID) -> Repository:
    context = context_of(request)
    with organization(context.engine, context.org_id) as connection:
        access = require_repository(connection, context.org_id, session.user_id, repo_id, ANY_MEMBER)
    return Repository.model_validate({"id": access.repo_id, "full_name": access.full_name, "role": access.role})


@router.get("/repos/{repo_id}/setup", operation_id="getRepositorySetup", response_model=Setup)
def get_setup(request: Request, session: SignedIn, repo_id: UUID) -> Setup:
    context = context_of(request)
    with organization(context.engine, context.org_id) as connection:
        require_repository(connection, context.org_id, session.user_id, repo_id, READERS)
        configured = connection.execute(
            _CONFIGURATION, {"org_id": context.org_id, "repo_id": repo_id}
        ).mappings().one()
        runners = [
            RunnerStatus.model_validate(dict(row))
            for row in connection.execute(
                _RUNNERS, {"org_id": context.org_id, "fresh": RUNNER_FRESH_SECONDS}
            ).mappings()
        ]
    return Setup(
        # Access already required an active installation; a revoked one hides the repository.
        installation=_item(True, "installation_revoked", "Install the GitHub App again."),
        policy=_item(configured["policy"], "policy_missing", "Ask a repository owner to approve a policy."),
        workload=_item(configured["workload"], "workload_missing", "Register a default workload for the repository."),
        runner=_item(
            any(runner.ok for runner in runners), "runner_offline",
            "Start a runner with a current token and check that it can reach the gateway.",
        ),
        runners=runners,
    )


@router.get("/repos/{repo_id}/workloads", operation_id="listWorkloads", response_model=WorkloadList)
def list_workloads(request: Request, session: SignedIn, repo_id: UUID) -> WorkloadList:
    context = context_of(request)
    with organization(context.engine, context.org_id) as connection:
        require_repository(connection, context.org_id, session.user_id, repo_id, READERS)
        rows = connection.execute(_WORKLOADS, {"org_id": context.org_id, "repo_id": repo_id}).mappings().all()
    # Holdout labels stay out of the response so that nobody tunes a change against them.
    return WorkloadList(items=[
        Workload.model_validate({
            **row,
            "kind": row["descriptor"].get("kind"),
            "cases": [WorkloadCase.model_validate(case) for case in row["descriptor"].get("cases", [])],
        })
        for row in rows
    ])
