# Owned-fixture verification on separate standard hosted jobs

This is a developer verification path, not an independent external benchmark, production deployment, or general isolation service. The new `Owned fixture VM verification` workflow is gated to same-repository pull requests from `codex/enterprise-evidence-hardening` in the **public** `KanavjeetS/Proof-Merge` repository. Forks, private repositories and other branches skip the workflow. The reusable one-arm job repeats these checks and also checks the exact PR head commit. No workflow uses `pull_request_target`, a personal token, OIDC, secrets inheritance, a production environment or a specialized/larger runner.

## Why six jobs

[GitHub documents](https://docs.github.com/en/actions/how-tos/manage-runners/github-hosted-runners/use-github-hosted-runners) that a standard hosted Linux runner receives a fresh VM per job. The workflow calls the same restricted reusable workflow six times, one base/head arm per pair, plus a seventh standard-hosted aggregation job. Each arm starts and destroys the normal contained Docker verifier, app and PostgreSQL guests and runs only the owned synthetic reference workload. The app source contains the existing containment probe for denied public/metadata/host egress, an unwritable root, an unprivileged identity and denied database privilege escalation. Known fixture inference traffic remains confined to the local scripted gateway; no provider API key or actual model call is needed.

The branch is deliberately not a generic arbitrary Git runner. The workflow creates deterministic Git commits locally from only the tracked reference revisions and existing probe; the exact reviewed checkout determines the source. Each worker includes a digest of its Linux boot identifier (not the raw identifier). The aggregate requires all six boots and its own boot to be distinct. Workflow topology and boot hashes support job-level isolation evidence; they are not signed host or guest-VM attestation, and an untrusted job writer could fabricate unsigned receipts. The app still runs inside a Docker container. A separate reviewed microVM or equivalent boundary remains necessary before executing unknown/untrusted source.

## Immutable runtime and evidence

Each job checks the exact Git commit/tree. The first six-arm workflow (51944785837) produced six different app IDs despite a pinned base and timestamp-normalized BuildKit output; its aggregate correctly failed. The hosted-only recipe now builds an owned overlay from locked binary wheels (no source build hooks), fixed bytecode paths and hash seed, and a sorted numeric-owner, epoch-timestamped tar. The hosted fixture resolves the one Linux/amd64 manifest from the committed Python index through [Buildx raw registry inspection](https://docs.docker.com/reference/cli/docker/buildx/imagetools/inspect/#raw), verifies both exact documents against their pinned SHA-256 identities, and uses only that child digest for pull, save and build. Ordinary local inspect must report Linux/amd64 and the verified config or child-manifest ID. Saved config bytes and all base layers are checked against their content digests before image assembly. A missing, ambiguous or mismatched identity fails closed. This avoids the [API 1.49-only platform option for image inspect](https://docs.docker.com/reference/cli/docker/image/inspect/); it is not available on Docker 28.0 (API 1.48). It appends those actual layer bytes to the unchanged digest-pinned Linux/amd64 Python image, builds a deterministic Docker config, and loads the full image into the local daemon. No image is pushed or shared. The loaded daemon-inspected image ID must match the exact assembled config, manifest, or index identity (classic Docker and containerd stores expose different identity types); all six independently observed IDs must still match. Each arm logs base, overlay and loaded identities separately to localize any future mismatch. The ordinary Docker runner is unchanged. The six measuring jobs in run #3 actually matched both image IDs; that is narrower than an exact hosted runtime match. See [Docker image save](https://docs.docker.com/reference/cli/docker/image/save/), [Docker image load](https://docs.docker.com/reference/cli/docker/image/load/) and [OCI config and DiffIDs](https://github.com/opencontainers/image-spec/blob/main/config.md).

The runner reuses the normal `Prepared` source/fixture/policy binding and `Supervisor.one_arm`. Each worker must report one complete arm, authoritative telemetry, the known scripted model operation, the correct oracle and provenance, and empty labelled guest survivors after cleanup. Before emitting a receipt it validates an allowlisted set of SQL operation labels and model names against the ordinary evidence contract; raw prompts, SQL literals, source archives and application payloads are not exported. Its unsigned receipt contains the manifest, normalized raw attempts/counts, actual database image ID and Docker version, workflow identity, containment probe digest and a canonical SHA-256 envelope. The aggregate reconstructs the expected Git fixture sources and manifest from its own exact checkout, and rejects missing, wrong-parent, reordered/duplicate, re-hashed inconsistent, different-runtime or unexpected telemetry receipts. It rebuilds standard evidence and recomputes the verdict via the core evaluator, requiring every pair to show:

| Owned synthetic case | Base | Head | Correct behavior |
| --- | ---: | ---: | --- |
| Orders, 20 rows | 1 SQL read | 21 SQL reads | Flag the deterministic regression |
| Empty page | 1 SQL read | 1 SQL read | Preserve clean control |
| Support classification | 1 scripted model attempt | 2 scripted model attempts | Flag duplicate local model work |
| HTTP oracle (each case) | 0 failures | 0 failures | All eighteen requests match the expected responses |

The aggregate first reconciles all six measuring receipts, including raw attempts, all per-pair counts, source and cleanup, distinct measuring and aggregation boots, both image IDs, and matching runner image, Python and Docker versions. Only then does it write a count-portability summary with each kernel and every assigned pair/side. The strict gate separately requires a single kernel across all six arms. On mixed kernels the summary survives, but the job exits nonzero and does not issue the strict comparison card. Any other missing or inconsistent requirement produces neither result. On strict success, logs additionally include the six receipt digests and full measurement report. Each bounded receipt is visible in its own job log for reconstruction. There is no latency comparison across different hosts, no external holdout credit, no real use-cost claim, and no production gate is enabled by this synthetic verification.

## Observed run, not an acceptance benchmark

On [draft PR #5](https://github.com/KanavjeetS/Proof-Merge/pull/5) head `784db5123f64ddb07f5ffa9fd9a0b219e759598a`, [standard CI](https://github.com/KanavjeetS/Proof-Merge/actions/runs/51954678037) passed all six jobs. The [owned hosted run](https://github.com/KanavjeetS/Proof-Merge/actions/runs/51954678098) passed six measuring jobs but its [strict aggregate](https://github.com/KanavjeetS/Proof-Merge/actions/runs/51954678098/job/160634511226) **failed**. All six independently inspected app IDs were `sha256:0beb3f7e4c0e89cb5ea2c7646a4e9b9193bac4765621c39caef67668a11fa7bf`; PostgreSQL IDs were `sha256:108b27c919e6e7bc124350fb265deea9adac58e118eade428c6d1ad44b90debe`. All used runner image `20261129.29.1`, Python `3.11.18` and Docker `28.0.4`. Pair 1 head used `7.0.0-1018-aws`; the other five arms used `7.0.0-1020-azure`.

A subsequent **offline read-only reconciliation** parsed the six original envelopes from that aggregate log without changing their payloads, regenerating measurements or asserting a local process was a hosted job. All six receipt digests, distinct measuring boots, reconstructed manifest, allowlisted telemetry, all 18 response oracles and the fixed per-pair counts above checked out. Comparison SHA-256: `8adf9f052535fc39cfef405b1d32695113d8b28c1a547c3fec41e6631f956757`; evidence SHA-256: `dab74c4de56c954376a72a6da62a025c10efea1918f296bf69fbf25689a3550b`. This is **portability of the assigned count observations only**. The AWS stratum has no base arm: do not interpret it as a matched cross-kernel experiment. The offline check did not independently measure the historical aggregator's boot, and does not change the original workflow's failure. A strict same-runtime hosted run, an independent external holdout, and independently attested isolation all remain unproven.

## Cost and permissions

[GitHub's billing documentation](https://docs.github.com/en/billing/concepts/product-billing/github-actions) distinguishes free standard public-repository runners from billed larger/private runners, and workflow logs/summaries from billed artifact storage. Both workflow definitions require a public owned repository and the standard `ubuntu-24.04` hosted runner. There are exactly six arm jobs (12-minute timeout each) and one aggregation job (5-minute timeout), with cancel-in-progress concurrency. Each receipt is capped at **24 KiB** of canonical JSON and is transported only through bounded job outputs/logs; no artifact uploads, Docker image archives, storage caches, registry pushes, custom runner images, paid providers or deployment are used. Checkout tokens are read-only and are not persisted. This path has no metered-resource request under the documented standard public-repository scope; if the repository ceases to be public the jobs skip.

## Verification and rollout

Local verification exercises real Git fixture creation, receipt reconciliation and tamper/failure cases with a scripted guest, and structurally parses both YAML workflows. The local development environment has no Docker and cannot verify the actual BuildKit exporter, guest probe, independent Linux boots or remote jobs. Future candidate trees need their own hosted checks. Rerun the entire workflow (not only failed jobs) if necessary; mixed workflow attempt IDs are rejected even if all counts match. Record the exact workflow URL, checked-out commit, matching runner image ID, six actual receipt digests, cleanup/probe result and comparison digest. Do not count a skipped or partially successful workflow as an exact hosted comparison; do not rerun just to select favorable kernels.

Rollback is a normal reviewed revert of the feature changes. No default-branch or production configuration should be modified by this workflow.

## Supplementary owned-lab microVM replay (2026-12-26)

[Standard CI](https://github.com/KanavjeetS/Proof-Merge/actions/runs/51961358391) passed all six jobs on PR #5 head `8e5def563281fe42cb155db02e4f28e4248761fb`, tree `e2cdfc1267571879e8d43b03a472f010b3142b94`. On the [separate owned hosted run](https://github.com/KanavjeetS/Proof-Merge/actions/runs/51961358409), all six measuring jobs succeeded, but the [aggregate](https://github.com/KanavjeetS/Proof-Merge/actions/runs/51961358409/job/160655396840) failed with `Fixture arms used different hosted runtime versions (kernel); strict comparison rejected`. The six measuring boots were distinct. The app/database image IDs remained the same as the historical run above; kernels were `7.0.0-1020-azure` and `7.0.0-1018-aws`. Each of the three assigned pairs returned three successful HTTP oracles per side, orders SQL reads 1→21, empty-page SQL reads 1→1, and scripted model attempts 1→2. These observed counts agree, but the count-only summary file was not directly inspected, there is no matched cross-kernel comparison, and the strict gate remains failed.

A separate experiment replayed only the repository-owned synthetic lab in two fresh [Vercel Sandbox Firecracker microVMs](https://vercel.com/docs/sandbox). The experiments used the same digest-pinned managed image, matching **observed** kernel `6.18.67`, CPython `3.14.4`, and SQLite `3.46.1`, with separate boot digests. The provider reported deny-all network policy, zero exposed routes, nonpersistent storage and both sessions stopped on request. The runtime limit was 180 seconds per VM, with a 60-second command limit and 45-second test subprocess limit. Neither session had application credentials, production mounts, model API calls, or an external-code workload. The two recorded active-CPU times totalled 5,196 ms. This is a bounded test with the existing Hobby project, not a cost or isolation guarantee for future runs.

The exact [machine-readable receipts](vercel-owned-lab-replay-2026-12-26.json) contain the 20-file source manifest, deterministic source archive digest, pinned image reference, verbatim runner source and its digest, canonical result payloads/digests, provider session and command identifiers, exit results, and lifecycle/usage observations. The only exported lab result is a digest of normalized observations. No raw output, raw boot identifiers, credentials, project or team identifiers, or environment dumps are included. Provider identifiers are audit references, not access tokens. Receipt hashes cover canonical JSON payloads; these are not provider-signed attestations.

Each VM ran six unit tests successfully, including ten synthetic HTTP cases with three base/head pairs per case (60 HTTP observations). A separate replay of those same owned cases on each VM returned the same canonical observation digest as the original local run:

`58c561312a04f11b26db09d9d356607b9c0496bc0feec9e46d7deafe7f985f91`

This demonstrates reproducibility of this **owned SQLite/HTTP synthetic lab** on two separately booted, observed-matching managed runtimes. It is not a new independent dataset, an external benchmark, a live inference/latency or billed-usage test, a six-arm PostgreSQL/pg_stat_statements replay, or an evaluated arbitrary-code containment boundary. The managed image did not contain a Docker daemon or PostgreSQL in the preceding probe. No strict PostgreSQL hosted comparison was issued. Neither the strict gate nor the release-readiness criteria have been relaxed; no claim of production verification, score increase or external holdout credit follows from these runs.

### Reproduction

Run from a clean checkout containing the pinned source tree. The following only reads Git objects and produces a local archive; it does not authenticate, create a VM or contact a provider. It validates the allowlist and file bytes against the receipt manifest and, with the same compressor implementation as the original producer (CPython 3.12.16, zlib 1.4), checks the original archive digest.

```python
import gzip
import hashlib
import io
import json
import pathlib
import subprocess
import tarfile

record = json.loads(pathlib.Path(
    "docs/vercel-owned-lab-replay-2026-12-26.json"
).read_text())
tree = record["source_tree"]
sha = lambda data: hashlib.sha256(data).hexdigest()
canon = lambda value: json.dumps(
    value, sort_keys=True, separators=(",", ":")
).encode()
paths = subprocess.check_output([
    "git", "ls-tree", "-r", "--name-only", tree,
    "packages/adapters", "packages/core", "evals/lab",
    "tests/__init__.py", "tests/test_lab.py",
], text=True).splitlines()
assert sorted(paths) == sorted(record["source_manifest"])
tar_buffer = io.BytesIO()
with tarfile.open(fileobj=tar_buffer, mode="w") as tar:
    for path in sorted(paths):
        data = subprocess.check_output(["git", "show", f"{tree}:{path}"])
        assert sha(data) == record["source_manifest"][path]
        entry = tarfile.TarInfo(path)
        entry.size, entry.mode, entry.mtime = len(data), 0o644, 0
        tar.addfile(entry, io.BytesIO(data))
archive_buffer = io.BytesIO()
with gzip.GzipFile(fileobj=archive_buffer, mode="wb",
                   compresslevel=9, mtime=0) as gz:
    gz.write(tar_buffer.getvalue())
archive = archive_buffer.getvalue()
assert sha(canon(record["source_manifest"])) == record["manifest_sha256"]
assert sha(archive) == record["archive_sha256"]
assert sha(record["runner_source"].encode()) == record["runner_sha256"]
for run in record["runs"]:
    assert sha(canon(run["receipt"])) == run["receipt_hash"]
# Keep the archive outside the source tree.
pathlib.Path("owned-lab-source.tar.gz").write_bytes(archive)
```

For a new provider run, first independently verify plan/quota and [image pinning](https://vercel.com/docs/sandbox/concepts/images); provisioning must be separately authorized. Create two fresh nonpersistent sandboxes, each with the exact recorded image, architecture, region, vCPUs, memory and timeout, deny-all egress, no routes, no mounts and no injected credentials. Before executing any source, verify archive SHA-256 outside and inside the sandbox. Transfer only that owned source bundle; inspect the archive member names and reject anything other than the exact listed regular files, then extract in a new empty directory. Execute `python3 -B -c <runner_source> <canonical source_manifest JSON>` from that directory with a 60-second deadline. The inline runner checks all extracted files before import or execution, then runs the owned lab, hashes normalized observations and emits a receipt. Do not use the historical receipt as proof of a new execution. Independently observe and record fresh boot digests, matching measured runtime, result digests/exit and provider stop state; stop both VMs in a finally/cleanup path even if an assertion or command fails. Compare the observation digest rather than the test log hash, since test timing varies. Any runtime drift or incomplete run must be reported as such, without generating synthetic provider or GitHub identities.
