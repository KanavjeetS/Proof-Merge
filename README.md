# ProofMerge

ProofMerge is a local-first verifier for Python API changes. It compares paired workloads and produces evidence a reviewer can reproduce when SQL work or inference attempts increase.

## Run the bundled lab

Use Python 3.11. The lab runs synthetic HTTP workloads on loopback with fresh SQLite databases and simulated model responses.

```text
python -m pip install .
proofmerge doctor
proofmerge init
proofmerge compare --demo --case orders-20
```

The deliberate regression produces exit code `1` and reports 1 → 21 SELECTs. The independent oracle verifies the same amounts and order. Copy the run UUID from the first output line to replay or export its evidence.

```text
proofmerge replay RUN_UUID --case orders-20
proofmerge export RUN_UUID --format markdown
proofmerge export RUN_UUID --format json
proofmerge export RUN_UUID --format pytest --case orders-20
```

The generated pytest case fails on the bundled regression. Run all scenarios with `proofmerge compare --demo` or reproduce simulated duplicate inference calls with `--case support-duplicate`. The `support-timeout` fixture checks the expected response to a simulated provider timeout and records the attempted call with unknown billing. A timeout that prevents the verifier from measuring a required observation yields incomplete evidence.

Reports default to `.proofmerge/runs`. To use a different directory, pass `--runs-dir PATH` before the subcommand for compare, replay and export. Substitute your path for `<RUNS_DIR>` when copying a replay command from a custom store. Exit codes `0`, `1`, `2`, `3` and `4` represent pass, reproduced violation, incomplete evidence, configuration or infrastructure error, and cancellation.

Run the implementation checks with `python -m unittest discover -s tests`. The Git revision execution milestone requires the disposable Linux runner and its verification gates. See the [GitHub Actions security guidance](https://docs.github.com/en/actions/reference/security/secure-use) for the workflow trust boundary.

## Revision and control-plane foundations

`proofmerge pin --repo PATH --base FULL_SHA --head FULL_SHA` reads commit, tree and merge-base IDs from a complete local repository with a recent Git. It checks metadata without changing the checkout. The revision execution and intervention gates are tracked in [plan.md](plan.md).

The [database setup](infra/migrations/README.md) covers the PostgreSQL migration, role setup and disposable verification. For an enrolled test GitHub App, install the control-plane extra with `python -m pip install ".[control]"`. Set `PROOFMERGE_WEBHOOK_DATABASE_URL` to the PostgreSQL login granted the webhook role and inject `PROOFMERGE_GITHUB_WEBHOOK_SECRET` from the installation's secret store. Start ingress with `uvicorn services.api.app:create_app --factory`. The ingress route is `POST /v1/github/events`. It records verified deliveries for registered installations for later processing.

## Project references

The [delivery plan](plan.md) tracks the offline lab, isolated revision runner, control plane, GitHub checks, dashboard, pilot, and production release gates. See [AGENTS.md](AGENTS.md) for contributor and agent instructions.

- [Product requirements](ProofMerge-PRD.md)
- [System design](ProofMerge-Architecture.md)
- [Evaluation protocol](ProofMerge-Evaluations.md)
