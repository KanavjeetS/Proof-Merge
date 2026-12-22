"""Delete one repository and everything recorded for it, in restartable steps.

1. Revoke access and end live runs, committed on its own, so every process refuses at once.
2. Delete the evidence objects.
3. Delete the rows, detach the audit trail and store the receipt in one transaction.

A crash at any point leaves a state from which the same command finishes. A
database restored from a backup gets the deletions back with `replay_deletions`,
so keep the printed receipts outside the database and its backups.
"""

import json
from pathlib import Path
from uuid import UUID

from sqlalchemy import Connection, Engine, text

from services.api.audit import record_event
from services.common.database import organization
from services.common.evidence_store import FilesystemStore
from services.worker.leases import lock_organization

from .errors import AdminError

_REPOSITORY_LOCK = text("SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(:scope, 0))")
_REPOSITORY = text("""
    SELECT installation_id, github_repository_id FROM proofmerge.repositories
    WHERE org_id = :org_id AND id = :repo_id FOR UPDATE
""")
_RECEIPT = text("""
    SELECT org_id, repo_id, github_repository_id, counts, deleted_at FROM proofmerge.deletion_receipts
    WHERE org_id = :org_id AND repo_id = :repo_id
""")
_SAVE_RECEIPT = text("""
    INSERT INTO proofmerge.deletion_receipts
        (org_id, repo_id, github_repository_id, reason_code, counts, deleted_at)
    VALUES (:org_id, :repo_id, :github_repository_id, :reason, CAST(:counts AS jsonb),
            COALESCE(CAST(:deleted_at AS timestamptz), clock_timestamp()))
    ON CONFLICT (org_id, repo_id) DO NOTHING
""")
_REVOKE = tuple(text(statement) for statement in (
    # Overwrites an earlier revocation time, so no GitHub event can lift this one.
    "UPDATE proofmerge.repositories SET revoked_at = clock_timestamp() WHERE org_id = :org_id AND id = :repo_id",
    "UPDATE proofmerge.repository_members SET revoked_at = clock_timestamp() "
    "WHERE org_id = :org_id AND repo_id = :repo_id AND revoked_at IS NULL",
))
_CANCEL = text("""
    UPDATE proofmerge.runs
    SET state = 'cancelled', reason_code = 'access_revoked', finished_at = clock_timestamp(),
        lease_owner = NULL, lease_expires_at = NULL, lease_capability_digest = NULL
    WHERE org_id = :org_id AND repo_id = :repo_id AND state IN ('queued', 'leased', 'running', 'analyzing')
    RETURNING id
""")
_OWNED = "org_id = :org_id AND repo_id = :repo_id"
# Children before parents. The count of each step goes into the receipt.
_DELETIONS = tuple((name, text(f"DELETE FROM proofmerge.{name} WHERE {_OWNED}")) for name in (
    "idempotency_keys", "publication_outbox", "findings", "artifacts", "runs", "check_runs", "comparisons",
))
_UNLINK = text("""
    UPDATE proofmerge.repositories SET approved_policy_version_id = NULL, default_workload_version_id = NULL
    WHERE org_id = :org_id AND id = :repo_id
""")
_CONFIGURATION = tuple((name, text(f"DELETE FROM proofmerge.{name} WHERE {_OWNED}")) for name in (
    "policy_versions", "workload_versions", "repository_members",
))
_WEBHOOKS = text("""
    DELETE FROM proofmerge.webhook_receipts
    WHERE org_id = :org_id AND installation_id = :installation_id
      AND github_repository_id = :github_repository_id
""")
# Audit events keep who did what and when, but no longer point at the deleted row.
_DETACH_AUDIT = text(f"UPDATE proofmerge.audit_events SET repo_id = NULL WHERE {_OWNED}")
_DELETE_REPOSITORY = text("DELETE FROM proofmerge.repositories WHERE org_id = :org_id AND id = :repo_id")
_RECEIPT_FIELDS = ("org_id", "repo_id", "github_repository_id", "counts", "deleted_at")


def _lock(connection: Connection, scope: dict) -> dict | None:
    """Take the locks lease changes and run mutations use, then the repository row."""
    # A large repository takes longer than the pool's interactive statement limit.
    connection.execute(text("SET LOCAL statement_timeout = '10min'"))
    lock_organization(connection, scope["org_id"])
    connection.execute(_REPOSITORY_LOCK, {"scope": f"runs:{scope['repo_id']}"})
    row = connection.execute(_REPOSITORY, scope).mappings().one_or_none()
    return None if row is None else dict(row)


def _stored_receipt(connection: Connection, scope: dict) -> dict | None:
    row = connection.execute(_RECEIPT, scope).mappings().one_or_none()
    if row is None:
        return None
    return {
        "org_id": str(row["org_id"]), "repo_id": str(row["repo_id"]),
        "github_repository_id": row["github_repository_id"], "counts": row["counts"],
        "deleted_at": row["deleted_at"].isoformat(),
    }


def _cancel_runs(connection: Connection, scope: dict) -> None:
    for run_id in connection.execute(_CANCEL, scope).scalars().all():
        record_event(
            connection, scope["org_id"], scope["repo_id"], None, "run.cancelled", run_id, "access_revoked"
        )


