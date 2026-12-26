# 0002: Guest isolation for revision runs

Status: accepted for local use. Hosted use of untrusted code needs a VM driver.

## Decision

Revision runs go through a `GuestDriver` interface. The first driver uses Docker on Linux. Each arm of each pair gets
its own internal network and its own containers, and all of them are destroyed afterwards.

| Container | Trust | Purpose |
| --- | --- | --- |
| `app` | Untrusted | Serves the pinned revision. Knows only its database URL and the model gateway URL. |
| `db` | Trusted | PostgreSQL. The application role is not a superuser and cannot reset or read statistics for others. |
| `verifier` | Trusted | Resets fixtures, sends requests, checks the oracle, replays model responses, reads SQL statistics. |

- SQL reads come from `pg_stat_statements` in the database, outside the application. The statistics are reset after
  the fixture loads, and PostgreSQL has already removed the literals.
- Model attempts are counted by the gateway that serves the scripted responses.
- SQLite runs inside the application process, so its counter does too. That telemetry is marked `supplemental`, and a
  workload must accept it explicitly.
- Source reaches the guest as a validated `git archive` stream. Host directories are never mounted.
- Dependencies come only from the pinned runner image. A revision whose lockfile asks for something else is reported
  as unsupported. Nothing is installed during a run.

## Consequences

Containers share a kernel with their host. The hardening (no capabilities, no new privileges, read-only root, memory,
CPU and process limits, no egress) suits revisions the operator already trusts enough to run, such as their own
branches. It does not meet the architecture's bar for unknown code. The driver therefore reports its isolation level,
and the hosted runner refuses pull requests from forks unless the driver reports `vm`.

## Hosted trust default

Enrolling a repository is not permission to execute all of its branches on a shared kernel.
By default the outbound runner refuses repository revisions on a non-VM driver
(`repository_requires_vm`), before fetching or preparing source. Operators of a dedicated,
disposable machine may set `trust_container_revisions: true` **for a specific repository**
only when every reachable revision they run is trusted. Both base and head must still be
reachable from approved branch refs. Fork PRs can never use this opt-in. Revoke it and
restart the runner to return to the deny-by-default setting. The trusted bundled lab does
not require this exception. A verified VM-backed driver is not shipped.
