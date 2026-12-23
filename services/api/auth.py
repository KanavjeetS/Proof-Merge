"""Cookie sessions and the CSRF check for every browser mutation."""

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import Connection, text

from services.common.database import organization

from .access import MEMBERSHIPS
from .context import context_of
from .problems import Problem
from .schemas import Repository, SessionView, User

SESSION_COOKIE = "proofmerge"
SESSION_SECONDS = 12 * 60 * 60
router = APIRouter(prefix="/v1", tags=["session"])

_SESSION = text("""
    SELECT id, github_user_id, github_login FROM proofmerge.web_sessions
    WHERE org_id = :org_id AND token_digest = :digest AND revoked_at IS NULL AND expires_at > now()
""")
_CREATE = text("""
    INSERT INTO proofmerge.web_sessions (org_id, token_digest, github_user_id, github_login, expires_at)
    VALUES (:org_id, :digest, :user_id, :login, now() + make_interval(secs => :seconds))
""")
_REVOKE = text("UPDATE proofmerge.web_sessions SET revoked_at = now() WHERE org_id = :org_id AND id = :id")


@dataclass(frozen=True)
class Session:
    id: UUID
    user_id: int
    login: str
    csrf_token: str


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def csrf_token(token: str) -> str:
    return hmac.new(token.encode("utf-8"), b"csrf", hashlib.sha256).hexdigest()


def create_session(connection: Connection, params: dict) -> str:
    """Store only the digest; the returned token exists nowhere else."""
    token = secrets.token_urlsafe(32)
    connection.execute(_CREATE, {**params, "digest": token_digest(token), "seconds": SESSION_SECONDS})
    return token


def current_session(request: Request) -> Session:
    context = context_of(request)
    token = request.cookies.get(context.public.cookie_name(SESSION_COOKIE))
    row = None
    if token:
        with organization(context.engine, context.org_id) as connection:
            row = connection.execute(
                _SESSION, {"org_id": context.org_id, "digest": token_digest(token)}
            ).mappings().one_or_none()
    if token is None or row is None:
        raise Problem(401, "unauthenticated", "Sign in to continue.")
    return Session(row["id"], row["github_user_id"], row["github_login"], csrf_token(token))


SignedIn = Annotated[Session, Depends(current_session)]


def mutating_session(request: Request, session: SignedIn) -> Session:
    """A cookie alone never authorizes a change: require our origin and the derived token."""
    origins = request.headers.getlist("origin")
    supplied = request.headers.get("x-csrf-token", "")
    if origins != [context_of(request).public.origin] or not hmac.compare_digest(
        supplied.encode("utf-8"), session.csrf_token.encode("ascii")
    ):
        raise Problem(403, "csrf_failed", "The request could not be verified. Reload the page and try again.")
    return session


Mutating = Annotated[Session, Depends(mutating_session)]


@router.get("/session", operation_id="getSession", response_model=SessionView)
def get_session(request: Request, session: SignedIn) -> SessionView:
    context = context_of(request)
    with organization(context.engine, context.org_id) as connection:
        rows = connection.execute(
            text(MEMBERSHIPS + " ORDER BY repo.full_name, repo.id"),
            {"org_id": context.org_id, "user_id": session.user_id},
        ).mappings().all()
    return SessionView(
        user=User(id=session.user_id, login=session.login),
        csrf_token=session.csrf_token,
        repositories=[Repository(id=row["id"], full_name=row["full_name"], role=row["role"]) for row in rows],
    )


@router.post("/auth/logout", operation_id="logout", status_code=204, response_class=Response)
def logout(request: Request, session: Mutating) -> Response:
    context = context_of(request)
    with organization(context.engine, context.org_id) as connection:
        connection.execute(_REVOKE, {"org_id": context.org_id, "id": session.id})
    response = Response(status_code=204)
    response.delete_cookie(
        context.public.cookie_name(SESSION_COOKIE), secure=context.public.secure, httponly=True, samesite="lax"
    )
    return response
