-- Run as the administrator on a disposable migrated database with ON_ERROR_STOP=1.
\set ON_ERROR_STOP on
BEGIN;

SET LOCAL ROLE proofmerge_owner;
SELECT set_config('proofmerge.org_id', '00000000-0000-0000-0000-000000000001', true);
INSERT INTO proofmerge.organizations (id, slug)
VALUES ('00000000-0000-0000-0000-000000000001', 'smoke-one');
INSERT INTO proofmerge.installations (org_id, id, github_installation_id)
VALUES ('00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000003', 1);
INSERT INTO proofmerge_ingress.installation_routes (github_installation_id, org_id, installation_id)
VALUES (1, '00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000003');
INSERT INTO proofmerge.repositories (org_id, id, installation_id, github_repository_id, full_name)
VALUES ('00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000004',
        '00000000-0000-0000-0000-000000000003', 1, 'smoke/one');

SELECT set_config('proofmerge.org_id', '00000000-0000-0000-0000-000000000002', true);
INSERT INTO proofmerge.organizations (id, slug)
VALUES ('00000000-0000-0000-0000-000000000002', 'smoke-two');
DO $test$
BEGIN
    BEGIN
        INSERT INTO proofmerge.repositories (org_id, installation_id, github_repository_id, full_name)
        VALUES ('00000000-0000-0000-0000-000000000002', '00000000-0000-0000-0000-000000000003', 1, 'smoke/two');
        RAISE EXCEPTION 'repository should not reference an installation from a different organisation';
    EXCEPTION WHEN foreign_key_violation THEN
        NULL;
    END;
END
$test$;

SELECT set_config('proofmerge.org_id', '', true);
DO $test$
BEGIN
    IF EXISTS (SELECT FROM proofmerge.organizations) THEN
        RAISE EXCEPTION 'FORCE ROW LEVEL SECURITY must apply to the table owner';
    END IF;
END
$test$;

SET LOCAL ROLE proofmerge_api;
DO $test$
BEGIN
    IF EXISTS (SELECT FROM proofmerge.organizations) THEN
        RAISE EXCEPTION 'missing tenant context should return an empty result';
    END IF;
    IF has_schema_privilege(current_user, 'proofmerge_ingress', 'USAGE') THEN
        RAISE EXCEPTION 'the API login must lack access to the ingress routing map';
    END IF;
END
$test$;

SELECT set_config('proofmerge.org_id', '00000000-0000-0000-0000-000000000001', true);
DO $test$
BEGIN
    IF (SELECT array_agg(slug) FROM proofmerge.organizations) IS DISTINCT FROM ARRAY['smoke-one'] THEN
        RAISE EXCEPTION 'organisation A should see only its own row';
    END IF;
    BEGIN
        INSERT INTO proofmerge.policy_versions (org_id, repo_id, version, schema_version, digest, document, created_by)
        VALUES ('00000000-0000-0000-0000-000000000002', '00000000-0000-0000-0000-000000000004',
                1, 1, repeat('0', 64), '{}', 1);
        RAISE EXCEPTION 'an API write with another organisation ID should be rejected';
    EXCEPTION WHEN insufficient_privilege THEN
        NULL;
    END;
    IF has_table_privilege(current_user, 'proofmerge.policy_versions', 'UPDATE, DELETE, TRUNCATE') THEN
        RAISE EXCEPTION 'runtime policy versions must be immutable';
    END IF;
END
$test$;

INSERT INTO proofmerge.policy_versions (org_id, repo_id, id, version, schema_version, digest, document, created_by)
VALUES ('00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000004',
        '00000000-0000-0000-0000-000000000006', 1, 1, repeat('0', 64), '{}', 1);
UPDATE proofmerge.repositories SET approved_policy_version_id = '00000000-0000-0000-0000-000000000006'
WHERE id = '00000000-0000-0000-0000-000000000004';
INSERT INTO proofmerge.workload_versions (org_id, repo_id, id, workload_key, version, bundle_digest, created_by)
VALUES ('00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000004',
        '00000000-0000-0000-0000-000000000007', 'lab', 1, repeat('1', 64), 1);
INSERT INTO proofmerge.comparisons (org_id, repo_id, id, policy_version_id, workload_version_id,
                                    base_sha, head_sha, mode, digest, manifest)
