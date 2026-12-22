"""Let the worker apply verified GitHub uninstall and repository removal events."""

from alembic import op

revision = "0003_installation_revocation"
down_revision = "0002_run_lifecycle"
branch_labels = None
depends_on = None


def upgrade() -> None:
    _require_owner()
    op.execute("ALTER TABLE proofmerge.webhook_receipts "
               "ADD COLUMN repository_ids bigint[] CHECK (cardinality(repository_ids) <= 1000)")
    op.execute("GRANT INSERT (repository_ids) ON proofmerge.webhook_receipts TO proofmerge_webhook")
    op.execute("GRANT UPDATE (revoked_at) ON proofmerge.installations, proofmerge.repositories TO proofmerge_worker")


def downgrade() -> None:
    _require_owner()
    op.execute("REVOKE UPDATE (revoked_at) ON proofmerge.installations, proofmerge.repositories "
               "FROM proofmerge_worker")
    op.execute("ALTER TABLE proofmerge.webhook_receipts DROP COLUMN repository_ids")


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
