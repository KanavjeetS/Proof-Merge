"""Repository authorization, applied inside the same transaction as the data it protects."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Connection, text

from .problems import Problem

ANY_MEMBER = frozenset({"reader", "maintainer", "owner", "finance"})
READERS = frozenset({"reader", "maintainer", "owner"})
MAINTAINERS = frozenset({"maintainer", "owner"})
OWNERS = frozenset({"owner"})

MEMBERSHIPS = """
    SELECT repo.id, repo.full_name, repo.github_repository_id, member.role
    FROM proofmerge.repository_members AS member
    JOIN proofmerge.repositories AS repo ON (repo.org_id, repo.id) = (member.org_id, member.repo_id)
    JOIN proofmerge.installations AS install
      ON (install.org_id, install.id) = (repo.org_id, repo.installation_id)
    WHERE member.org_id = :org_id AND member.github_user_id = :user_id AND member.revoked_at IS NULL
      AND repo.revoked_at IS NULL AND install.revoked_at IS NULL
"""


@dataclass(frozen=True)
class Access:
    repo_id: UUID
    full_name: str
    github_repository_id: int
    role: str


def _membership(connection: Connection, org_id: UUID, user_id: int, repo_id: UUID) -> Access | None:
    row = connection.execute(
        text(MEMBERSHIPS + " AND repo.id = :repo_id"), {"org_id": org_id, "user_id": user_id, "repo_id": repo_id}
    ).mappings().one_or_none()
    if row is None:
        return None
    return Access(row["id"], row["full_name"], row["github_repository_id"], row["role"])


def _require_role(access: Access, allowed: frozenset[str]) -> Access:
    if access.role not in allowed:
        raise Problem(403, "insufficient_role", "Your role in this repository does not allow this.")
    return access


def require_repository(
    connection: Connection, org_id: UUID, user_id: int, repo_id: UUID, allowed: frozenset[str]
) -> Access:
    access = _membership(connection, org_id, user_id, repo_id)
    if access is None:
        raise Problem(404, "repository_not_found", "The repository was not found.")
    return _require_role(access, allowed)


def require_run(connection: Connection, org_id: UUID, user_id: int, run_id: UUID, allowed: frozenset[str]) -> Access:
    """Runs do not exist for people who may not read them, which includes the finance role."""
    repo_id = connection.execute(
        text("SELECT repo_id FROM proofmerge.runs WHERE org_id = :org_id AND id = :run_id"),
        {"org_id": org_id, "run_id": run_id},
    ).scalar_one_or_none()
    access = None if repo_id is None else _membership(connection, org_id, user_id, repo_id)
    if access is None or access.role not in READERS:
        raise Problem(404, "run_not_found", "The run was not found.")
    return _require_role(access, allowed)
