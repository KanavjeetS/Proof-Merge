# 0003: Control-plane contract

Status: accepted. This records choices that the architecture leaves open.

## Processes and database roles

| Process | Entry point | Database role | Environment |
| --- | --- | --- | --- |
| Ingress | `services.api.app:create_app` | `proofmerge_webhook` | `PROOFMERGE_WEBHOOK_DATABASE_URL`, `PROOFMERGE_GITHUB_WEBHOOK_SECRET` |
| Browser API | `services.api.app:create_control_app` | `proofmerge_api` | `PROOFMERGE_API_DATABASE_URL`, `PROOFMERGE_ORG_ID`, `PROOFMERGE_PUBLIC_URL` |
| Runner gateway | `services.api.app:create_gateway_app` | `proofmerge_gateway` | `PROOFMERGE_GATEWAY_DATABASE_URL`, `PROOFMERGE_ORG_ID` |
| Worker | `python -m services.worker` | `proofmerge_worker` | `PROOFMERGE_WORKER_DATABASE_URL`, `PROOFMERGE_ORG_ID`, GitHub App settings |
| Provisioning | `python -m services.admin` | `proofmerge_owner` | `PROOFMERGE_ADMIN_DATABASE_URL` |

- The first installation serves one organisation, so its ID is process configuration and never comes from a request.
- Every transaction starts by setting `proofmerge.org_id` locally. `services/common/database.py` owns that helper.
- API, gateway and worker share a private evidence directory through `PROOFMERGE_EVIDENCE_DIR`.

## Authorization

- Roles, per repository: `reader`, `maintainer` (reader, plus run, replay and cancel), `owner` (maintainer, plus policy,
  settings and audit) and `finance` (repository name and cost aggregates only, never runs, findings or artifacts).
- A resource the caller may not see returns 404. A visible resource with an insufficient role returns 403.
- Membership rows must be unrevoked, and so must the repository and installation.
- The session cookie is `__Host-proofmerge` (HttpOnly, Secure, SameSite=Lax). It is `proofmerge` without the prefix
  only when the public URL is plain HTTP on a loopback host. The database stores the SHA-256 digest of its token.
- The CSRF token is `HMAC-SHA256(session token, "csrf")` in hex. Every mutation needs it in `X-CSRF-Token`, plus an
  `Origin` header equal to the public origin.

## Runs

- A comparison manifest is `{schema, mode, github_repository_id, base, head, target, fork, workload: {key, version, digest},
  policy_version, policy_digest, pairs, seed}`. Its canonical SHA-256 is the comparison digest and its deduplication
  key. The version is included because enforcement and retention belong to it and not to the document's digest.
- Creating a run for an existing comparison without a replay returns the latest attempt.
- Only the comparison the worker last selected for a pull request can publish success, and every ProofMerge check of
  that pull request on the head commit shows its state or cancelled. GitHub attaches checks to a commit, so two pull
  requests with the same head commit but different targets share one result. This is
  a known limitation.
- A run copies the policy's enforcement mode, so later policy edits do not change its published conclusion.
- Claiming a run issues a random capability. The database stores only its digest. Heartbeat and completion require it
  together with the current generation.
- Runners upload evidence, never verdicts. The gateway evaluates it with the comparison's own policy and descriptor.
- An infrastructure error requeues a run twice at most, with jittered backoff, and then ends as `failed` and
  `inconclusive` with a reason. An assertion failure is never retried.
- Completion stores state, findings, the artifact row, usage and the outbox intent in one transaction. The evidence
  object is written first, and the worker removes objects that no row references.
- An outbox intent exists only when the comparison already has a `check_runs` row.
- A sample must equal what its own recorded attempts add up to. Evidence that contradicts itself is rejected.
- A policy cannot relax the correctness budget. Wrong answers never pass.
- A run is `current` when it is the latest attempt of its comparison and, for a pull request, of the comparison selected
  last. A pull request run that is not current keeps its verdict but reports no `check_conclusion`, because GitHub no
  longer shows it.

## Retention

Artifacts use the policy's retention (14 days by default). The worker deletes the object first and then sets
`deleted_at`. The row remains as the deletion receipt. Audit events are kept for 180 days.

Run summaries, findings and webhook receipts are kept for 90 days. The unit for runs is one comparison: a replay links to
its parent attempt, so earlier attempts are kept until the newest one has expired. A pull request's current comparison
outlives its older ones, because removing it first would make an older result current again. Receipts that prove an uninstall, or
that a revocation still in force refers to, are never pruned.

`delete-repository` revokes access, removes the evidence and then removes the rows. Its receipt has no foreign key to the
repository and must also be kept outside the database, because `replay-deletions` needs it after a restore. Audit events
stay for their 180 days but no longer name the repository.
