# ProofMerge

ProofMerge shows whether a change to a Python API does more work than before. It sends the same requests to the old and
the new revision, checks that the answers are still right, and counts SQL reads and model calls outside the application.
When the count grows past your budget, you get the request, the first statement that differs and a command to reproduce it.

```text
fail 3f1c…
orders-20 sql.select.count: 1 -> 21
```

It answers with one of three verdicts. `pass` needs complete evidence from three fresh pairs. `fail` needs the same
violation in all three. Everything else is `inconclusive`, with the reason.

## Try it

You need Python 3.11. The bundled lab needs no account, database, Docker or network.

```text
python -m pip install .
proofmerge compare --demo --case orders-20
```

This runs a deliberate N+1 regression on synthetic data, so it exits with 1. Take the run ID from the first line to
reproduce or share it.

```text
proofmerge replay RUN_ID --case orders-20
proofmerge export RUN_ID --format markdown
proofmerge export RUN_ID --format pytest --case orders-20
```

`proofmerge compare --demo` runs every scenario, including duplicated model calls. Those are simulated: ProofMerge never
calls a provider or spends money by default.

## Compare your own revisions

You need Docker 28 or newer with Linux containers, a complete local clone and [a workload](docs/workloads.md).

```text
proofmerge compare --repo PATH --base FULL_SHA --head FULL_SHA --workload DIR
```

Each measurement starts new containers for the application and its database, with no internet access, and removes them
afterwards. Your checkout is never touched.

```text
proofmerge replay RUN_ID --case orders-20 --repo PATH --workload DIR
proofmerge compare ... --intervention KEY
proofmerge verify-patch RUN_ID --head FIXED_SHA --repo PATH --workload DIR
```

The second command tests a suspected cause, and the third checks a fix against the original base on every case.

> [!WARNING]
> Docker containers share a kernel with your machine. Compare only revisions you would be willing to run yourself.

The optional [static uv.lock intake checker](tools/uv_static/README.md) validates a deliberately narrow profile and
wheel-byte metadata without running candidate code. It is **not** integrated with the runner or normal admission,
does not replace runtime isolation, and has no external benchmark acceptance yet. The existing workload path is unchanged.

| Exit code | Meaning |
| --- | --- |
| 0 | Pass |
| 1 | Reproduced violation |
| 2 | Inconclusive evidence |
| 3 | Configuration or infrastructure error |
| 4 | Cancelled |

Reports go to `.proofmerge/runs`, or to the directory you pass before the subcommand with `--runs-dir`. They hold counts,
fingerprints and operation names, but no SQL values, prompts, headers or response bodies.

## Run it for a team

The control plane receives pull requests from a GitHub App, hands runs to your runners, publishes checks and serves a
dashboard. Checks are advisory until a repository owner turns on enforcement. See the
[operations guide](infra/README.md), and read the [threat model](docs/threat-model.md) before you connect a repository.

## Status

This is a release candidate, not an independently validated, hosted control-plane deployment. It has not been scored on an
independent benchmark, so keep checks advisory. The [delivery plan](plan.md) lists what is verified and what is open.
The [disposable release/rollback rehearsal](docs/disposable-release-rollback.md) is a CI experiment, not a production rollout.

## More

- [Submission and reviewer guide](docs/submission.md)
- [Write a workload](docs/workloads.md)
- [Develop ProofMerge](docs/development.md)
- [Evaluate it](docs/evaluation.md)
- [How Codex was used](docs/codex-evidence.md)
- [Product requirements](ProofMerge-PRD.md), [architecture](ProofMerge-Architecture.md) and
  [evaluation protocol](ProofMerge-Evaluations.md)
