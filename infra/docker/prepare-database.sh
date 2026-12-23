#!/bin/sh
# Prepare a dedicated database: runtime roles and schemas once, process logins every time.
set -eu
exists=$(psql -v ON_ERROR_STOP=1 -tAc "SELECT count(*) FROM pg_namespace WHERE nspname = 'proofmerge'")
if [ "$exists" = "0" ]; then
    psql -q -v ON_ERROR_STOP=1 -f /sql/bootstrap.sql
fi
psql -q -v ON_ERROR_STOP=1 -f /sql/logins.sql
