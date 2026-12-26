# Operate ProofMerge

This guide runs the control plane on one host with Compose and one or more runners elsewhere. The GitHub App, public
HTTPS origin and hosting account are yours to provide.

| Process | Port | Credential it holds | What it can do |
| --- | --- | --- | --- |
| `ingress` | 8001 | Webhook secret, webhook database login | Record verified deliveries |
| `api` | 8000 | OAuth client, API database login | Serve the dashboard and browser API. Reads evidence only |
| `gateway` | 8002 | Gateway database login | Issue leases to runners, evaluate evidence |
| `worker` | 9464 (metrics) | GitHub App key, worker database login | Create runs, publish checks, run maintenance |
| `runner` | none | Runner token, local clones | Measure revisions in Docker guests |

No runner holds a database login or a GitHub write token, and no guest holds any credential.

## Install

1. Copy `infra/.env.example` to `infra/.env`. Set every password, the public URL and a random webhook secret. Git ignores
   the file.
2. Build the image and prepare the database.

   ```text
   docker compose -f infra/compose.yaml build migrate
   docker compose -f infra/compose.yaml run --rm migrate
   ```

3. Create the organisation, then put its ID in `PROOFMERGE_ORG_ID`. Compose starts one organisation per deployment.

   ```text
   docker compose -f infra/compose.yaml run --rm admin create-org --slug YOUR_ORG
   ```

4. Create the GitHub App (below), set its values in `infra/.env`, and start everything.

   ```text
   docker compose -f infra/compose.yaml up -d
   ```

5. Put a TLS proxy in front of the loopback ports. Send `POST /v1/github/events` to 8001, `/v1/runner/` to 8002 and
   everything else to 8000. Keep 9464 private. The proxy must pass the original `Host` and `Origin` headers.

## Create the GitHub App

- Repository permissions: Checks write, Contents read, Pull requests read, Metadata read. Nothing else.
- Events: Pull request. GitHub always sends the installation events.
- Webhook URL: `https://YOUR_HOST/v1/github/events`, with a random secret of at least 32 characters.
- User authorization callback URL: `https://YOUR_HOST/v1/auth/github/callback`.
- Store the private key outside the repository and set `PROOFMERGE_GITHUB_PRIVATE_KEY_PATH` to it. The key must be
  readable by user 10001.

Install the App on one test repository first. Then register both, using the numeric IDs GitHub shows.

```text
docker compose -f infra/compose.yaml run --rm admin register-installation --github-installation-id ID
docker compose -f infra/compose.yaml run --rm admin register-repository --github-installation-id ID \
  --github-repository-id ID --full-name OWNER/NAME --approved-by YOUR_GITHUB_USER_ID
```

Every repository starts with the advisory policy. An owner turns on enforcement in the dashboard after the gates in
[plan.md](../plan.md) pass. GitHub blocks a merge only if you also make the ProofMerge check required.

## Enrol a runner

A runner needs Linux, Python 3.11, Git and Docker 28 or newer. Give it a dedicated host: whoever controls Docker
controls that machine.

1. Create its token. It is shown once.

   ```text
   docker compose -f infra/compose.yaml run --rm admin create-runner --name runner-1
   ```

2. Install ProofMerge from a checkout with `pip install -e ".[control]"`, clone each repository with read-only access,
   and write the configuration next to the token file (mode 0600).

   ```json
   {
     "gateway_url": "https://YOUR_HOST",
     "token_file": "runner-token",
     "repositories": [{"full_name": "OWNER/NAME", "path": "/var/lib/proofmerge/clones/name", "fetch": true}],
     "workloads": ["/var/lib/proofmerge/workloads/name"]
   }
   ```

3. Register the workload. The first command checks the bundle, writes its descriptor and prints its digest. The
   dashboard and the control plane never see its requests or fixtures.

   ```text
   proofmerge workload workloads/name > descriptor.json
   docker compose -f infra/compose.yaml run --rm -T admin register-workload --repo REPOSITORY_UUID --key KEY \
     --descriptor - --bundle-digest DIGEST --approved-by YOUR_GITHUB_USER_ID --default < descriptor.json
   ```

4. Start it with `python -m services.runner.agent --config runner.json`, or use
   [the systemd unit](runner/proofmerge-runner.service). The unit can write only to `/var/lib/proofmerge`, so keep the
   clones there. Make it the home directory of the `proofmerge` user, which also holds the read-only Git credential.

