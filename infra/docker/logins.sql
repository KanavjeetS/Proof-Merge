-- Give each process its own login that acts only as its runtime role. Run as a database administrator after
-- bootstrap.sql. Safe to repeat, which also rotates every password. psql reads the passwords from the environment.
\set ON_ERROR_STOP on
\getenv migrate_password PROOFMERGE_MIGRATE_DB_PASSWORD
\getenv api_password PROOFMERGE_API_DB_PASSWORD
\getenv gateway_password PROOFMERGE_GATEWAY_DB_PASSWORD
\getenv webhook_password PROOFMERGE_WEBHOOK_DB_PASSWORD
\getenv worker_password PROOFMERGE_WORKER_DB_PASSWORD

SELECT format('CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT', login)
FROM unnest(ARRAY['proofmerge_migrate_login', 'proofmerge_api_login', 'proofmerge_gateway_login',
                  'proofmerge_webhook_login', 'proofmerge_worker_login']) AS login
WHERE NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = login)
\gexec

ALTER ROLE proofmerge_migrate_login PASSWORD :'migrate_password' CONNECTION LIMIT 2;
ALTER ROLE proofmerge_api_login PASSWORD :'api_password' CONNECTION LIMIT 60;
ALTER ROLE proofmerge_gateway_login PASSWORD :'gateway_password' CONNECTION LIMIT 40;
ALTER ROLE proofmerge_webhook_login PASSWORD :'webhook_password' CONNECTION LIMIT 20;
ALTER ROLE proofmerge_worker_login PASSWORD :'worker_password' CONNECTION LIMIT 20;

GRANT proofmerge_owner TO proofmerge_migrate_login;
GRANT proofmerge_api TO proofmerge_api_login;
GRANT proofmerge_gateway TO proofmerge_gateway_login;
GRANT proofmerge_webhook TO proofmerge_webhook_login;
GRANT proofmerge_worker TO proofmerge_worker_login;

-- NOINHERIT keeps a login powerless until this setting makes it act as its single role.
ALTER ROLE proofmerge_migrate_login SET role = 'proofmerge_owner';
ALTER ROLE proofmerge_api_login SET role = 'proofmerge_api';
ALTER ROLE proofmerge_gateway_login SET role = 'proofmerge_gateway';
ALTER ROLE proofmerge_webhook_login SET role = 'proofmerge_webhook';
ALTER ROLE proofmerge_worker_login SET role = 'proofmerge_worker';