VALUES ('00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000004',
        '00000000-0000-0000-0000-000000000008', '00000000-0000-0000-0000-000000000006',
        '00000000-0000-0000-0000-000000000007', repeat('a', 40), repeat('b', 40), 'explicit', repeat('2', 64), '{}');
INSERT INTO proofmerge.runs (org_id, repo_id, id, comparison_id)
VALUES ('00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000004',
        '00000000-0000-0000-0000-000000000009', '00000000-0000-0000-0000-000000000008');

SELECT set_config('proofmerge.org_id', '00000000-0000-0000-0000-000000000002', true);
DO $test$
BEGIN
    IF (SELECT array_agg(slug) FROM proofmerge.organizations) IS DISTINCT FROM ARRAY['smoke-two']
        OR EXISTS (SELECT FROM proofmerge.repositories) OR EXISTS (SELECT FROM proofmerge.runs) THEN
        RAISE EXCEPTION 'the second tenant context must not retain visibility into the first';
    END IF;
END
$test$;

SET LOCAL ROLE proofmerge_webhook;
SELECT set_config('proofmerge.org_id', '00000000-0000-0000-0000-000000000001', true);
DO $test$
BEGIN
    IF NOT EXISTS (SELECT FROM proofmerge_ingress.installation_routes WHERE github_installation_id = 1)
        OR has_table_privilege(current_user, 'proofmerge.runs', 'SELECT') THEN
        RAISE EXCEPTION 'the webhook role must be able to route deliveries without reading runs';
    END IF;
END
$test$;
INSERT INTO proofmerge.webhook_receipts (delivery_id, org_id, installation_id, event_name)
VALUES ('00000000-0000-0000-0000-000000000005', '00000000-0000-0000-0000-000000000001',
        '00000000-0000-0000-0000-000000000003', 'pull_request');
INSERT INTO proofmerge.webhook_receipts (delivery_id, org_id, installation_id, event_name)
VALUES ('00000000-0000-0000-0000-000000000005', '00000000-0000-0000-0000-000000000001',
        '00000000-0000-0000-0000-000000000003', 'pull_request')
ON CONFLICT (delivery_id) DO NOTHING;

SET LOCAL ROLE proofmerge_worker;
DO $test$
BEGIN
    IF (SELECT count(*) FROM proofmerge.webhook_receipts WHERE processed_at IS NULL) <> 1 THEN
        RAISE EXCEPTION 'the pending queue should contain one signed and deduplicated receipt';
    END IF;
    IF has_schema_privilege(current_user, 'proofmerge_ingress', 'USAGE') THEN
        RAISE EXCEPTION 'the worker must lack access to the ingress routing map';
    END IF;
END
$test$;

UPDATE proofmerge.runs SET state = 'leased', lease_generation = 1,
    lease_owner = '00000000-0000-0000-0000-000000000010', lease_expires_at = now() + interval '90 seconds'
WHERE id = '00000000-0000-0000-0000-000000000009' AND state = 'queued';
UPDATE proofmerge.runs SET state = 'complete', verdict = 'fail', coverage = '{"required":1,"observed":1}',
    finished_at = now(), lease_owner = NULL, lease_expires_at = NULL
WHERE id = '00000000-0000-0000-0000-000000000009' AND lease_generation = 1
    AND lease_owner = '00000000-0000-0000-0000-000000000010' AND lease_expires_at > now();
INSERT INTO proofmerge.findings (org_id, repo_id, run_id, finding_key, metric, evidence)
VALUES ('00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000004',
        '00000000-0000-0000-0000-000000000009', 'orders%3A20:sql.select.count', 'sql.select.count', '{}');
DO $test$
BEGIN
    IF NOT EXISTS (SELECT FROM proofmerge.runs WHERE state = 'complete' AND verdict = 'fail') THEN
        RAISE EXCEPTION 'worker should be able to complete the leased run in its own scope';
    END IF;
END
$test$;

ROLLBACK;

DO $test$
BEGIN
    IF NULLIF(current_setting('proofmerge.org_id', true), '') IS NOT NULL THEN
        RAISE EXCEPTION 'tenant context must reset at the transaction boundary';
    END IF;
END
$test$;
