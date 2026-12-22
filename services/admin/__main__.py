"""Provision organisations, repositories, runners and sessions with the owner role.

Usage: python -m services.admin <command>. Secrets are printed once and only their
digests are stored.
"""

import argparse
import json
import os
import re
import secrets
import sys
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError

from evals.lab.workloads import LAB_KEY, lab_descriptor
from packages.core.canonical import MAX_JSON_BYTES, SCHEMA, canonical_json, digest, is_digest, parse_json_object
from packages.core.policy import DEFAULT_POLICY, policy_digest
from packages.core.workload import parse_descriptor
from services.admin.deletion import delete_repository, read_receipts, replay_deletions
from services.admin.errors import AdminError
from services.api.audit import record_event
from services.api.auth import create_session, token_digest
from services.common.database import connect, organization
from services.common.evidence_store import FilesystemStore
from services.worker.leases import lock_organization

_REASON = "provisioning"
_INSTALLATION = text("""
    SELECT id FROM proofmerge.installations
    WHERE org_id = :org_id AND github_installation_id = :github_installation_id AND revoked_at IS NULL
    FOR UPDATE
""")
_REPOSITORY = text("""
    SELECT id FROM proofmerge.repositories
    WHERE org_id = :org_id AND id = :repo_id AND revoked_at IS NULL FOR UPDATE
""")
_WORKLOAD = text("""
    INSERT INTO proofmerge.workload_versions
        (org_id, repo_id, id, workload_key, version, bundle_digest, descriptor, created_by)
    VALUES (:org_id, :repo_id, :id, :key,
            (SELECT COALESCE(max(version), 0) + 1 FROM proofmerge.workload_versions
             WHERE org_id = :org_id AND repo_id = :repo_id AND workload_key = :key),
            :digest, CAST(:descriptor AS jsonb), :user_id)
    RETURNING version
""")
_DEFAULT_WORKLOAD = text("""
    UPDATE proofmerge.repositories SET default_workload_version_id = :id WHERE org_id = :org_id AND id = :repo_id
""")


def create_org(connection: Connection, org_id: UUID, args: argparse.Namespace) -> dict:
    connection.execute(
        text("INSERT INTO proofmerge.organizations (id, slug) VALUES (:org_id, :slug)"),
        {"org_id": org_id, "slug": args.slug},
    )
    record_event(connection, org_id, None, None, "organization.created", org_id, _REASON)
    return {"org_id": str(org_id)}


def register_installation(connection: Connection, org_id: UUID, args: argparse.Namespace) -> dict:
    values = {"org_id": org_id, "id": uuid4(), "github_installation_id": args.github_installation_id}
    connection.execute(text(
        "INSERT INTO proofmerge.installations (org_id, id, github_installation_id) "
        "VALUES (:org_id, :id, :github_installation_id)"), values)
    connection.execute(text(
        "INSERT INTO proofmerge_ingress.installation_routes (github_installation_id, org_id, installation_id) "
        "VALUES (:github_installation_id, :org_id, :id)"), values)
    record_event(connection, org_id, None, None, "installation.registered", values["id"], _REASON)
    return {"installation_id": str(values["id"])}


def _active_installation(connection: Connection, org_id: UUID, github_installation_id: int) -> UUID:
    found = connection.execute(
        _INSTALLATION, {"org_id": org_id, "github_installation_id": github_installation_id}
    ).scalar_one_or_none()
    if found is None:
        raise AdminError("No active installation with that GitHub ID in this organisation")
    return found


def _add_workload(
    connection: Connection, org_id: UUID, repo_id: UUID, key: str, descriptor: dict, bundle_digest: str, user_id: int
) -> tuple[UUID, int]:
    workload_id = uuid4()
    version = connection.execute(_WORKLOAD, {
        "org_id": org_id, "repo_id": repo_id, "id": workload_id, "key": key, "digest": bundle_digest,
        "descriptor": canonical_json(descriptor).decode("ascii"), "user_id": user_id,
    }).scalar_one()
    record_event(connection, org_id, repo_id, user_id, "workload.registered", workload_id, _REASON)
    return workload_id, version


