"""Periodic sweeps that end abandoned runs and apply retention.

Each sweep handles a bounded batch and is safe to repeat or to run beside another worker.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Connection, Engine, text

from services.common.database import organization
from services.common.evidence_store import EvidenceStore

from .completion import fail_run
from .leases import RUN_DEADLINE_SECONDS, Lease, lock_organization
from .retention import prune_runs

BATCH = 100
ORPHAN_AGE_SECONDS = 3600
SESSION_GRACE_DAYS = 7
AUDIT_DAYS = 180
RECEIPT_DAYS = 90
_LOG = logging.getLogger(__name__)

_EXPIRED = text("""
    SELECT org_id, repo_id, id AS run_id, comparison_id, lease_owner AS owner_id,
           lease_generation AS generation, lease_expires_at AS expires_at, state
    FROM proofmerge.runs
    WHERE org_id = :org_id AND lease_owner IS NOT NULL AND lease_expires_at <= clock_timestamp()
    ORDER BY lease_expires_at LIMIT :batch
""")
_OVERDUE = text("""
    SELECT repo_id, id AS run_id, comparison_id, cancel_requested_at IS NOT NULL AS cancelled
    FROM proofmerge.runs
    WHERE org_id = :org_id
      AND (state IN ('leased', 'running', 'analyzing') OR (state = 'queued' AND started_at IS NOT NULL))
      AND COALESCE(started_at, created_at) <= clock_timestamp() - make_interval(secs => :deadline)
    ORDER BY COALESCE(started_at, created_at) LIMIT :batch
    FOR UPDATE SKIP LOCKED
""")
_CANCELLABLE = text("""
    SELECT repo_id, id AS run_id, comparison_id FROM proofmerge.runs
    WHERE org_id = :org_id AND state = 'queued' AND cancel_requested_at IS NOT NULL
    ORDER BY cancel_requested_at LIMIT :batch
    FOR UPDATE SKIP LOCKED
""")
_END = text("""
    UPDATE proofmerge.runs
    SET state = :state, verdict = :verdict, reason_code = :reason, finished_at = clock_timestamp(),
        lease_owner = NULL, lease_expires_at = NULL, lease_capability_digest = NULL
    WHERE org_id = :org_id AND repo_id = :repo_id AND id = :run_id
""")
_PUBLISH = text("""
    INSERT INTO proofmerge.publication_outbox (org_id, repo_id, comparison_id, run_id, event_kind)
    SELECT org_id, repo_id, comparison_id, :run_id, 'check_finalized' FROM proofmerge.check_runs
    WHERE org_id = :org_id AND repo_id = :repo_id AND comparison_id = :comparison_id
    ON CONFLICT (org_id, repo_id, run_id, event_kind) DO NOTHING
""")
_DUE_ARTIFACTS = text("""
    SELECT object_key FROM proofmerge.artifacts
    WHERE org_id = :org_id AND deleted_at IS NULL AND expires_at <= clock_timestamp()
    ORDER BY expires_at LIMIT :batch
""")
_TOMBSTONE = text("""
    UPDATE proofmerge.artifacts SET deleted_at = clock_timestamp()
    WHERE org_id = :org_id AND object_key = :object_key AND deleted_at IS NULL
""")
_KEPT = text("""
    SELECT object_key FROM proofmerge.artifacts
    WHERE org_id = :org_id AND object_key = ANY(:keys) AND deleted_at IS NULL
""")
_SESSIONS = text("""
    DELETE FROM proofmerge.web_sessions WHERE org_id = :org_id AND id IN (
        SELECT id FROM proofmerge.web_sessions
        WHERE org_id = :org_id AND LEAST(expires_at, revoked_at) < now() - make_interval(days => :days)
        LIMIT :batch)
""")
_AUDIT_EVENTS = text("""
    DELETE FROM proofmerge.audit_events WHERE org_id = :org_id AND id IN (
        SELECT id FROM proofmerge.audit_events
        WHERE org_id = :org_id AND created_at < now() - make_interval(days => :days)
        LIMIT :batch)
