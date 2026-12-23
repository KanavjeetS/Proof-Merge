"""Versioned budget policies. Owners append and approve a version in one transaction."""

from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, Query, Request, Response
from sqlalchemy import text

from packages.core.canonical import SCHEMA, canonical_json
from packages.core.fields import ContractError
from packages.core.policy import parse_policy, policy_digest
from services.common.database import organization

from .access import OWNERS, READERS, require_repository
from .audit import record_event
from .auth import Mutating, SignedIn
from .context import context_of
from .pagination import DEFAULT_LIMIT, MAX_LIMIT, cursor_parameters, next_cursor
from .problems import Problem
from .schemas import Policy, PolicyPage, UpdatePolicy

router = APIRouter(prefix="/v1", tags=["policy"])

_COLUMNS = """p.id, p.version, p.digest, p.document, p.enforcement, p.live_cap_nano_usd,
              p.artifact_retention_days, p.created_by, p.created_at"""
_APPROVED = text(f"""
    SELECT {_COLUMNS} FROM proofmerge.repositories AS repo
    JOIN proofmerge.policy_versions AS p
      ON (p.org_id, p.repo_id, p.id) = (repo.org_id, repo.id, repo.approved_policy_version_id)
    WHERE repo.org_id = :org_id AND repo.id = :repo_id
""")
_VERSIONS = f"""
    SELECT {_COLUMNS} FROM proofmerge.policy_versions AS p
    WHERE p.org_id = :org_id AND p.repo_id = :repo_id {{after}}
    ORDER BY p.created_at DESC, p.id DESC LIMIT :limit
"""
_LOCK = text("SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(:scope, 0))")
_LATEST = text("""
    SELECT COALESCE(max(version), 0) FROM proofmerge.policy_versions WHERE org_id = :org_id AND repo_id = :repo_id
""")
_APPEND = text("""
    INSERT INTO proofmerge.policy_versions
        (org_id, repo_id, id, version, schema_version, digest, document, enforcement, live_cap_nano_usd,
         artifact_retention_days, created_by)
    VALUES (:org_id, :repo_id, :id, :version, :schema_version, :digest, CAST(:document AS jsonb), :enforcement,
            0, :retention_days, :user_id)
""")
_APPROVE = text("""
    UPDATE proofmerge.repositories SET approved_policy_version_id = :id
    WHERE org_id = :org_id AND id = :repo_id
""")


def _tagged(response: Response, row: dict) -> Policy:
    response.headers["ETag"] = f'"{row["version"]}"'
    return Policy.model_validate(row)


@router.get("/repos/{repo_id}/policy", operation_id="getPolicy", response_model=Policy)
def get_policy(request: Request, response: Response, session: SignedIn, repo_id: UUID) -> Policy:
    context = context_of(request)
    with organization(context.engine, context.org_id) as connection:
        require_repository(connection, context.org_id, session.user_id, repo_id, READERS)
        row = connection.execute(_APPROVED, {"org_id": context.org_id, "repo_id": repo_id}).mappings().one_or_none()
    if row is None:
        raise Problem(404, "policy_not_found", "No policy has been approved for this repository.")
    return _tagged(response, dict(row))


@router.get("/repos/{repo_id}/policy/versions", operation_id="listPolicyVersions", response_model=PolicyPage)
def list_versions(
    request: Request,
    session: SignedIn,
    repo_id: UUID,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
) -> PolicyPage:
    context = context_of(request)
    bounds = cursor_parameters(cursor)
    after = "AND (p.created_at, p.id) < (:cursor_at, :cursor_id)" if bounds else ""
    with organization(context.engine, context.org_id) as connection:
        require_repository(connection, context.org_id, session.user_id, repo_id, READERS)
        rows = connection.execute(
            text(_VERSIONS.format(after=after)),
            {"org_id": context.org_id, "repo_id": repo_id, "limit": limit + 1, **bounds},
        ).mappings().all()
    return PolicyPage(
        items=[Policy.model_validate(dict(row)) for row in rows[:limit]],
        next_cursor=next_cursor(list(rows), limit),
    )


@router.put("/repos/{repo_id}/policy", operation_id="updatePolicy", response_model=Policy)
def update_policy(
    request: Request,
    response: Response,
    session: Mutating,
    repo_id: UUID,
    body: UpdatePolicy,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> Policy:
    context = context_of(request)
    scope = {"org_id": context.org_id, "repo_id": repo_id}
    with organization(context.engine, context.org_id) as connection:
        require_repository(connection, context.org_id, session.user_id, repo_id, OWNERS)
        if if_match is None:
            raise Problem(428, "if_match_required", "Send If-Match with the policy version you edited.")
        connection.execute(_LOCK, {"scope": f"policy:{repo_id}"})
        current = connection.execute(_APPROVED, scope).mappings().one_or_none()
        version = current["version"] if current else 0
        if if_match.strip() != f'"{version}"':
            raise Problem(
                409, "policy_version_stale", "The policy changed. Reload it and apply your edit again.",
                current_version=version,
            )
        try:
            parse_policy(body.document)
        except ContractError:
            raise Problem(422, "invalid_policy", "The policy document does not satisfy version 1.") from None
        if body.live_cap_nano_usd:
            raise Problem(422, "live_traffic_unavailable", "Live model traffic is not available. The cap must be 0.")
        policy_id = uuid4()
        connection.execute(_APPEND, {
            **scope, "id": policy_id, "version": connection.execute(_LATEST, scope).scalar_one() + 1,
            "schema_version": SCHEMA, "digest": policy_digest(body.document),
            "document": canonical_json(body.document).decode("ascii"), "enforcement": body.enforcement,
            "retention_days": body.artifact_retention_days, "user_id": session.user_id,
        })
        connection.execute(_APPROVE, {**scope, "id": policy_id})
        record_event(
            connection, context.org_id, repo_id, session.user_id, "policy.approved", policy_id, body.reason_code
        )
        row = connection.execute(_APPROVED, scope).mappings().one()
    return _tagged(response, dict(row))