def register_repository(connection: Connection, org_id: UUID, args: argparse.Namespace) -> dict:
    """Register a repository ready to run: the default policy and the bundled lab workload."""
    installation_id = _active_installation(connection, org_id, args.github_installation_id)
    repo_id, policy_id = uuid4(), uuid4()
    scope = {"org_id": org_id, "repo_id": repo_id}
    connection.execute(text(
        "INSERT INTO proofmerge.repositories (org_id, id, installation_id, github_repository_id, full_name) "
        "VALUES (:org_id, :repo_id, :installation_id, :github_repository_id, :full_name)"),
        {**scope, "installation_id": installation_id, "github_repository_id": args.github_repository_id,
         "full_name": args.full_name})
    connection.execute(text(
        "INSERT INTO proofmerge.policy_versions "
        "(org_id, repo_id, id, version, schema_version, digest, document, created_by) "
        "VALUES (:org_id, :repo_id, :id, 1, :schema, :digest, CAST(:document AS jsonb), :user_id)"),
        {**scope, "id": policy_id, "schema": SCHEMA, "digest": policy_digest(DEFAULT_POLICY),
         "document": canonical_json(DEFAULT_POLICY).decode("ascii"), "user_id": args.approved_by})
    connection.execute(text(
        "UPDATE proofmerge.repositories SET approved_policy_version_id = :id "
        "WHERE org_id = :org_id AND id = :repo_id"), {**scope, "id": policy_id})
    record_event(connection, org_id, repo_id, args.approved_by, "repository.registered", repo_id, _REASON)
    record_event(connection, org_id, repo_id, args.approved_by, "policy.approved", policy_id, _REASON)
    descriptor = lab_descriptor()
    workload_id, _ = _add_workload(
        connection, org_id, repo_id, LAB_KEY, descriptor, digest(descriptor), args.approved_by
    )
    connection.execute(_DEFAULT_WORKLOAD, {**scope, "id": workload_id})
    return {"repo_id": str(repo_id)}


def _require_repository(connection: Connection, org_id: UUID, repo_id: UUID) -> None:
    if connection.execute(_REPOSITORY, {"org_id": org_id, "repo_id": repo_id}).scalar_one_or_none() is None:
        raise AdminError("No active repository with that ID in this organisation")


def register_workload(connection: Connection, org_id: UUID, args: argparse.Namespace) -> dict:
    descriptor = parse_json_object(_read(args.descriptor, MAX_JSON_BYTES + 1))
    parse_descriptor(descriptor)
    bundle_digest = args.bundle_digest or digest(descriptor)
    if not is_digest(bundle_digest):
        raise AdminError("The bundle digest must be a SHA-256 digest")
    _require_repository(connection, org_id, args.repo)
    workload_id, version = _add_workload(
        connection, org_id, args.repo, args.key, descriptor, bundle_digest, args.approved_by
    )
    if args.default:
        connection.execute(_DEFAULT_WORKLOAD, {"org_id": org_id, "repo_id": args.repo, "id": workload_id})
    return {"workload_id": str(workload_id), "version": version}


def grant_role(connection: Connection, org_id: UUID, args: argparse.Namespace) -> dict:
    """Grant a role. A later GitHub sign-in replaces it with the GitHub permission, except for finance."""
    _require_repository(connection, org_id, args.repo)
    connection.execute(text(
        "INSERT INTO proofmerge.repository_members (org_id, repo_id, github_user_id, role, verified_at) "
        "VALUES (:org_id, :repo_id, :user_id, :role, now()) "
        "ON CONFLICT (org_id, repo_id, github_user_id) DO UPDATE "
        "SET role = excluded.role, verified_at = excluded.verified_at, revoked_at = NULL"),
        {"org_id": org_id, "repo_id": args.repo, "user_id": args.github_user_id, "role": args.role})
    record_event(connection, org_id, args.repo, None, f"member.granted_{args.role}", args.repo, _REASON)
    return {"repo_id": str(args.repo), "role": args.role}


