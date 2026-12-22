"""GitHub OAuth web flow and the repository memberships it proves.

The user token is used for the requests in the callback and then discarded.
"""

import base64
import hashlib
import hmac
import re
import secrets
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import Connection, text

from services.common.database import organization

from .auth import SESSION_COOKIE, SESSION_SECONDS, create_session
from .context import Context, OAuthClient, context_of
from .problems import Problem

AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
TOKEN_URL = "https://github.com/login/oauth/access_token"  # noqa: S105 - an endpoint, not a secret
API_URL = "https://api.github.com"
API_VERSION = "2026-03-10"
CALLBACK_PATH = "/v1/auth/github/callback"
STATE_COOKIE = "proofmerge-oauth"
_STATE_SECONDS = 600
_MAX_PAGES = 100
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
router = APIRouter(prefix="/v1/auth/github", tags=["session"])

_INSTALLATIONS = text("""
    SELECT github_installation_id FROM proofmerge.installations
    WHERE org_id = :org_id AND revoked_at IS NULL ORDER BY github_installation_id
""")
_REPOSITORIES = text("""
    SELECT repo.id, repo.github_repository_id, install.github_installation_id
    FROM proofmerge.repositories AS repo
    JOIN proofmerge.installations AS install
      ON (install.org_id, install.id) = (repo.org_id, repo.installation_id)
    WHERE repo.org_id = :org_id AND repo.revoked_at IS NULL AND install.revoked_at IS NULL
    ORDER BY repo.id
""")
_UPSERT_MEMBER = text("""
    INSERT INTO proofmerge.repository_members AS member (org_id, repo_id, github_user_id, role, verified_at)
    VALUES (:org_id, :repo_id, :user_id, :role, now())
    ON CONFLICT (org_id, repo_id, github_user_id) DO UPDATE
    SET role = CASE WHEN member.role = 'finance' AND member.revoked_at IS NULL
                    THEN member.role ELSE excluded.role END,
        verified_at = excluded.verified_at, revoked_at = NULL
""")
_REVOKE_OTHERS = text("""
    UPDATE proofmerge.repository_members SET revoked_at = now()
    WHERE org_id = :org_id AND github_user_id = :user_id AND revoked_at IS NULL
      AND NOT (repo_id = ANY(:kept))
""")


def _client(context: Context) -> OAuthClient:
    if context.oauth is None:
        raise Problem(503, "oauth_not_configured", "GitHub sign-in is not configured on this server.")
    return context.oauth


@router.get("/start", operation_id="startGitHubSignIn", status_code=303, response_class=RedirectResponse)
def start(request: Request) -> RedirectResponse:
    context = context_of(request)
    oauth = _client(context)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii")
    query = urlencode({
        "client_id": oauth.client_id,
        "redirect_uri": context.public.origin + CALLBACK_PATH,
        "state": state,
        "code_challenge": challenge.rstrip("="),
        "code_challenge_method": "S256",
    })
    response = RedirectResponse(f"{AUTHORIZE_URL}?{query}", status_code=303)
    response.set_cookie(
        context.public.cookie_name(STATE_COOKIE), f"{state}.{verifier}", max_age=_STATE_SECONDS,
        secure=context.public.secure, httponly=True, samesite="lax",
    )
    return response