""")
# Kept: the proof that an installation was deleted, and the receipts that a later
# unsuspend or re-add compares with a revocation that is still in force.
_RECEIPTS = text("""
    DELETE FROM proofmerge.webhook_receipts WHERE org_id = :org_id AND delivery_id IN (
        SELECT w.delivery_id FROM proofmerge.webhook_receipts AS w
        WHERE w.org_id = :org_id AND w.processed_at < now() - make_interval(days => :days)
          AND NOT (w.event_name = 'installation' AND COALESCE(w.action, '') = 'deleted')
          AND NOT EXISTS (SELECT 1 FROM proofmerge.installations AS i
                          WHERE i.org_id = w.org_id AND i.id = w.installation_id AND i.revoked_at = w.received_at)
          AND NOT EXISTS (SELECT 1 FROM proofmerge.repositories AS r
                          WHERE r.org_id = w.org_id AND r.installation_id = w.installation_id
                            AND r.revoked_at = w.received_at)
        LIMIT :batch)
""")


@dataclass(frozen=True, slots=True)
class Maintenance:
    engine: Engine
    org_id: UUID
    store: EvidenceStore
    clock: Callable[[], float] = time.time

    def sweeps(self) -> tuple[Callable[[], int], ...]:
        """Cancellation and deadlines come first, so lease reclaim never requeues those runs."""
        return (
            self.cancel_queued, self.enforce_deadline, self.reclaim_leases,
            self.expire_artifacts, self.collect_orphans, self.prune_runs, self.prune_records,
        )

    def cancel_queued(self) -> int:
        with organization(self.engine, self.org_id) as connection:
            lock_organization(connection, self.org_id)
            rows = self._select(connection, _CANCELLABLE)
            for row in rows:
                self._end(connection, row, "cancelled", None, "cancel_requested")
        return len(rows)

    def enforce_deadline(self) -> int:
        """End any overdue active or requeued run; claim and completion enforce the same budget."""
        with organization(self.engine, self.org_id) as connection:
            lock_organization(connection, self.org_id)
            rows = self._select(connection, _OVERDUE, deadline=RUN_DEADLINE_SECONDS)
            for row in rows:
                if row["cancelled"]:
                    self._end(connection, row, "cancelled", None, "cancel_requested")
                else:
                    self._end(connection, row, "failed", "inconclusive", "deadline_exceeded")
        return len(rows)

    def reclaim_leases(self) -> int:
        with organization(self.engine, self.org_id) as connection:
            leases = [Lease(**row) for row in self._select(connection, _EXPIRED)]
        for lease in leases:
            with organization(self.engine, self.org_id) as connection:
                fail_run(connection, lease, "lease_expired", expired=True)
        return len(leases)

    def expire_artifacts(self) -> int:
        """Delete the object first, so a tombstone never claims data that still exists."""
        with organization(self.engine, self.org_id) as connection:
            keys = [row["object_key"] for row in self._select(connection, _DUE_ARTIFACTS)]
        for object_key in keys:
            self.store.delete(object_key)
            with organization(self.engine, self.org_id) as connection:
                connection.execute(_TOMBSTONE, {"org_id": self.org_id, "object_key": object_key})
        return len(keys)

    def collect_orphans(self) -> int:
        """Remove old objects that no live row references, including deleted ones restored from backup."""
        cutoff = self.clock() - ORPHAN_AGE_SECONDS
        prefix = f"{self.org_id}/"
        old = [key for key, modified in self.store.list_objects() if key.startswith(prefix) and modified < cutoff]
        removed = 0
        for start in range(0, len(old), BATCH):
            keys = old[start : start + BATCH]
            with organization(self.engine, self.org_id) as connection:
                kept = set(connection.execute(_KEPT, {"org_id": self.org_id, "keys": keys}).scalars())
            for object_key in set(keys) - kept:
                self.store.delete(object_key)
                removed += 1
        return removed

    def prune_runs(self) -> int:
        return prune_runs(self.engine, self.org_id, BATCH)

    def prune_records(self) -> int:
        removed = 0
        for statement, days in ((_SESSIONS, SESSION_GRACE_DAYS), (_AUDIT_EVENTS, AUDIT_DAYS),
                                (_RECEIPTS, RECEIPT_DAYS)):
            with organization(self.engine, self.org_id) as connection:
                removed += connection.execute(statement, {"org_id": self.org_id, "days": days, "batch": BATCH}).rowcount
        return removed

    def _select(self, connection: Connection, statement, **values) -> list[dict]:
        rows = connection.execute(statement, {"org_id": self.org_id, "batch": BATCH, **values})
        return [dict(row) for row in rows.mappings()]

    def _end(self, connection: Connection, row: dict, state: str, verdict: str | None, reason: str) -> None:
        values = {"org_id": self.org_id, **row}
        connection.execute(_END, {**values, "state": state, "verdict": verdict, "reason": reason})
        connection.execute(_PUBLISH, values)
        _LOG.info("run ended by maintenance", extra={"reason": reason})