def revoke_installation(connection: Connection, org_id: UUID, args: argparse.Namespace) -> dict:
    """Revoke and stop routing deliveries in one step, serialized against lease changes."""
    lock_organization(connection, org_id)
    installation_id = _active_installation(connection, org_id, args.github_installation_id)
    values = {"org_id": org_id, "id": installation_id}
    connection.execute(text(
        "DELETE FROM proofmerge_ingress.installation_routes WHERE org_id = :org_id AND installation_id = :id"), values)
    connection.execute(text(
        "UPDATE proofmerge.installations SET revoked_at = now() WHERE org_id = :org_id AND id = :id"), values)
    record_event(connection, org_id, None, None, "installation.revoked", installation_id, _REASON)
    return {"installation_id": str(installation_id)}


def create_runner(connection: Connection, org_id: UUID, args: argparse.Namespace) -> dict:
    runner_id, token = uuid4(), secrets.token_urlsafe(32)
    connection.execute(text(
        "INSERT INTO proofmerge.runners (org_id, id, name, token_digest) VALUES (:org_id, :id, :name, :digest)"),
        {"org_id": org_id, "id": runner_id, "name": args.name, "digest": token_digest(token)})
    record_event(connection, org_id, None, None, "runner.created", runner_id, _REASON)
    return {"runner_id": str(runner_id), "token": token}


def revoke_runner(connection: Connection, org_id: UUID, args: argparse.Namespace) -> dict:
    lock_organization(connection, org_id)
    runner_id = connection.execute(text(
        "UPDATE proofmerge.runners SET revoked_at = now() "
        "WHERE org_id = :org_id AND name = :name AND revoked_at IS NULL RETURNING id"),
        {"org_id": org_id, "name": args.name}).scalar_one_or_none()
    if runner_id is None:
        raise AdminError("No active runner with that name")
    record_event(connection, org_id, None, None, "runner.revoked", runner_id, _REASON)
    return {"runner_id": str(runner_id)}


def create_local_session(connection: Connection, org_id: UUID, args: argparse.Namespace) -> dict:
    token = create_session(connection, {"org_id": org_id, "user_id": args.github_user_id, "login": args.login})
    record_event(connection, org_id, None, args.github_user_id, "session.provisioned", org_id, _REASON)
    return {"session_token": token}


def _read(path: Path, limit: int = -1) -> bytes:
    """Read a file, or standard input for `-`, which reaches a command inside a container."""
    if str(path) == "-":
        return sys.stdin.buffer.read(limit)
    with path.open("rb") as stream:
        return stream.read(limit)


def _evidence_store(directory: Path | None) -> FilesystemStore:
    # A mistyped path would otherwise be created empty and leave the real objects behind.
    if directory is None or not directory.is_dir():
        raise AdminError("Pass --evidence-dir or set PROOFMERGE_EVIDENCE_DIR to the existing evidence directory")
    return FilesystemStore(directory)


def remove_repository(engine: Engine, args: argparse.Namespace) -> dict:
    if args.org is None:
        raise AdminError("Pass --org or set PROOFMERGE_ORG_ID")
    return delete_repository(engine, args.org, args.repo, args.reason, _evidence_store(args.evidence_dir))


def reapply_deletions(engine: Engine, args: argparse.Namespace) -> dict:
    receipts = read_receipts(_read(args.receipts).decode("utf-8-sig"))
    return replay_deletions(engine, receipts, _evidence_store(args.evidence_dir))


