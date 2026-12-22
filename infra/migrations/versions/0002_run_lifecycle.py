"""Sessions, runners, run completion, usage summaries and the runner gateway role."""

from alembic import op

revision = "0002_run_lifecycle"
down_revision = "0001_control_plane"
branch_labels = None
depends_on = None

NEW_TABLES = ("web_sessions", "runners")


def upgrade() -> None:
    _require_owner()
    op.execute("""
        CREATE TABLE proofmerge.web_sessions (
            org_id uuid NOT NULL REFERENCES proofmerge.organizations (id),
            id uuid NOT NULL DEFAULT gen_random_uuid(),
            token_digest text NOT NULL UNIQUE CHECK (token_digest ~ '^[0-9a-f]{64}$'),
            github_user_id bigint NOT NULL CHECK (github_user_id > 0),
            github_login text NOT NULL CHECK (github_login ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$'),
            created_at timestamptz NOT NULL DEFAULT now(),
            expires_at timestamptz NOT NULL,
            revoked_at timestamptz,
            PRIMARY KEY (org_id, id),
            CHECK (expires_at > created_at)
        )
    """)
    op.execute("""
        CREATE TABLE proofmerge.runners (
            org_id uuid NOT NULL REFERENCES proofmerge.organizations (id),
            id uuid NOT NULL DEFAULT gen_random_uuid(),
            name text NOT NULL CHECK (name ~ '^[a-z0-9][a-z0-9._-]{0,62}$'),
            token_digest text NOT NULL UNIQUE CHECK (token_digest ~ '^[0-9a-f]{64}$'),
            created_at timestamptz NOT NULL DEFAULT now(),
            last_seen_at timestamptz,
            revoked_at timestamptz,
            PRIMARY KEY (org_id, id),
            UNIQUE (org_id, name)
        )
    """)
    # The approved descriptor lists required cases and metrics, so the server can
    # detect missing evidence without trusting the runner's own account.
    op.execute("ALTER TABLE proofmerge.workload_versions ADD COLUMN descriptor jsonb NOT NULL "
               "DEFAULT '{}' CHECK (jsonb_typeof(descriptor) = 'object')")
    op.execute("ALTER TABLE proofmerge.policy_versions "
               "ADD COLUMN artifact_retention_days integer NOT NULL DEFAULT 14 "
               "CHECK (artifact_retention_days BETWEEN 1 AND 90)")
    op.execute("ALTER TABLE proofmerge.repositories "
               "ADD COLUMN default_workload_version_id uuid, "
               "ADD CONSTRAINT repositories_default_workload_fk "
               "FOREIGN KEY (org_id, id, default_workload_version_id) "
               "REFERENCES proofmerge.workload_versions (org_id, repo_id, id)")
    op.execute("ALTER TABLE proofmerge.comparisons ADD COLUMN pull_author text "
               r"CHECK (pull_author ~ '^[A-Za-z0-9][A-Za-z0-9_\[\]-]{0,99}$')")
    op.execute("""
        ALTER TABLE proofmerge.runs
            ADD COLUMN lease_capability_digest text CHECK (lease_capability_digest ~ '^[0-9a-f]{64}$'),
            ADD COLUMN infrastructure_attempts integer NOT NULL DEFAULT 0 CHECK (infrastructure_attempts >= 0),
            ADD COLUMN available_at timestamptz NOT NULL DEFAULT now(),
            ADD COLUMN started_at timestamptz,
            ADD COLUMN enforcement text NOT NULL DEFAULT 'advisory'
                CHECK (enforcement IN ('advisory', 'enforced')),
            ADD COLUMN measurements jsonb CHECK (jsonb_typeof(measurements) = 'array'),
            ADD COLUMN missingness jsonb CHECK (jsonb_typeof(missingness) = 'array'),
            ADD COLUMN usage jsonb CHECK (jsonb_typeof(usage) = 'object'),
            ADD CONSTRAINT runs_capability_requires_lease
                CHECK (lease_capability_digest IS NULL OR lease_owner IS NOT NULL)
    """)
    op.execute("ALTER TABLE proofmerge.publication_outbox "
               "ADD COLUMN last_error_code text CHECK (last_error_code ~ '^[a-z][a-z0-9_]{0,63}$')")
    op.execute("ALTER TABLE proofmerge.webhook_receipts "
               "ADD COLUMN available_at timestamptz NOT NULL DEFAULT now(), "
               "ADD COLUMN attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0), "
               "ADD COLUMN last_error_code text CHECK (last_error_code ~ '^[a-z][a-z0-9_]{0,63}$')")
    op.execute("CREATE INDEX web_sessions_expiry ON proofmerge.web_sessions (org_id, expires_at) "
               "WHERE revoked_at IS NULL")
    op.execute("CREATE INDEX runs_capability ON proofmerge.runs (org_id, lease_capability_digest) "
               "WHERE lease_capability_digest IS NOT NULL")
    op.execute("CREATE INDEX audit_events_repo_history ON proofmerge.audit_events "
               "(org_id, repo_id, created_at DESC, id DESC)")

    for table in NEW_TABLES:
        predicate = "org_id = NULLIF(current_setting('proofmerge.org_id', true), '')::uuid"
        op.execute(f"ALTER TABLE proofmerge.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE proofmerge.{table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY org_scope ON proofmerge.{table} USING ({predicate}) WITH CHECK ({predicate})")

    # Browser-facing API: sessions, membership sync from verified GitHub access, replays.
    op.execute("GRANT SELECT, INSERT ON proofmerge.web_sessions TO proofmerge_api")
    op.execute("GRANT UPDATE (revoked_at) ON proofmerge.web_sessions TO proofmerge_api")
    op.execute("GRANT INSERT ON proofmerge.repository_members TO proofmerge_api")
    op.execute("GRANT UPDATE (role, verified_at, revoked_at) ON proofmerge.repository_members TO proofmerge_api")
    op.execute("GRANT SELECT (org_id, id, name, created_at, last_seen_at, revoked_at) "
               "ON proofmerge.runners TO proofmerge_api")
    op.execute("GRANT INSERT (enforcement) ON proofmerge.runs TO proofmerge_api, proofmerge_worker")
    op.execute("GRANT UPDATE (default_workload_version_id) ON proofmerge.repositories TO proofmerge_api")
    op.execute("GRANT SELECT ON proofmerge.check_runs TO proofmerge_api")
    op.execute("GRANT INSERT (org_id, repo_id, comparison_id, run_id, event_kind) "
               "ON proofmerge.publication_outbox TO proofmerge_api")

    # Runner gateway: leases and evidence only. No sessions, members, policies or publication state.
    op.execute("GRANT SELECT ON proofmerge.organizations, proofmerge.installations, proofmerge.repositories, "
               "proofmerge.policy_versions, proofmerge.workload_versions, proofmerge.comparisons, "
               "proofmerge.runs, proofmerge.runners, proofmerge.check_runs TO proofmerge_gateway")
    op.execute("GRANT UPDATE (last_seen_at) ON proofmerge.runners TO proofmerge_gateway")
    op.execute("GRANT INSERT ON proofmerge.findings, proofmerge.artifacts, proofmerge.audit_events "
               "TO proofmerge_gateway")
    op.execute("GRANT INSERT (org_id, repo_id, comparison_id, run_id, event_kind) "
               "ON proofmerge.publication_outbox TO proofmerge_gateway")
    run_columns = ("state, verdict, reason_code, coverage, lease_generation, lease_owner, lease_expires_at, "
                   "lease_capability_digest, infrastructure_attempts, available_at, started_at, measurements, "
                   "missingness, usage, finished_at")
    op.execute(f"GRANT UPDATE ({run_columns}) ON proofmerge.runs TO proofmerge_gateway")

    op.execute("GRANT UPDATE (lease_capability_digest, infrastructure_attempts, available_at, started_at, "
               "measurements, missingness, usage) ON proofmerge.runs TO proofmerge_worker")
    op.execute("GRANT UPDATE (last_error_code) ON proofmerge.publication_outbox TO proofmerge_worker")
    op.execute("GRANT UPDATE (available_at, attempts, last_error_code) ON proofmerge.webhook_receipts "
               "TO proofmerge_worker")
    op.execute("GRANT DELETE ON proofmerge.web_sessions, proofmerge.audit_events TO proofmerge_worker")
    op.execute("GRANT SELECT ON proofmerge.web_sessions, proofmerge.audit_events, proofmerge.runners "
               "TO proofmerge_worker")