@router.get("/callback", operation_id="finishGitHubSignIn", status_code=303, response_class=RedirectResponse)
def callback(request: Request, code: str | None = None, state: str | None = None) -> RedirectResponse:
    context = context_of(request)
    oauth = _client(context)
    cookie = request.cookies.get(context.public.cookie_name(STATE_COOKIE), "")
    expected, _, verifier = cookie.partition(".")
    if not expected or not verifier or not hmac.compare_digest((state or "").encode("utf-8"), expected.encode("utf-8")):
        raise Problem(400, "oauth_state_mismatch", "The sign-in attempt expired or did not start here. Try again.")
    if not code or len(code) > 512:
        raise Problem(400, "oauth_denied", "GitHub did not authorize the sign-in.")
    try:
        token = _exchange(context, oauth, code, verifier)
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
        }
        user_id, login = _user(oauth.http, headers)
        with organization(context.engine, context.org_id) as connection:
            installations = connection.execute(_INSTALLATIONS, {"org_id": context.org_id}).scalars().all()
        # GitHub is asked outside any transaction so a slow reply holds no locks.
        roles = {installation: _roles(oauth.http, headers, installation) for installation in installations}
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        raise Problem(502, "github_unavailable", "GitHub could not complete the sign-in. Try again.") from None

    with organization(context.engine, context.org_id) as connection:
        _sync_members(connection, context, user_id, roles)
        session = create_session(connection, {"org_id": context.org_id, "user_id": user_id, "login": login})
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        context.public.cookie_name(SESSION_COOKIE), session, max_age=SESSION_SECONDS,
        secure=context.public.secure, httponly=True, samesite="lax",
    )
    _forget_state(response, context)
    return response


def _forget_state(response: Response, context: Context) -> None:
    response.delete_cookie(
        context.public.cookie_name(STATE_COOKIE), secure=context.public.secure, httponly=True, samesite="lax"
    )


def _exchange(context: Context, oauth: OAuthClient, code: str, verifier: str) -> str:
    response = oauth.http.post(
        TOKEN_URL,
        data={
            "client_id": oauth.client_id,
            "client_secret": oauth.client_secret,
            "code": code,
            "redirect_uri": context.public.origin + CALLBACK_PATH,
            "code_verifier": verifier,
        },
        headers={"Accept": "application/json"},
    )
    if response.status_code >= 500:
        response.raise_for_status()
    body = response.json()
    token = body.get("access_token")
    if response.status_code != 200 or "error" in body or not isinstance(token, str) or not token:
        raise Problem(401, "oauth_rejected", "GitHub rejected the sign-in. Start again.")
    return token


def _user(http: httpx.Client, headers: dict[str, str]) -> tuple[int, str]:
    response = http.get(f"{API_URL}/user", headers=headers)
    response.raise_for_status()
    body = response.json()
    user_id, login = body["id"], body["login"]
    if type(user_id) is not int or user_id <= 0 or not _LOGIN.fullmatch(login):
        raise ValueError("Unexpected user")
    return user_id, login


def _roles(http: httpx.Client, headers: dict[str, str], installation: int) -> dict[int, str]:
    """Map repository IDs the user can reach through one installation to a ProofMerge role."""
    url = f"{API_URL}/user/installations/{installation}/repositories?per_page=100"
    roles: dict[int, str] = {}
    for _ in range(_MAX_PAGES):
        response = http.get(url, headers=headers)
        limited = "retry-after" in response.headers or response.headers.get("x-ratelimit-remaining") == "0"
        # A throttled 403 says nothing about access and must not revoke anyone.
        if response.status_code in (403, 404) and not limited:
            return {}
        response.raise_for_status()
        for repository in response.json()["repositories"]:
            role = _role(repository["permissions"])
            if role is not None:
                roles[repository["id"]] = role
        following = response.links.get("next")
        if following is None:
            return roles
        url = following["url"]
        if not url.startswith(f"{API_URL}/"):
            raise ValueError("Pagination left the GitHub API")
    raise ValueError("Too many repository pages")


def _role(permissions: dict) -> str | None:
    if permissions.get("admin"):
        return "owner"
    if permissions.get("maintain") or permissions.get("push"):
        return "maintainer"
    if permissions.get("pull") or permissions.get("triage"):
        return "reader"
    return None


def _sync_members(connection: Connection, context: Context, user_id: int, roles: dict[int, dict[int, str]]) -> None:
    kept = []
    for row in connection.execute(_REPOSITORIES, {"org_id": context.org_id}).mappings().all():
        role = roles.get(row["github_installation_id"], {}).get(row["github_repository_id"])
        if role is None:
            continue
        kept.append(row["id"])
        connection.execute(
            _UPSERT_MEMBER, {"org_id": context.org_id, "repo_id": row["id"], "user_id": user_id, "role": role}
        )
    connection.execute(_REVOKE_OTHERS, {"org_id": context.org_id, "user_id": user_id, "kept": kept})
