# ProofMerge reviewer guide

ProofMerge addresses regressions that ordinary assertion-based API tests miss. The same response can now require one
query per row or an additional model call. ProofMerge holds the request and response oracle steady, measures the work
for each revision, and records an executable replay when it crosses an approved budget.

## Runnable result

Clone the public repository at the submission branch and use Python 3.11 in a virtual environment. The bundled lab
needs no GitHub App, Docker, PostgreSQL, model credentials or paid service.

```text
git clone --branch codex/submission-candidate https://github.com/KanavjeetS/Proof-Merge.git
cd Proof-Merge
python -m venv .venv
```

Activate the environment with `source .venv/bin/activate` on Linux or macOS, or `.\.venv\Scripts\Activate.ps1` in PowerShell.

```text
python -m pip install .
proofmerge doctor
proofmerge compare --demo --case orders-empty
proofmerge compare --demo --case orders-20
proofmerge compare --demo --case support-duplicate
```

The first comparison passes. Orders at size 20 should report 1 → 21 SELECTs and exit 1. The support case should report
1 → 2 simulated inference attempts and exit 1. Use the orders run UUID from the first line to replay and export.

```text
proofmerge replay RUN_ID --case orders-20
proofmerge export RUN_ID --format markdown
proofmerge export RUN_ID --format pytest --case orders-20
python -m evals.scoring.lab
```

The synthetic benchmark runs ten cases twice. Repeats do not increase the sample count. It found five seeded faults
with zero flags on five clean cases. The enforcement gate remains unmet with three independent clean controls and 100
required. The benchmark exits 1 for that gate. See the [evaluation protocol](evaluation.md).

## Judging evidence

| Criterion | Where to inspect |
| --- | --- |
| Lifecycle coverage and depth (30) | [Requirements](../ProofMerge-PRD.md), [phase gates and traceability](../plan.md), [system design](../ProofMerge-Architecture.md), [evaluation](evaluation.md) and [operations](../infra/README.md) |
| Codex capability use and fit (25) | [Codex Evidence Pack](codex-evidence.md), [AGENTS.md](../AGENTS.md), and [offline lab PR](https://github.com/KanavjeetS/Proof-Merge/pull/1) |
| Model and reasoning-effort discipline (20) | The model, effort, and task assignments in the [Codex Evidence Pack](codex-evidence.md), including its scope limits |
| Working result and engineering craft (15) | The runnable checks above, [CI workflow](../.github/workflows/ci.yml), [development commands](development.md), and [threat model](threat-model.md) |
| Problem worth solving and originality | The [problem and acceptance story](../ProofMerge-PRD.md) and the [paired workload and intervention contracts](workloads.md) |

For revision comparisons, use Docker 28 or newer with Linux containers and a workload from the trusted reference.
The team deployment adds a GitHub App, PostgreSQL, a dedicated runner and the dashboard. The candidate has no public
hosted instance. External holdout results, a live GitHub installation and advisory pilot measurements are still pending.