def downgrade() -> None:
    _require_owner()
    op.execute("REVOKE ALL ON ALL TABLES IN SCHEMA proofmerge FROM proofmerge_gateway")
    op.execute("REVOKE DELETE, SELECT ON proofmerge.audit_events FROM proofmerge_worker")
    op.execute("REVOKE INSERT, UPDATE ON proofmerge.repository_members FROM proofmerge_api")
    op.execute("REVOKE SELECT ON proofmerge.check_runs FROM proofmerge_api")
    op.execute("REVOKE INSERT ON proofmerge.publication_outbox FROM proofmerge_api")
    op.execute("DROP TABLE proofmerge.web_sessions, proofmerge.runners")
    op.execute("DROP INDEX proofmerge.audit_events_repo_history")
    op.execute("ALTER TABLE proofmerge.webhook_receipts DROP COLUMN available_at, DROP COLUMN attempts, "
               "DROP COLUMN last_error_code")
    op.execute("ALTER TABLE proofmerge.publication_outbox DROP COLUMN last_error_code")
    op.execute("""
        ALTER TABLE proofmerge.runs
            DROP CONSTRAINT runs_capability_requires_lease,
            DROP COLUMN lease_capability_digest, DROP COLUMN infrastructure_attempts, DROP COLUMN available_at,
            DROP COLUMN started_at, DROP COLUMN enforcement, DROP COLUMN measurements,
            DROP COLUMN missingness, DROP COLUMN usage
    """)
    op.execute("ALTER TABLE proofmerge.comparisons DROP COLUMN pull_author")
    op.execute("ALTER TABLE proofmerge.repositories DROP CONSTRAINT repositories_default_workload_fk, "
               "DROP COLUMN default_workload_version_id")
    op.execute("ALTER TABLE proofmerge.policy_versions DROP COLUMN artifact_retention_days")
    op.execute("ALTER TABLE proofmerge.workload_versions DROP COLUMN descriptor")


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
