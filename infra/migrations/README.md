# Control-plane migrations

| Revision | Adds |
| --- | --- |
| `0001_control_plane` | Tenants, comparisons, runs, findings, artifacts, receipts, outbox and row security |
| `0002_run_lifecycle` | Fenced completion, web sessions, model usage and the gateway role's grants |
| `0003_installation_revocation` | Repository IDs on installation receipts and the worker's right to revoke access |
| `0004_data_lifecycle` | 90 day retention grants and indexes for the worker, and repository deletion receipts |
| `0005_check_selection` | Which comparison is current for a pull request |

[Compose](../compose.yaml) applies all of this through `infra/docker/prepare-database.sh`. The steps below are for review or
for a managed database. The CLI's offline dependencies do not change. The database is for trusted control-plane processes. Guests and pull request builds must never receive a database login.

## Run the migration

Use a disposable PostgreSQL instance for a first review. Run `bootstrap.sql` with a database administrator once per new cluster and dedicated database. It creates NOLOGIN roles and their schemas. Provision separate login principals through the database administrator, for example with [`logins.sql`](../docker/logins.sql). Grant the migration login membership in `proofmerge_owner` and configure it to use that role when connecting. Give each runtime login only its corresponding runtime role. On an existing shared cluster, manage the cluster-scoped role definitions separately and create the two owned schemas in the ProofMerge database. Keep all runtime principals out of `proofmerge_owner` and grant no `BYPASSRLS`, superuser, or extra table privileges.

With Alembic and SQLAlchemy installed, generate SQL for review from the project root.

```text
python -m alembic -c infra/migrations/alembic.ini upgrade head --sql
```

Use `psql --set ON_ERROR_STOP=1` to apply `bootstrap.sql`. On a subsequent connection set the active role to `proofmerge_owner` and apply the generated SQL. To use Alembic directly, install a PostgreSQL driver and set `PROOFMERGE_MIGRATION_DATABASE_URL` to the migration connection URL for that driver. Configure the connection's active role before invoking `upgrade head`. Alembic tracks revisions in `proofmerge.alembic_version`. Keep the migration credential outside applications and logs. See [Alembic offline mode](https://alembic.sqlalchemy.org/en/latest/offline.html).

On an already migrated disposable database, execute `smoke.sql` with the database administrator and `ON_ERROR_STOP=1`. It creates and rolls back two synthetic organisations. To review the teardown, generate `downgrade 0001_control_plane:base --sql` with the same config. The downgrade drops all control-plane tables and is suitable only for a fresh disposable database. Roll back deployed application code without dropping evidence tables.

## Scope and privileges

- `proofmerge_webhook` reads a minimal installation map and records a verified delivery. A receipt with `processed_at` unset is durable pending work. Write only typed event routing fields. Repeat delivery IDs use `ON CONFLICT (delivery_id) DO NOTHING`. Do not store webhook bodies. Limit the ingress login to the webhook process and scope a transaction to the routing table's organisation.
- `proofmerge_api` reads within the organisation and writes selected fields. The API still checks verified repository membership, role, installation revocation and artifact expiry. It is responsible for making the approved policy pointer and its audit event atomic. Use the API session outside this database to identify the user. A finance user's authority applies to aggregate API responses.
- `proofmerge_gateway` authenticates runners, claims leases and stores completions for them. It never sees sessions or members.
- `proofmerge_worker` claims scoped work and may append evidence, update lease and completion state, and publish deferred GitHub check intents. Configure which organisations the worker schedules outside ordinary tenant-guarded queries. Use one transaction to complete a run, append findings, and create its outbox intent. Keep external GitHub and artifact operations out of retryable database transactions. The worker owns remote ID reconciliation and must check active head before publication.
- The privileged provisioning path owns installations, repository membership and installation routing updates. Atomically delete the routing entry when marking an installation revoked. This path is separate from the routine control-plane roles. Audit retention, artifact deletion and provisioning procedures need integration review before activation.

At transaction start pass the verified UUID as a bound parameter to `SELECT set_config('proofmerge.org_id', :org_id, true)`. Complete or roll back the transaction before returning a connection to the pool. All tenant tables apply forced RLS with read and write predicates. The unset or reset context returns no rows. Composite references include organisation and repository IDs so foreign keys cannot accidentally point out of scope. Transaction-local context guards against missing filters in trusted code. The application must prevent arbitrary SQL and verify who can select each organisation before assigning context. PostgreSQL superusers and roles with `BYPASSRLS` can bypass row policies. [PostgreSQL row security](https://www.postgresql.org/docs/16/ddl-rowsecurity.html) and [transaction-local settings](https://www.postgresql.org/docs/16/functions-admin.html).

## Durable identities

- An immutable `comparisons` row pins revisions, mode, manifest and the approved workload and policy versions. Compute its digest from canonical validated input before writing. `runs` adds a numbered attempt and retains links to replays, superseding runs and patches. Its claim index scans an organisation's oldest queued entries. Claim, heartbeat and complete operations must match lease owner, generation and deadline. A lease expiry or terminal update clears both owner and expiry.
- Use `idempotency_keys.payload_digest` to detect reuse of a client key with different input. Write the idempotency result with the mutation. A check mapping is unique per comparison and permanently stores its external ID for reconciliation. One outbox entry per event and run prevents a retry from multiplying intents.
- `findings.evidence`, `comparisons.manifest`, `runs.coverage`, and `policy_versions.document` accept JSON objects. The caller validates version and structure, redacts content, bounds size and controls digests before persistence. `artifacts.object_key` is fixed to an organisation, repository, run and bounded key. The application authenticates every fetch and controls object storage TTL and deletion.
