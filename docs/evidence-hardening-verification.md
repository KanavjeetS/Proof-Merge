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
