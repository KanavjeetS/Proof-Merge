# Develop ProofMerge

## Layout

| Path | Contents |
| --- | --- |
| `packages/core` | Contracts, comparison and verdicts. No network, database or SDK imports |
| `packages/adapters` | SQL, model and HTTP normalization |
| `packages/cli` | The `proofmerge` command |
| `evals/lab` | The bundled synthetic workload |
| `evals/workloads` | The reference workload and its three revisions |
| `evals/scoring`, `evals/registry` | Benchmark registry and scorer. See [evaluation.md](evaluation.md) |
| `services/runner` | Revision pinning, source export, Docker guests, hosted runner |
| `services/api` | Webhook ingress, browser API, runner gateway |
| `services/worker` | Pull request intake, check publication, maintenance |
| `services/admin` | Operator commands |
| `apps/web` | Dashboard. Its client is generated from `openapi.json` |
| `infra` | Migrations, Compose deployment, runner unit, [operations guide](../infra/README.md) |

Verdicts are computed only in `packages/core`. The dashboard, the worker and the runner display or carry them.

## Check a change

```text
python -m venv .venv
.venv/bin/pip install -e ".[control,dev]"
.venv/bin/python -m unittest discover -s tests
.venv/bin/ruff check .
.venv/bin/mypy
```

Tests that need PostgreSQL or Docker are skipped until you point them at one.

| Checks | Command |
| --- | --- |
| Every module in parallel, with a database each | `python tools/dev_db.py start`, set `PROOFMERGE_TEST_ADMIN_URL` to the URL it prints, then `python tools/run_tests.py` |
| Some modules | `python tools/run_tests.py receipts leases` |
| Real guests | `PROOFMERGE_TEST_DOCKER=1 python -m unittest tests.test_guests` |
| The dashboard, in `apps/web` | `npm ci`, then `npm run check:api`, `lint`, `typecheck`, `test`, `build`, `e2e` |
| The whole deployment | `python tools/deployment_smoke.py` |
| Restore and load drills | `python tools/drills/restore.py` and `python tools/drills/load.py --output FILE` |

`python tools/demo_server.py` serves the real API and the built dashboard with synthetic data. It needs the same
database URL.

## Change a contract

- **API.** Edit `services/api/schemas.py`, run `python -m services.api.openapi`, then `npm run generate` in `apps/web`.
  CI fails when either file is stale.
- **Database.** Add a migration and never edit a released one. Grant each role only the columns it needs, and extend
  `tests/test_migrations.py`.
- **Evidence, policy or workload.** Change `packages/core` first, with tests for missing and malformed input. Record why
  in `docs/decisions`.
- **The lab.** A changed fixture needs a new benchmark version. See [evaluation.md](evaluation.md).
- **The guest image.** Edit `services/runner/image/requirements.lock`. The image rebuilds itself when its inputs change,
  and older runs then need the older image to replay.
