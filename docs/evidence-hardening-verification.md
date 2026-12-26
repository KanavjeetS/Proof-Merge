# Evidence hardening: verification scope

The candidate changes benchmark admission and safe runner defaults. They do **not** establish an independent holdout, prove VM isolation, or promote the project to production. Existing production controls should stay advisory.

| Check | Evidence on the development machine |
| --- | --- |
| Python suite | CPython 3.12.16 with the pinned control/dev dependencies; real disposable PostgreSQL 16.2 on authenticated loopback; 37/37 test modules, 318 tests discovered, 309 passed, 9 Docker-only skipped. The revision compare/score and terminal tests run actual Git, artifact storage and scorer with a scripted guest; they are not Docker tests. |
| Quality and client | Ruff clean, mypy clean across 78 source files. Locked frontend dependencies; generated API-client consistency, ESLint, 20 unit tests and the production TypeScript/Vite build passed. |
| Installed package | Clean wheel in a temporary environment. Outside the checkout, a clean case passed; the regressed case and its replay both measured 1 vs 21 SQL reads and exited 1; JSON/Markdown export retained provenance. The installed scorer found its registry and correctly returned 1, not success. |
| Empirical benchmark | Ten development cases, two runs, five seeded detections and zero alarms among five clean variants. Three distinct eligible clean families; zero independent external holdout cases. This cannot satisfy the 100-control gate. |
| Not established locally | Actual Docker-backed execution/cleanup, VM-grade isolation, a remote deployment, and browser E2E. The local machine had no Docker; the locked Playwright Chromium download was unavailable and the system wrapper lacked its browser executable. Check the branch's actual CI before merging. |

## Reproduce

Run from the repository root after installing the pinned extras. Use **only a disposable PostgreSQL server**: the integration harness creates and deletes its own test databases.

```sh
python -m pip install '.[control,dev]'
ruff check .
mypy
PROOFMERGE_TEST_ADMIN_URL="<disposable-admin-URL>" python tools/run_tests.py
cd apps/web && npm ci --ignore-scripts --no-audit --no-fund
npm run check:api && npm run lint && npm test && npm run build
```

From an empty temporary directory with the package installed:

```sh
proofmerge doctor
proofmerge compare --demo --case orders-empty
proofmerge compare --demo --case orders-20     # expect 1; copy the printed run UUID
proofmerge replay RUN_UUID --case orders-20    # expect 1 again
proofmerge export RUN_UUID --format markdown
python -m evals.scoring.lab                    # expect 1 (advisory), never 0
```

The pull-request workflow covers the actual Docker guests on Linux: seeded regressions and causal controls, work after a response, dropped connections, equivalent changes, containment, failed startup, supplemental SQLite telemetry, cancellation/cleanup with a terminal receipt, and expired-guest sweeping. It also runs the PostgreSQL restore drill, deployed-container smoke and Playwright browser tests. A workflow definition is not a successful run; obtain results on this exact candidate before promotion.

**Rollback:** revert the feature commits through review. No production migrations or settings were changed by this work. Do not relabel legacy evidence as a strict holdout. To undo a trusted-container opt-in, remove it from the runner configuration and restart the runner.

## Follow-up: external intake and exact replay verification

A second development wave adds the label-blind intake/preflight, frozen source licence evidence, linked replay admission and duplicate revision-pair collapse described in [external-benchmark-intake.md](external-benchmark-intake.md). A real disposable PostgreSQL 16.2 instance on authenticated loopback was used for the combined test run: **38/38 modules, 328 tests discovered, 319 passing, 9 Docker-only skipped**. New tests cover real Git object export, preflight without a Docker command or label file, runtime drift denial before guest launch, exact replay lineage, failed/cancelled terminal receipts, and defect receipt Markdown export using scripted guests. These are not actual Docker tests. Ruff and mypy (80 source files) passed.

A rebuilt wheel installed outside the checkout again passed the clean case and observed the bundled SQL defect from 1 to 21 reads on both original and replay; both correctly exited 1. Recipe SHA-256 remained `7adc565e79febcf40a33460d9e90652ee3f254a61eb2378715bc6f4269f4894e`; the updated measurement comparison SHA-256 was `4876ee3a4cee07a129bac4c4a4ed6b681896cea0ae15660279add2a540fd3613`. The synthetic scorer reported five replayed claims, zero alarms among five clean variants, and only three eligible synthetic clean families. It correctly denied enforcement.

Upstream scouting pinned four public revision pairs and two exact licence-file hashes through the GitHub file API. None has a verified compatible runtime or external measurement. No new independent holdout controls are credited. A disposable guest VM boundary, independent holdout curation, measured field pilot, and actual hosted staging/live checks remain open.