def _reason(value: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", value):
        raise argparse.ArgumentTypeError("expected a reason code such as customer_request")
    return value


def _positive(value: str) -> int:
    number = int(value)
    if not 0 < number < 1 << 63:
        raise argparse.ArgumentTypeError("expected a positive GitHub ID")
    return number


def _parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(prog="python -m services.admin")
    commands = cli.add_subparsers(dest="command", required=True)

    def command(name: str, handler, *, needs_org: bool = True) -> argparse.ArgumentParser:
        sub = commands.add_parser(name)
        sub.set_defaults(handler=handler)
        if needs_org:
            sub.add_argument("--org", type=UUID, default=os.environ.get("PROOFMERGE_ORG_ID"), help="organisation ID")
        return sub

    command("create-org", create_org, needs_org=False).add_argument("--slug", required=True)
    command("register-installation", register_installation).add_argument(
        "--github-installation-id", type=_positive, required=True)
    repository = command("register-repository", register_repository)
    repository.add_argument("--github-installation-id", type=_positive, required=True)
    repository.add_argument("--github-repository-id", type=_positive, required=True)
    repository.add_argument("--full-name", required=True)
    repository.add_argument("--approved-by", type=_positive, required=True, help="GitHub user ID of the approver")
    workload = command("register-workload", register_workload)
    workload.add_argument("--repo", type=UUID, required=True)
    workload.add_argument("--key", required=True)
    workload.add_argument("--descriptor", type=Path, required=True, help="JSON file, or - for standard input")
    workload.add_argument("--bundle-digest", help="defaults to the descriptor digest")
    workload.add_argument("--approved-by", type=_positive, required=True)
    workload.add_argument("--default", action="store_true")
    grant = command("grant-role", grant_role)
    grant.add_argument("--repo", type=UUID, required=True)
    grant.add_argument("--github-user-id", type=_positive, required=True)
    grant.add_argument("--role", choices=("reader", "maintainer", "owner", "finance"), required=True)
    command("revoke-installation", revoke_installation).add_argument(
        "--github-installation-id", type=_positive, required=True)
    command("create-runner", create_runner).add_argument("--name", required=True)
    command("revoke-runner", revoke_runner).add_argument("--name", required=True)
    session = command("create-session", create_local_session)
    session.add_argument("--github-user-id", type=_positive, required=True)
    session.add_argument("--login", required=True)
    # These commit in several steps, so they manage their own transactions.
    deletion = command("delete-repository", remove_repository)
    deletion.add_argument("--repo", type=UUID, required=True)
    deletion.add_argument("--reason", type=_reason, required=True)
    replay = command("replay-deletions", reapply_deletions, needs_org=False)
    replay.add_argument(
        "--receipts", type=Path, required=True, help="one JSON receipt per line, or - for standard input"
    )
    for sub in (deletion, replay):
        sub.set_defaults(manages_transactions=True)
        sub.add_argument("--evidence-dir", type=Path, default=os.environ.get("PROOFMERGE_EVIDENCE_DIR"))
    return cli


def run(engine: Engine, argv: list[str]) -> dict:
    """Carry out one command, normally in its own tenant-scoped transaction."""
    args = _parser().parse_args(argv)
    if getattr(args, "manages_transactions", False):
        return args.handler(engine, args)
    org_id = uuid4() if args.command == "create-org" else args.org
    if org_id is None:
        raise AdminError("Pass --org or set PROOFMERGE_ORG_ID")
    try:
        with organization(engine, org_id) as connection:
            return args.handler(connection, org_id, args)
    except IntegrityError as error:
        constraint = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
        raise AdminError(f"Rejected by database constraint {constraint or 'unknown'}") from None


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    _parser().parse_args(argv)  # Show help and usage errors before asking for a database.
    url = os.environ.get("PROOFMERGE_ADMIN_DATABASE_URL")
    if not url:
        print("Set PROOFMERGE_ADMIN_DATABASE_URL", file=sys.stderr)
        return 1
    engine = connect(url, pool_size=1)
    try:
        result = run(engine, argv)
    except (AdminError, OSError, ValueError) as error:
        print(f"proofmerge admin: {error}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
