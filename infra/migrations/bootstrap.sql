-- Run once per dedicated ProofMerge database as a database administrator.
-- Roles are cluster-scoped and are created only when absent.
BEGIN;

DO $roles$
DECLARE
    role_name text;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['proofmerge_owner', 'proofmerge_api', 'proofmerge_worker',
                                     'proofmerge_webhook', 'proofmerge_gateway'] LOOP
        IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = role_name) THEN
            EXECUTE format('CREATE ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE '
                           'NOREPLICATION NOBYPASSRLS', role_name);
        END IF;
    END LOOP;
END
$roles$;

CREATE SCHEMA proofmerge AUTHORIZATION proofmerge_owner;
CREATE SCHEMA proofmerge_ingress AUTHORIZATION proofmerge_owner;
REVOKE ALL ON SCHEMA proofmerge, proofmerge_ingress FROM PUBLIC;
GRANT USAGE ON SCHEMA proofmerge TO proofmerge_api, proofmerge_worker, proofmerge_webhook, proofmerge_gateway;
GRANT USAGE ON SCHEMA proofmerge_ingress TO proofmerge_webhook;

COMMIT;
