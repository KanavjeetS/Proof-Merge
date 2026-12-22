# Threat model

This covers ProofMerge as built: the CLI, the hosted control plane and Docker guests. Review it whenever a process gains
a credential, a network path or a new kind of input.

## What we protect

1. The truth of a verdict. A wrong pass is worse than no answer.
2. Customer source, and the credentials of GitHub, the database and the runner host.
3. Separation between organisations, repositories and roles.
4. The privacy of evidence. It holds counts, fingerprints and operation names, never prompts, SQL literals or payloads.

## Boundaries and controls

| Attacker | Attempt | Control | Where it is proved |
| --- | --- | --- | --- |
| Pull request author | Reach the internet, the host or cloud metadata from candidate code | Isolated internal network per arm, no gateway address, no capabilities, read-only root, no mounts | `tests/test_guests.py` |
| Pull request author | Change the oracle, budget or workload in the same change | Those come from the approved registration. The candidate tree supplies only application source | `tests/test_worker_intake.py`, `tests/test_runner_supervisor.py` |
| Pull request author | Forge or hide telemetry | SQL counts come from the database, model attempts from the gateway. In-process counts are supplemental and must be accepted explicitly | `tests/test_guests.py`, `tests/test_evidence.py` |
| Pull request author | Move work out of the measured request, or read in a way that is not a plain query | Work after the response counts until everything is quiet. Cursors, copies, queries inside functions and reads on dropped connections count. An unknown kind of statement or an open transaction makes the count missing | `tests/test_sql.py`, `tests/test_runner_supervisor.py`, `tests/test_guests.py` |
| Pull request author | Crash, stall or go silent to avoid a failure | Missing evidence is inconclusive, never a pass. Every arm and run has a deadline | `tests/test_evidence.py`, `tests/test_guests.py` |
| Pull request author | Escape through repository content | Source is read from Git objects. Links, submodules, unsafe paths and oversized trees are refused. Hooks and filters never run | `tests/test_runner_source.py`, `tests/test_revisions.py` |
| Fork contributor | Run code on a kernel shared with the runner | Refused unless the driver reports `vm`. The pull request's fork flag is part of the comparison, and both commits must be on the repository's own `origin` branches | `tests/test_runner_agent.py` |
| Internet | Forge or repeat a webhook | HMAC over the raw bytes, size limits, one receipt per delivery ID | `tests/test_ingress.py`, `tests/test_webhooks.py` |
| Stolen runner token | Publish a verdict, or finish another run | Runners upload evidence, not verdicts. Each lease has its own capability and generation, and tokens can be revoked | `tests/test_gateway.py`, `tests/test_completion.py` |
| Signed-in user | Read another repository or organisation | Membership check on every request, forced row security, composite keys. Unknown and forbidden runs both answer 404 | `tests/test_api_access.py`, `tests/test_migrations.py` |
| Other website | Act through a signed-in browser | SameSite cookie, exact Origin check, CSRF token, strict CSP, no framing | `tests/test_api_auth.py` |
| Late or slow runner | Report success for an old head or an old target branch | Fenced completion. The publisher rereads the head and the merge base, and only the comparison selected last can publish success | `tests/test_worker_publisher.py` |
| Insider with a database login | Read more than the process needs | One role per process, column-level grants, no bypass of row security | `tests/test_migrations.py`, `infra/migrations/smoke.sql` |

## Accepted risks

- **Docker guests share a kernel.** They suit an operator's own branches. A kernel exploit in candidate code would reach
  the runner host, so use a dedicated host that holds nothing else. Unknown code needs a VM driver, which is not built.
- **The runner reports honestly.** A compromised runner can invent evidence for the runs it leases. It cannot affect
  other runs, and replaying on a second runner shows the difference.
- **Work can be delayed on purpose.** A request is over after one quiet second. Code that sleeps for longer before it
  queries can escape the last measurement, or appear in a later one. This does not happen by accident in the supported
  stack.
- **One read per dropped connection can be missed.** This needs a query without parameters that already ran more than five
  times on that connection, which was then closed inside a transaction. PostgreSQL records neither a plan nor a call.
- **Checks belong to a commit.** Two pull requests with the same head commit and different targets share one result.
- **Membership can be 12 hours old.** GitHub roles are read at sign-in. Revoking an installation takes effect at once.
- **Timing is not evidence.** Durations are recorded but never decide a verdict.

## Before untrusted use

Build and review a VM guest driver, commission an external penetration test, and complete the restore drill on the real
hosting account.
