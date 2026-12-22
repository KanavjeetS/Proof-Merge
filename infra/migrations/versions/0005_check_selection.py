"""Record which comparison the worker last selected for a pull request."""

from alembic import op

revision = "0005_check_selection"
down_revision = "0004_data_lifecycle"
branch_labels = None
depends_on = None


def upgrade() -> None:
    _require_owner()
    # A pull request can return to an earlier comparison, so creation order does not identify the current one.
    op.execute("ALTER TABLE proofmerge.check_runs "
               "ADD COLUMN selected_at timestamptz NOT NULL DEFAULT clock_timestamp()")
    op.execute("GRANT UPDATE (selected_at) ON proofmerge.check_runs TO proofmerge_worker")


def downgrade() -> None:
    _require_owner()
    op.execute("ALTER TABLE proofmerge.check_runs DROP COLUMN selected_at")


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
