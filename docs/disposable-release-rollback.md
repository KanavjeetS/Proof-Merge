# Disposable release and rollback rehearsal

**Status: the helper-based CI rehearsal completed its runtime and cleanup checks, but receipt serialization failed. The receipt correction is unexecuted.** This is not a permanent staging environment, production rollout,
real provider integration, external holdout, strict same-runtime benchmark or evidence of production readiness by itself.
Existing controls stay advisory. The current public demo is a static snapshot, not the control-plane service.

## What the job exercises

[Workflow](../.github/workflows/rollback-drill.yml) and [driver](../tools/staging_rollback_drill.py) run only on the owned
public same-repository pull request from `codex/enterprise-evidence-hardening` to main, on the standard GitHub-hosted
Ubuntu runner, with contents:read, pinned checkout/setup actions, no persistent Git credentials or external provider
secrets, no image push or artifact storage, and a 40-minute timeout. Standard runners for public GitHub repositories
are [currently free](https://docs.github.com/en/billing/concepts/product-billing/github-actions). Do not use a laptop,
custom paid runner or production infrastructure for this job.

The baseline is immutable commit `45f3d6cad1cb2bc4f31378d117376e0e6f48afd7`, tree
`fd383ea88b03ab8214559cbe9972be80f0525d73`. The candidate is the exact PR head SHA, observed on the clean checkout.
The script refuses a non-ancestor baseline or changed Compose, migration or Docker contracts; this narrow rollback
rehearsal supports the unchanged migration head `0005_check_selection`, not arbitrary forward/backward migrations.

1. Build separate exact committed source archives into baseline and candidate local images; capture observed pinned
   PostgreSQL, Node and Python registry digests and local image IDs. Fixture runtime attaches only to internal
   IPv4-only networks, with no configured or actual host port bindings, no default IPv4 route or non-loopback IPv6.
   A trusted helper using the exact locally built candidate image is attached only to the internal edge bridge. It
   runs the HTTP client and proxy in the same namespace, binding TLS exclusively to helper loopback with an explicitly
   trusted local self-signed certificate. The proxy can reach only fixed API/ingress/gateway DNS names and ports via
   an exact method/path allowlist. The host transfers fixed bounded request JSON via docker exec stdin, never fixture
   credentials in argv or logs. The helper has a read-only root, non-root UID, dropped capabilities, no host mounts
   or Docker socket, and a private tmpfs for the temporary certificate/key and reviewed transport source. Check actual API/gateway readiness, worker health/metrics and served UI CSP.
   The test uses generated fixture credentials, separate synthetic tenants, authenticated API, CSRF and access
   checks, and a synthetic signed webhook, not actual OAuth or GitHub traffic.
2. Start baseline and complete a synthetic owned SQL regression through the actual gateway with a 1-to-21 reading.
   Verify advisory report, one artifact, exact canonical submitted size and digest, authenticated download body,
   idempotency and one terminal outbox intent. Drain old work and remove all old runtime service containers;
   preserve the database container and both named persistent volumes. Apply candidate migration head.
3. Candidate runs with exact new image, retained storage/DB, preserved reports and idempotency. Under controlled
   worker outage, age a synthetic run's first start and verify its live lease and overdue deadline immediately before
   submission. Require inconclusive failure, no accepted evidence, one terminal publication intent and stale duplicate
   rejection. Also exercise cancellation and a successful candidate-owned fixture.
4. Quiesce and switch to the exact old image without downgrading schema or deleting data. Verify replaced service
   IDs, unchanged DB and volume identity/mounts, advisory reports and preserved artifact bytes and idempotency.
   A new baseline synthetic run must succeed; exactly five terminal check intents exist and none are delivered.
   The older code has known deadline defects; rollback of executable images here does **not** authorize enforcement.
5. Cleanup first removes the project-labelled helper (including failed startup), then a finally block stops/removes
   the disposable Compose project even on helper removal errors. Verify no labelled helper, containers, volumes or
   networks remain. The job's runner is itself disposable on timeout.

The host verifier installs binary-only wheels with requirement hashes; the existing application Dockerfile uses
hash-checked Python requirements but is not binary-only, and the Dockerfile frontend tag is mutable. Build-time
registry/npm/PyPI access is not hermetic; captured image IDs and base pull digests are measured identities, not
full supply-chain attestation. Runtime assertions do not establish arbitrary-code containment or public CA/TLS.

## Acceptance and reading the receipt

Do not treat checked-in workflow configuration as execution. A passing exact head job must complete all checks and
cleanup before printing canonical JSON bytes as `ROLLBACK_DRILL_RECEIPT_CHUNK` log records. Each contains offset,
chunk and total byte length, base64 data, chunk SHA-256, and full SHA-256. The complete canonical receipt is bounded
at 32 KiB, chunk payloads at 750 bytes before base64, and encoded JSON records at 1,400 ASCII characters. All chunks
are validated before emission; the final success marker is emitted only after the complete digest and all chunks.
[Pure synthetic round-trip tests](../tests/test_staging_receipt.py) exercise the representative 345-label result shape,
exact 32 KiB boundary, larger receipt rejection, and serialization/output errors without premature success. Sort by offset, reject gaps or duplicates, verify chunk
sizes and hashes, join bytes and compare total length and full digest to `ROLLBACK_DRILL_SHA256`. Independently match
the receipt commit/tree and run/attempt IDs to the actual successful GitHub job, confirm every expected phase,
container/volume identity, artifact check and cleanup result. The check sequence is explicit in the driver.
The [first observed run](https://github.com/KanavjeetS/Proof-Merge/actions/runs/51977467371/job/160706020913)
verified pinned images, the baseline migration head and actual baseline API image, then failed closed at
`baseline api exact actual port binding`. Labelled cleanup checks passed. It did not execute any authenticated
fixture, upgrade or rollback and emitted no success receipt. The corrected version uses Compose's explicit
[`!reset` override](https://docs.docker.com/reference/compose-file/merge/#reset-value) of host port mappings,
not changes to the committed production Compose file or relaxed internal-network guards.

The [second observed run](https://github.com/KanavjeetS/Proof-Merge/actions/runs/51978708042/job/160709957669)
logged 345 `ok` lines (13,864 bytes in the compact JSON log-label list alone). The real disposable runtime
completed baseline, upgrade and rollback; exact persistence/isolation and TLS checks, three normal artifacts with
authenticated canonical download comparison, live-lease overdue rejection, cancellation, five final outbox intents
with zero deliveries, and all four cleanup checks passed. But the final serialized receipt exceeded the previous
16 KiB bound, so the job **failed** at `bounded evidence receipt` and no reconstructable receipt or full digest was
emitted. Logged runtime checks are useful partial observations, not a passing complete receipt-bound rehearsal.
The new bounded serializer retains all labels without loss and raises the complete receipt limit to 32 KiB, without
changing the runtime/security checks or individual chunk size. A new successful exact-head job and independently
reconstructed receipt are still required.

No public hostname, production credentials, real providers, persistent service or production alias is changed. The
existing strict hosted fixture, separate restore and guest containment gates are not replaced. A truly independent
holdout, a field pilot and a separately controlled persistent staging deployment/rollback with real trusted TLS,
provider integration and protected backups remain independent requirements. See the
[release roadmap](release-readiness-roadmap.md) and [verification scope](evidence-hardening-verification.md).
