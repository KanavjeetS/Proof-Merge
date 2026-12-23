"""Initial control-plane schema with organisation-scoped references and access."""

from alembic import op

revision = "0001_control_plane"
down_revision = None
branch_labels = None
depends_on = None

TENANT_TABLES = (
    "organizations",
    "installations",
    "repositories",
    "repository_members",
    "policy_versions",
    "workload_versions",
    "comparisons",
    "runs",
    "findings",
    "artifacts",
    "idempotency_keys",
    "webhook_receipts",
    "audit_events",
    "check_runs",
    "publication_outbox",
)


def upgrade() -> None:
    _require_owner()
    op.execute("""
        CREATE TABLE proofmerge.organizations (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            slug text NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE TABLE proofmerge.installations (
            org_id uuid NOT NULL REFERENCES proofmerge.organizations (id),
            id uuid NOT NULL DEFAULT gen_random_uuid(),
            github_installation_id bigint NOT NULL UNIQUE CHECK (github_installation_id > 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            revoked_at timestamptz,
            PRIMARY KEY (org_id, id),
            UNIQUE (org_id, id, github_installation_id)
        )
    """)
    op.execute("""
        CREATE TABLE proofmerge_ingress.installation_routes (
            github_installation_id bigint PRIMARY KEY,
            org_id uuid NOT NULL,
            installation_id uuid NOT NULL,
            FOREIGN KEY (org_id, installation_id, github_installation_id)
                REFERENCES proofmerge.installations (org_id, id, github_installation_id)
        )
    """)
    op.execute("""
        CREATE TABLE proofmerge.repositories (
            org_id uuid NOT NULL,
            id uuid NOT NULL DEFAULT gen_random_uuid(),
            installation_id uuid NOT NULL,
            github_repository_id bigint NOT NULL CHECK (github_repository_id > 0),
            full_name text NOT NULL CHECK (char_length(full_name) BETWEEN 3 AND 255),
            approved_policy_version_id uuid,
            created_at timestamptz NOT NULL DEFAULT now(),
            revoked_at timestamptz,
            PRIMARY KEY (org_id, id),
            UNIQUE (org_id, installation_id, github_repository_id),
            FOREIGN KEY (org_id, installation_id)
                REFERENCES proofmerge.installations (org_id, id)
        )
    """)
    op.execute("""
        CREATE TABLE proofmerge.repository_members (
            org_id uuid NOT NULL,
            repo_id uuid NOT NULL,
            github_user_id bigint NOT NULL CHECK (github_user_id > 0),
            role text NOT NULL CHECK (role IN ('reader', 'maintainer', 'owner', 'finance')),
            verified_at timestamptz NOT NULL,
            revoked_at timestamptz,
            PRIMARY KEY (org_id, repo_id, github_user_id),
            FOREIGN KEY (org_id, repo_id) REFERENCES proofmerge.repositories (org_id, id)
        )
    """)
    op.execute("""
        CREATE TABLE proofmerge.policy_versions (
            org_id uuid NOT NULL,
            repo_id uuid NOT NULL,
            id uuid NOT NULL DEFAULT gen_random_uuid(),
            version integer NOT NULL CHECK (version > 0),
            schema_version integer NOT NULL CHECK (schema_version > 0),
            digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
            document jsonb NOT NULL CHECK (jsonb_typeof(document) = 'object'),
            enforcement text NOT NULL DEFAULT 'advisory'
                CHECK (enforcement IN ('advisory', 'enforced')),
            live_cap_nano_usd bigint NOT NULL DEFAULT 0 CHECK (live_cap_nano_usd >= 0),
            created_by bigint NOT NULL CHECK (created_by > 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (org_id, repo_id, id),
            UNIQUE (org_id, repo_id, version),
            FOREIGN KEY (org_id, repo_id) REFERENCES proofmerge.repositories (org_id, id)
        )
    """)
    op.execute("""
        ALTER TABLE proofmerge.repositories ADD CONSTRAINT repositories_approved_policy_fk
            FOREIGN KEY (org_id, id, approved_policy_version_id)
            REFERENCES proofmerge.policy_versions (org_id, repo_id, id)
    """)
    op.execute("""
        CREATE TABLE proofmerge.workload_versions (
            org_id uuid NOT NULL,
            repo_id uuid NOT NULL,
            id uuid NOT NULL DEFAULT gen_random_uuid(),
            workload_key text NOT NULL CHECK (workload_key ~ '^[a-z0-9][a-z0-9._-]{0,127}$'),
            version integer NOT NULL CHECK (version > 0),
            bundle_digest text NOT NULL CHECK (bundle_digest ~ '^[0-9a-f]{64}$'),
            created_by bigint NOT NULL CHECK (created_by > 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (org_id, repo_id, id),
            UNIQUE (org_id, repo_id, workload_key, version),
            FOREIGN KEY (org_id, repo_id) REFERENCES proofmerge.repositories (org_id, id)
        )
    """)
    op.execute("""
        CREATE TABLE proofmerge.comparisons (
            org_id uuid NOT NULL,
            repo_id uuid NOT NULL,
            id uuid NOT NULL DEFAULT gen_random_uuid(),
            policy_version_id uuid NOT NULL,
            workload_version_id uuid NOT NULL,
            pull_number bigint CHECK (pull_number > 0),
            target_sha text CHECK (target_sha ~ '^([0-9a-f]{40}|[0-9a-f]{64})$'),
            base_sha text NOT NULL CHECK (base_sha ~ '^([0-9a-f]{40}|[0-9a-f]{64})$'),
            head_sha text NOT NULL CHECK (head_sha ~ '^([0-9a-f]{40}|[0-9a-f]{64})$'),
            mode text NOT NULL CHECK (mode IN ('merge_base', 'synthetic_merge', 'explicit')),
            digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
            manifest jsonb NOT NULL CHECK (jsonb_typeof(manifest) = 'object'),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (org_id, repo_id, id),
            UNIQUE (org_id, repo_id, digest),
            FOREIGN KEY (org_id, repo_id, policy_version_id)
                REFERENCES proofmerge.policy_versions (org_id, repo_id, id),
            FOREIGN KEY (org_id, repo_id, workload_version_id)
                REFERENCES proofmerge.workload_versions (org_id, repo_id, id),
            CHECK (mode <> 'synthetic_merge' OR target_sha IS NOT NULL)
        )
    """)
    op.execute("""
        CREATE TABLE proofmerge.runs (
            org_id uuid NOT NULL,
            repo_id uuid NOT NULL,
            id uuid NOT NULL DEFAULT gen_random_uuid(),
            comparison_id uuid NOT NULL,
            attempt integer NOT NULL DEFAULT 1 CHECK (attempt > 0),
            parent_run_id uuid,
            superseded_by_run_id uuid,
            state text NOT NULL DEFAULT 'queued'
                CHECK (state IN ('queued', 'leased', 'running', 'analyzing',
                                 'complete', 'failed', 'cancelled', 'superseded')),
            verdict text CHECK (verdict IN ('pass', 'fail', 'inconclusive')),
            reason_code text CHECK (reason_code ~ '^[a-z][a-z0-9_]{0,63}$'),
            coverage jsonb CHECK (jsonb_typeof(coverage) = 'object'),
            lease_generation integer NOT NULL DEFAULT 0 CHECK (lease_generation >= 0),
            lease_owner uuid,
            lease_expires_at timestamptz,
            cancel_requested_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            finished_at timestamptz,
            PRIMARY KEY (org_id, repo_id, id),
            UNIQUE (org_id, id),
            UNIQUE (org_id, repo_id, comparison_id, attempt),
            UNIQUE (org_id, repo_id, comparison_id, id),
            FOREIGN KEY (org_id, repo_id, comparison_id)
                REFERENCES proofmerge.comparisons (org_id, repo_id, id),
            FOREIGN KEY (org_id, repo_id, parent_run_id)
                REFERENCES proofmerge.runs (org_id, repo_id, id),
            FOREIGN KEY (org_id, repo_id, superseded_by_run_id)
                REFERENCES proofmerge.runs (org_id, repo_id, id),
            CHECK (parent_run_id IS DISTINCT FROM id AND superseded_by_run_id IS DISTINCT FROM id),
            CHECK (attempt = 1 OR parent_run_id IS NOT NULL),
            CHECK ((state IN ('leased', 'running', 'analyzing') AND lease_owner IS NOT NULL
                    AND lease_expires_at IS NOT NULL AND lease_generation > 0)
                OR (state NOT IN ('leased', 'running', 'analyzing') AND lease_owner IS NULL
                    AND lease_expires_at IS NULL)),
            CHECK ((state = 'complete' AND verdict IS NOT NULL AND coverage IS NOT NULL)
                OR (state = 'failed' AND verdict IS NOT NULL AND verdict = 'inconclusive')
                OR (state NOT IN ('complete', 'failed') AND verdict IS NULL)),
            CHECK ((state IN ('complete', 'failed', 'cancelled', 'superseded')) = (finished_at IS NOT NULL)),
            CHECK (state <> 'failed' OR reason_code IS NOT NULL),
            CHECK (state = 'superseded' OR superseded_by_run_id IS NULL)
        )
    """)
    op.execute("""
        CREATE TABLE proofmerge.findings (
            org_id uuid NOT NULL,
            repo_id uuid NOT NULL,
            run_id uuid NOT NULL,
            finding_key text NOT NULL CHECK (char_length(finding_key) <= 1024 AND
                finding_key ~ '^([A-Za-z0-9._~-]|%[A-F0-9]{2})+:([A-Za-z0-9._~-]|%[A-F0-9]{2})+$'),
            metric text NOT NULL CHECK (char_length(metric) BETWEEN 1 AND 128),
            evidence jsonb NOT NULL CHECK (jsonb_typeof(evidence) = 'object'),
            PRIMARY KEY (org_id, repo_id, run_id, finding_key),
            FOREIGN KEY (org_id, repo_id, run_id) REFERENCES proofmerge.runs (org_id, repo_id, id)
        )
    """)
    op.execute("""
        CREATE TABLE proofmerge.artifacts (
            org_id uuid NOT NULL,
            repo_id uuid NOT NULL,
            run_id uuid NOT NULL,
            artifact_key text NOT NULL CHECK (artifact_key ~ '^[a-z0-9][a-z0-9._-]{0,127}$'),
            object_key text NOT NULL UNIQUE,
            content_digest text NOT NULL CHECK (content_digest ~ '^[0-9a-f]{64}$'),
            byte_size bigint NOT NULL CHECK (byte_size >= 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            expires_at timestamptz NOT NULL,
            deleted_at timestamptz,
            PRIMARY KEY (org_id, repo_id, run_id, artifact_key),
            FOREIGN KEY (org_id, repo_id, run_id) REFERENCES proofmerge.runs (org_id, repo_id, id),
            CHECK (object_key = org_id::text || '/' || repo_id::text || '/' || run_id::text || '/' || artifact_key),
            CHECK (expires_at > created_at)
        )
    """)
    op.execute("""
        CREATE TABLE proofmerge.idempotency_keys (
            org_id uuid NOT NULL,
            repo_id uuid NOT NULL,
            actor_github_user_id bigint NOT NULL CHECK (actor_github_user_id > 0),
            operation text NOT NULL CHECK (operation IN ('create_run', 'replay', 'cancel')),
            key text NOT NULL CHECK (char_length(key) BETWEEN 1 AND 128),
            payload_digest text NOT NULL CHECK (payload_digest ~ '^[0-9a-f]{64}$'),
            run_id uuid NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (org_id, repo_id, actor_github_user_id, operation, key),
            FOREIGN KEY (org_id, repo_id, run_id) REFERENCES proofmerge.runs (org_id, repo_id, id)
        )
    """)
    op.execute("""
        CREATE TABLE proofmerge.webhook_receipts (
            delivery_id uuid PRIMARY KEY,
            org_id uuid NOT NULL,
            installation_id uuid NOT NULL,
            github_repository_id bigint CHECK (github_repository_id > 0),
            pull_number bigint CHECK (pull_number > 0),
            event_name text NOT NULL CHECK (event_name ~ '^[a-z][a-z0-9_]{0,63}$'),
            action text CHECK (action ~ '^[a-z][a-z0-9_]{0,63}$'),
            received_at timestamptz NOT NULL DEFAULT now(),
            processed_at timestamptz,
            FOREIGN KEY (org_id, installation_id)
                REFERENCES proofmerge.installations (org_id, id)
        )
    """)
    op.execute("""
        CREATE TABLE proofmerge.audit_events (
            org_id uuid NOT NULL REFERENCES proofmerge.organizations (id),
            repo_id uuid,
            id uuid NOT NULL DEFAULT gen_random_uuid(),
            actor_kind text NOT NULL CHECK (actor_kind IN ('github_user', 'system')),
            actor_github_user_id bigint CHECK (actor_github_user_id > 0),
            action text NOT NULL CHECK (action ~ '^[a-z][a-z0-9_.-]{0,95}$'),
            resource_id uuid NOT NULL,
            reason_code text NOT NULL CHECK (reason_code ~ '^[a-z][a-z0-9_]{0,63}$'),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (org_id, id),
            FOREIGN KEY (org_id, repo_id) REFERENCES proofmerge.repositories (org_id, id),
            CHECK ((actor_kind = 'github_user') = (actor_github_user_id IS NOT NULL))
        )
    """)
    op.execute("""
        CREATE TABLE proofmerge.check_runs (
            org_id uuid NOT NULL,
            repo_id uuid NOT NULL,
            comparison_id uuid NOT NULL,
            external_id uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
            github_check_id bigint CHECK (github_check_id > 0),
            PRIMARY KEY (org_id, repo_id, comparison_id),
            UNIQUE (org_id, repo_id, github_check_id),
            FOREIGN KEY (org_id, repo_id, comparison_id)
                REFERENCES proofmerge.comparisons (org_id, repo_id, id)
        )
    """)
    op.execute("""
        CREATE TABLE proofmerge.publication_outbox (
            org_id uuid NOT NULL,
            repo_id uuid NOT NULL,
            id uuid NOT NULL DEFAULT gen_random_uuid(),
            comparison_id uuid NOT NULL,
            run_id uuid NOT NULL,
            event_kind text NOT NULL CHECK (event_kind IN ('check_queued', 'check_finalized')),
            created_at timestamptz NOT NULL DEFAULT now(),
            available_at timestamptz NOT NULL DEFAULT now(),
            delivered_at timestamptz,
            attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            PRIMARY KEY (org_id, repo_id, id),
            UNIQUE (org_id, repo_id, run_id, event_kind),
            FOREIGN KEY (org_id, repo_id, comparison_id, run_id)
                REFERENCES proofmerge.runs (org_id, repo_id, comparison_id, id),
            FOREIGN KEY (org_id, repo_id, comparison_id)
                REFERENCES proofmerge.check_runs (org_id, repo_id, comparison_id)
        )
    """)
    _index_and_restrict()


