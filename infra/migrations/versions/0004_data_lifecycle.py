"""Retention of run summaries and webhook receipts, and repository deletion receipts."""

from alembic import op

revision = "0004_data_lifecycle"
down_revision = "0003_installation_revocation"
branch_labels = None
depends_on = None

PRUNED_TABLES = ("runs", "findings", "artifacts", "idempotency_keys", "publication_outbox", "check_runs",
                 "comparisons", "webhook_receipts")
# Restrictive policies narrow the worker's DELETE to rows that are already past retention.
DELETE_LIMITS = {
    "runs": "finished_at < now() - interval '90 days'",
    "artifacts": "deleted_at IS NOT NULL",
    "webhook_receipts": "processed_at < now() - interval '90 days' "
                        "AND NOT (event_name = 'installation' AND COALESCE(action, '') = 'deleted')",
}
# Retention sweeps, and the referential checks each deleted row triggers.
INDEXES = {
    "runs_finished": "runs (org_id, finished_at) WHERE finished_at IS NOT NULL",
    "runs_parent": "runs (org_id, repo_id, parent_run_id) WHERE parent_run_id IS NOT NULL",
    "runs_superseded_by": "runs (org_id, repo_id, superseded_by_run_id) WHERE superseded_by_run_id IS NOT NULL",
    "idempotency_keys_run": "idempotency_keys (org_id, repo_id, run_id)",
    "publication_outbox_comparison": "publication_outbox (org_id, repo_id, comparison_id, run_id)",
    "webhook_receipts_processed": "webhook_receipts (org_id, processed_at) WHERE processed_at IS NOT NULL",
}


def upgrade() -> None:
    _require_owner()
    # No foreign key to the repository: the receipt outlives it. No runtime role can read it.
    op.execute("""
        CREATE TABLE proofmerge.deletion_receipts (
            org_id uuid NOT NULL REFERENCES proofmerge.organizations (id),
            repo_id uuid NOT NULL,
            github_repository_id bigint NOT NULL CHECK (github_repository_id > 0),
            reason_code text NOT NULL CHECK (reason_code ~ '^[a-z][a-z0-9_]{0,63}$'),
            counts jsonb NOT NULL CHECK (jsonb_typeof(counts) = 'object'),
            deleted_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (org_id, repo_id)
        )
    """)
    predicate = "org_id = NULLIF(current_setting('proofmerge.org_id', true), '')::uuid"
    op.execute("ALTER TABLE proofmerge.deletion_receipts ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE proofmerge.deletion_receipts FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY org_scope ON proofmerge.deletion_receipts USING ({predicate}) WITH CHECK ({predicate})")

    for name, definition in INDEXES.items():
        op.execute(f"CREATE INDEX {name} ON proofmerge.{definition}")
    for table in PRUNED_TABLES:
        op.execute(f"GRANT DELETE ON proofmerge.{table} TO proofmerge_worker")
    op.execute("GRANT SELECT (org_id, repo_id, run_id) ON proofmerge.idempotency_keys TO proofmerge_worker")
    for table, limit in DELETE_LIMITS.items():
        op.execute(f"CREATE POLICY retention_delete ON proofmerge.{table} AS RESTRICTIVE FOR DELETE "
                   f"TO proofmerge_worker USING ({limit})")


def downgrade() -> None:
    _require_owner()
    for table in DELETE_LIMITS:
        op.execute(f"DROP POLICY retention_delete ON proofmerge.{table}")
    op.execute("REVOKE SELECT (org_id, repo_id, run_id) ON proofmerge.idempotency_keys FROM proofmerge_worker")
    for table in PRUNED_TABLES:
        op.execute(f"REVOKE DELETE ON proofmerge.{table} FROM proofmerge_worker")
    for name in INDEXES:
        op.execute(f"DROP INDEX proofmerge.{name}")
    op.execute("DROP TABLE proofmerge.deletion_receipts")


def _require_owner() -> None:
    op.execute("""
        DO $migration$
        BEGIN
            IF current_user <> 'proofmerge_owner' THEN
                RAISE EXCEPTION 'Set the active database role to proofmerge_owner before migrating';
            END IF;
        END
        $migration$
    """)