By default a registered repository does not authorize shared-kernel execution of any of its revisions. On a dedicated disposable host only, set `"trust_container_revisions": true` in its repository entry to permit trusted own-branch comparisons. Leave it unset for unknown code. Without it, revisions return `repository_requires_vm`; the bundled synthetic lab still works.

The runner refuses pull requests from forks, because its Docker guests share a kernel with the host
([decision 0002](../docs/decisions/0002-guest-boundary.md)). Those checks end as inconclusive with the reason
`fork_requires_vm`.

## Watch

Scrape `worker:9464/metrics`. Labels never contain a repository or pull request.

| Signal | Act when | Likely cause |
| --- | --- | --- |
| `/healthz` on the worker | It fails for 2 minutes | The loop is stuck. Restart the worker, leases are fenced |
| `proofmerge_queue_age_seconds` | Above 600 | No runner, or its token was revoked |
| `proofmerge_outbox_oldest_age_seconds` | Above 600 | GitHub is unavailable, or the App lost a permission |
| `proofmerge_receipts_pending` | It grows for 10 minutes | GitHub is unavailable, or intake keeps failing |
| `proofmerge_expired_leases` | Above 0 for 5 minutes | The worker is down, so nothing is reclaimed |
| `proofmerge_incomplete_fraction` | Above 0.05 | Unsupported revisions, or Docker trouble on the runner host |
| `/readyz` on the API and gateway | It fails | The database is unreachable |

## Upgrade and roll back

Migrations only add. Apply them first, then restart the services on the new image. To roll back, start the previous
image and leave the database as it is. Never run a downgrade on a database that holds evidence. Stopping a runner with
SIGTERM ends its comparison, removes its guests and lets the lease return to the queue.

## Back up and restore

Back up the database and the evidence volume together, and keep the deletion receipts printed by
`delete-repository` somewhere outside both. The target is at most 15 minutes of lost data and 4 hours to recover, which
needs continuous WAL archiving from your PostgreSQL provider. A nightly dump alone does not meet it.

```text
docker compose -f infra/compose.yaml exec -T db pg_dump -U postgres --clean --if-exists proofmerge > proofmerge.sql
```

1. Stop every service except `db`.
2. Run `docker compose -f infra/compose.yaml run --rm prepare-database`. A dump holds no roles, so a new server needs
   them before the restore.
3. Restore the database, then the evidence volume.

   ```text
   docker compose -f infra/compose.yaml exec -T db psql -U postgres -d proofmerge -v ON_ERROR_STOP=1 < proofmerge.sql
   ```

4. Run `docker compose -f infra/compose.yaml run --rm migrate`.
5. Delete again what the backup brought back:
   `docker compose -f infra/compose.yaml run --rm -T admin replay-deletions --receipts - < receipts.jsonl`
6. Start the services. Evidence without a row is swept after an hour, and a row without evidence shows as unavailable.

`python tools/deployment_smoke.py` rehearses these commands, and `python tools/drills/restore.py` checks the restored
data and permissions in detail.

## Respond to an incident

A running container keeps its old settings. After a change to `infra/.env`, recreate the services that use it with
`docker compose -f infra/compose.yaml up -d --force-recreate SERVICE`. A plain `restart` does not read the file again.

- **A check blocks a good change.** An owner sets the policy to advisory. This applies to new runs, and the audit log
  records who did it. Keep the run ID, replay it, and fix the cause before you enforce again.
- **A runner token leaks.** Run `admin revoke-runner --name NAME`. Its live lease dies at the next heartbeat. Then
  enrol a new one.
- **The webhook secret leaks.** Replace it in GitHub and in `infra/.env`, then recreate `ingress`. Deliveries sent in
  between can be redelivered from the App's settings.
- **The App key leaks.** Delete the key in GitHub first, then create another and recreate `worker`.
- **A database password leaks.** Change it in `infra/.env`, run `prepare-database` and recreate the services. For the
  administrator password, first run `docker compose -f infra/compose.yaml exec db psql -U postgres -c '\password'` and
  enter the new value.
- **Someone must lose access now.** `admin revoke-installation` stops one installation at once. Removing a person from
  the GitHub repository takes effect when their session is next verified, at most 12 hours later.