def _index_and_restrict() -> None:
    op.execute("CREATE INDEX repository_members_lookup ON proofmerge.repository_members "
               "(org_id, github_user_id, repo_id) WHERE revoked_at IS NULL")
    op.execute("CREATE INDEX comparisons_pr_history ON proofmerge.comparisons "
               "(org_id, repo_id, pull_number, created_at DESC, id DESC)")
    op.execute("CREATE INDEX runs_repo_history ON proofmerge.runs "
               "(org_id, repo_id, created_at DESC, id DESC)")
    op.execute("CREATE INDEX runs_claimable ON proofmerge.runs (org_id, created_at, id) WHERE state = 'queued'")
    op.execute("CREATE INDEX runs_live_leases ON proofmerge.runs "
               "(org_id, lease_expires_at, repo_id) WHERE lease_owner IS NOT NULL")
    op.execute("CREATE INDEX artifacts_due ON proofmerge.artifacts "
               "(org_id, expires_at) WHERE deleted_at IS NULL")
    op.execute("CREATE INDEX webhook_receipts_pending ON proofmerge.webhook_receipts "
               "(org_id, received_at, delivery_id) WHERE processed_at IS NULL")
    op.execute("CREATE INDEX audit_events_history ON proofmerge.audit_events (org_id, created_at DESC, id DESC)")
    op.execute("CREATE INDEX publication_outbox_pending ON proofmerge.publication_outbox "
               "(org_id, available_at, id) WHERE delivered_at IS NULL")

    for table in TENANT_TABLES:
        table_name = f"proofmerge.{table}"
        tenant_column = "id" if table == "organizations" else "org_id"
        predicate = f"{tenant_column} = NULLIF(current_setting('proofmerge.org_id', true), '')::uuid"
        op.execute(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY org_scope ON {table_name} USING ({predicate}) WITH CHECK ({predicate})")

    op.execute("GRANT SELECT ON proofmerge.organizations, proofmerge.installations, "
               "proofmerge.repositories, proofmerge.policy_versions, proofmerge.workload_versions, "
               "proofmerge.comparisons, proofmerge.runs, proofmerge.findings, proofmerge.artifacts "
               "TO proofmerge_api, proofmerge_worker")
    op.execute("GRANT SELECT ON proofmerge.repository_members, proofmerge.idempotency_keys, "
               "proofmerge.audit_events TO proofmerge_api")
    op.execute("GRANT INSERT ON proofmerge.policy_versions, proofmerge.workload_versions, "
               "proofmerge.idempotency_keys TO proofmerge_api")
    op.execute("GRANT INSERT ON proofmerge.comparisons TO proofmerge_api, proofmerge_worker")
    op.execute("GRANT INSERT (org_id, repo_id, id, comparison_id, attempt, parent_run_id) "
               "ON proofmerge.runs TO proofmerge_api, proofmerge_worker")
    op.execute("GRANT INSERT ON proofmerge.audit_events TO proofmerge_api, proofmerge_worker")
    op.execute("GRANT UPDATE (approved_policy_version_id) ON proofmerge.repositories TO proofmerge_api")
    op.execute("GRANT UPDATE (cancel_requested_at) ON proofmerge.runs TO proofmerge_api")
    op.execute("GRANT UPDATE (state, verdict, reason_code, coverage, lease_generation, lease_owner, "
               "lease_expires_at, superseded_by_run_id, finished_at) ON proofmerge.runs TO proofmerge_worker")
    op.execute("GRANT INSERT ON proofmerge.findings, proofmerge.artifacts TO proofmerge_worker")
    op.execute("GRANT UPDATE (deleted_at) ON proofmerge.artifacts TO proofmerge_worker")
    op.execute("GRANT SELECT, INSERT ON proofmerge.check_runs, proofmerge.publication_outbox TO proofmerge_worker")
    op.execute("GRANT UPDATE (github_check_id) ON proofmerge.check_runs TO proofmerge_worker")
    op.execute("GRANT UPDATE (available_at, delivered_at, attempts) ON proofmerge.publication_outbox "
               "TO proofmerge_worker")
    op.execute("GRANT SELECT ON proofmerge_ingress.installation_routes TO proofmerge_webhook")
    op.execute("GRANT SELECT (delivery_id), INSERT "
               "(delivery_id, org_id, installation_id, github_repository_id, pull_number, event_name, action) "
               "ON proofmerge.webhook_receipts TO proofmerge_webhook")
    op.execute("GRANT SELECT ON proofmerge.webhook_receipts TO proofmerge_worker")
    op.execute("GRANT UPDATE (processed_at) ON proofmerge.webhook_receipts TO proofmerge_worker")


def downgrade() -> None:
    _require_owner()
    for table in ("publication_outbox", "check_runs", "audit_events", "webhook_receipts", "idempotency_keys",
                  "artifacts", "findings", "runs", "comparisons", "workload_versions"):
        op.execute(f"DROP TABLE proofmerge.{table}")
    op.execute("ALTER TABLE proofmerge.repositories DROP CONSTRAINT repositories_approved_policy_fk")
    for table in ("policy_versions", "repository_members", "repositories"):
        op.execute(f"DROP TABLE proofmerge.{table}")
    op.execute("DROP TABLE proofmerge_ingress.installation_routes")
    op.execute("DROP TABLE proofmerge.installations")
    op.execute("DROP TABLE proofmerge.organizations")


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