def revoke_repository(engine: Engine, org_id: UUID, repo_id: UUID, reason: str) -> dict | None:
    """Step 1. Return the repository, or None when its rows are already gone."""
    scope = {"org_id": org_id, "repo_id": repo_id}
    with organization(engine, org_id) as connection:
        repository = _lock(connection, scope)
        if repository is None:
            return None
        for statement in _REVOKE:
            connection.execute(statement, scope)
        _cancel_runs(connection, scope)
        record_event(connection, org_id, None, None, "repository.deletion_started", repo_id, reason)
    return repository


def delete_rows(engine: Engine, org_id: UUID, repo_id: UUID, reason: str, recorded: dict | None = None) -> dict:
    """Step 3. `recorded` keeps the original counts and time when a receipt is replayed."""
    scope = {"org_id": org_id, "repo_id": repo_id}
    with organization(engine, org_id) as connection:
        repository = _lock(connection, scope)
        if repository is None:
            stored = _stored_receipt(connection, scope)
            if stored is None:
                raise AdminError("No repository with that ID in this organisation")
            return stored
        _cancel_runs(connection, scope)
        counts = {name: connection.execute(statement, scope).rowcount for name, statement in _DELETIONS}
        connection.execute(_UNLINK, scope)
        counts |= {name: connection.execute(statement, scope).rowcount for name, statement in _CONFIGURATION}
        counts["webhook_receipts"] = connection.execute(_WEBHOOKS, {"org_id": org_id, **repository}).rowcount
        connection.execute(_DETACH_AUDIT, scope)
        counts["repositories"] = connection.execute(_DELETE_REPOSITORY, scope).rowcount
        connection.execute(_SAVE_RECEIPT, {
            **scope, "github_repository_id": repository["github_repository_id"], "reason": reason,
            "counts": json.dumps(recorded["counts"] if recorded else counts),
            "deleted_at": recorded["deleted_at"] if recorded else None,
        })
        record_event(connection, org_id, None, None, "repository.deleted", repo_id, reason)
        stored = _stored_receipt(connection, scope)
    assert stored is not None
    return stored


def delete_repository(engine: Engine, org_id: UUID, repo_id: UUID, reason: str, store: FilesystemStore) -> dict:
    """Run every step and return the receipt. Repeating it returns the same receipt."""
    if revoke_repository(engine, org_id, repo_id, reason) is None:
        with organization(engine, org_id) as connection:
            if _stored_receipt(connection, {"org_id": org_id, "repo_id": repo_id}) is None:
                raise AdminError("No repository with that ID in this organisation")
    store.delete_repository(org_id, repo_id)
    receipt = delete_rows(engine, org_id, repo_id, reason)
    # A runner upload that was already in flight may have written after the first removal.
    store.delete_repository(org_id, repo_id)
    return receipt


def read_receipts(path: Path) -> list[dict]:
    """Parse every line before anything is deleted."""
    receipts = []
    for number, line in enumerate(path.read_text("utf-8-sig").splitlines(), 1):
        if not line.strip():
            continue
        try:
            document = json.loads(line)
            receipt = {name: document[name] for name in _RECEIPT_FIELDS}
            receipt["org_id"], receipt["repo_id"] = UUID(receipt["org_id"]), UUID(receipt["repo_id"])
            if not (isinstance(receipt["counts"], dict) and isinstance(receipt["deleted_at"], str)
                    and isinstance(receipt["github_repository_id"], int)):
                raise TypeError
        except (ValueError, TypeError, KeyError, AttributeError):
            raise AdminError(f"Line {number} is not a deletion receipt") from None
        receipts.append(receipt)
    return receipts


def replay_deletions(engine: Engine, receipts: list[dict], store: FilesystemStore) -> dict:
    """Delete again what a restored backup brought back. Safe to repeat."""
    result = {"deleted": 0, "already_absent": 0, "unknown_organization": 0}
    for receipt in receipts:
        org_id, repo_id = receipt["org_id"], receipt["repo_id"]
        scope = {"org_id": org_id, "repo_id": repo_id}
        with organization(engine, org_id) as connection:
            if not connection.execute(
                text("SELECT 1 FROM proofmerge.organizations WHERE id = :org_id"), scope
            ).first():
                result["unknown_organization"] += 1
                store.delete_repository(org_id, repo_id)
                continue
            found = connection.execute(_REPOSITORY, scope).mappings().one_or_none()
            if found is not None and found["github_repository_id"] != receipt["github_repository_id"]:
                raise AdminError(f"Receipt for repository {repo_id} does not match its GitHub ID")
        present = revoke_repository(engine, org_id, repo_id, "restore_replay") is not None
        store.delete_repository(org_id, repo_id)
        if present:
            delete_rows(engine, org_id, repo_id, "restore_replay", receipt)
        else:
            # The backup predates the repository or already lacks it. Keep the tombstone.
            with organization(engine, org_id) as connection:
                connection.execute(_SAVE_RECEIPT, {
                    **scope, "github_repository_id": receipt["github_repository_id"], "reason": "restore_replay",
                    "counts": json.dumps(receipt["counts"]), "deleted_at": receipt["deleted_at"],
                })
        result["deleted" if present else "already_absent"] += 1
    return result