## Follow-up: receipt binding and patch lineage

The third development wave closes two further review findings: a supported holdout requires the manifest-bound admission receipt, generated after verifying actual pinned licence bytes and recomputed by the scorer from the frozen registry; patch verification and its replay descendants are explicitly excluded from benchmark credit. Legacy patch links remain exportable and are inferred only from matching pinned verification metadata. The new tests exercise missing/changed admission, registry drift, re-hashed tampering, pinned licence mismatch before guest launch, ordinary CLI replay of an admitted run, real Git patch verification and replay of a patch using scripted guest observations. These are not independent external tests or actual Docker executions.

Final full verification against disposable PostgreSQL 16.2 on authenticated loopback: **38/38 modules, 332 tests discovered, 323 passing, 9 local Docker-only skipped**. Ruff clean; mypy clean across 81 source files. The rebuilt wheel outside the checkout again passed the clean case, detected 1 to 21 SQL reads, and reproduced it through an explicit `replay` parent link; the defect and replay both exited 1. The fixture digest remained `7adc565e79febcf40a33460d9e90652ee3f254a61eb2378715bc6f4269f4894e`; the updated comparison digest was `91ed36e94679459ae9ccffa85d946c58790e8502aac0e9a80d3b2ab49a6a2a40`. The synthetic scorer found 5/5 reproduced claims, zero alarms among five clean variants, only three eligible synthetic clean families, and correctly denied enforcement. No external holdout credit or VM attestation is claimed.

See [release-readiness-roadmap.md](release-readiness-roadmap.md) for independently measurable external gates. The final feature tree requires its own hosted CI and staging review before promotion.

## Follow-up: independent hosted job topology for owned fixtures

The fourth wave adds the bounded [owned fixture VM verification](hosted-fixture-verification.md) workflow: six separate standard GitHub-hosted Linux jobs and a fresh aggregation job, pinned revisions, immutable per-job image identity, network-isolated trusted guest fixtures, bounded JSON receipts, and fail-closed provenance and measurement reconciliation. The workflow uses no production credentials, paid runners, artifact uploads or external source execution. The new local tests use scripted guests and simulated host identity solely to exercise receipt and aggregation invariants; they do not demonstrate actual host separation or reproducible Docker builds.

Final local verification against a fresh disposable PostgreSQL 16.2 server using authenticated loopback: **39/39 modules, 338 tests discovered, 329 passing, 9 Docker-only skipped**. Ruff, project mypy and direct hosted-tool mypy passed. Both workflow YAML definitions parsed locally and structural constraints were checked; actual GitHub execution and exact image identity across all arms remain unverified until the workflow completes. No independent external benchmark or platform-signed VM attestation is claimed.


### Hosted image identity follow-up

Run 51944785837 passed its six individual owned-fixture arms, but their independently built application IDs differed. The failed aggregate does not demonstrate a valid paired comparison. The hosted-only replacement builds a normalized, hash-locked wheel overlay, appends it to verified base layers, and locally loads a deterministic OCI/Docker-compatible archive. It still requires the six **actual daemon-inspected** image IDs to match. No registry, paid runner, artifact storage, credential, or live deployment is needed. Local archive/identity tests are not a substitute for a new green hosted aggregation or independent holdout.


### Measured images and kernel divergence

[Standard CI](https://github.com/KanavjeetS/Proof-Merge/actions/runs/51954678037) passed on PR #5 head `784db512`. [Six hosted arms](https://github.com/KanavjeetS/Proof-Merge/actions/runs/51954678098) returned identical app/database image IDs and the prescribed counts. The [strict aggregate](https://github.com/KanavjeetS/Proof-Merge/actions/runs/51954678098/job/160634511226) failed correctly because one arm used the AWS kernel rather than the Azure kernel. See [the exact identities, six-receipt offline reconciliation and scope](hosted-fixture-verification.md#observed-run-not-an-acceptance-benchmark). Subsequent code preserves the strict failure and separately reports count portability; this is not hosted verification of the new code, external acceptance, a production rollout, or a score increase.

## Follow-up: known external SQLAdmin development case

A separate, isolated development experiment reproduced the externally authored [SQLAdmin #1173 query-growth fix](external-sqladmin-development-case/README.md). The original upstream query-growth assertion failed at the expected line on the buggy revision and passed on the fixed revision; supplemental SQLite DBAPI trace counts and corresponding response hashes were measured and retained. Four disposable provider sessions were stopped and verified, including receipt-recovery runs following truncated output. This is one known, publicly labeled development family, not a Proof-Merge detector score or blinded holdout; the trace runs inside the guest process and is not authoritative external telemetry or cryptographic VM attestation. No production deployment or release threshold is established by these results.
