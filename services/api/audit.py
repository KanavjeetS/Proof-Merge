"""Append audit events and let repository owners read them."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from sqlalchemy import Connection, text

from services.common.database import organization

from .access import OWNERS, require_repository
from .auth import SignedIn
from .context import context_of
from .pagination import DEFAULT_LIMIT, MAX_LIMIT, cursor_parameters, next_cursor
from .schemas import AuditEvent, AuditPage

router = APIRouter(prefix="/v1", tags=["audit"])

_RECORD = text("""
    INSERT INTO proofmerge.audit_events
        (org_id, repo_id, actor_kind, actor_github_user_id, action, resource_id, reason_code)
    VALUES (:org_id, :repo_id, :actor_kind, :user_id, :action, :resource_id, :reason_code)
""")
_EVENTS = """
    SELECT id, created_at, actor_kind, actor_github_user_id, action, resource_id, reason_code
    FROM proofmerge.audit_events
    WHERE org_id = :org_id AND repo_id = :repo_id {after}
    ORDER BY created_at DESC, id DESC LIMIT :limit
"""


def record_event(
    connection: Connection,
    org_id: UUID,
    repo_id: UUID | None,
    user_id: int | None,
    action: str,
    resource_id: UUID,
    reason_code: str,
) -> None:
    connection.execute(_RECORD, {
        "org_id": org_id, "repo_id": repo_id, "actor_kind": "system" if user_id is None else "github_user",
        "user_id": user_id, "action": action, "resource_id": resource_id, "reason_code": reason_code,
    })


@router.get("/audit", operation_id="listAuditEvents", response_model=AuditPage)
def list_events(
    request: Request,
    session: SignedIn,
    repo_id: UUID,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
) -> AuditPage:
    context = context_of(request)
    bounds = cursor_parameters(cursor)
    after = "AND (created_at, id) < (:cursor_at, :cursor_id)" if bounds else ""
    with organization(context.engine, context.org_id) as connection:
        require_repository(connection, context.org_id, session.user_id, repo_id, OWNERS)
        rows = connection.execute(
            text(_EVENTS.format(after=after)),
            {"org_id": context.org_id, "repo_id": repo_id, "limit": limit + 1, **bounds},
        ).mappings().all()
    return AuditPage(
        items=[AuditEvent.model_validate(dict(row)) for row in rows[:limit]],
        next_cursor=next_cursor(list(rows), limit),
    )
