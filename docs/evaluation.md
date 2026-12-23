# Running an evaluation

The binding rules are in [ProofMerge-Evaluations.md](../ProofMerge-Evaluations.md). This page says how to apply them with `evals/scoring`. The only results so far come from the synthetic lab, which is development data and not external validation.

## Try it on the lab

```
python -m evals.scoring.lab
```

This runs the ten bundled cases twice and scores them against `evals/registry/`. It exits 1: the enforcement gate is not met because the lab has 3 independent clean controls and 100 are needed. Five cases are clean, but two of them are small-input variants of the order regression, so they are not independent.

## Freeze a benchmark

A benchmark is three JSON files.

- **Registry** (safe to give a runner): benchmark ID, version, description, policy digest, and for each case its ID, repository, licence, base and head revisions, seed, fixture digest, environment, oracle, required telemetry, thresholds, split and supported flag.
- **Labels** (scorer only): for each case the expected verdict and findings (metric and direction), relevant component, reference fix, bug family and stratum. Strata and families live here because they give away the answer.
- **Ledger** (`frozen.json`): for each benchmark ID and version, the policy digest and the digests of the registry and labels.

`evals/registry/lab-*.json` show the exact fields. Rules the loader enforces: unknown fields are rejected, case IDs are unique, a bug family stays in one split, and no label field or reference fix text appears in the registry. It cannot detect a case ID or description that hints at the answer, so use neutral IDs.

To freeze, review both files, then compute the ledger entry and add it under `benchmarks.<id>.<version>`:

```
python -c "import json,sys; from evals.scoring.registry import freeze_entry; print(json.dumps(freeze_entry(*(json.load(open(p)) for p in sys.argv[1:3])), indent=2))" registry.json labels.json
```

After that, any change to the policy, a case or a label needs a new version. Add it to the ledger and keep the old entries. Commit the ledger before opening the holdout. Keep holdout labels out of the runner's machine and out of anything used for tuning.

## Run it

Run each case so that the workload case key equals the registry case ID, using the frozen policy and revisions, with three fresh matched pairs. Keep the stored run directories together (`<results>/<run-id>/report.json`). Replay each confirmed finding at least once, or reproducibility stays undefined.

The scorer checks the policy, revisions, thresholds and evidence digests. It does not check the fixture digest, seed or environment against a run, because stored runs do not record them per case. Verify those when you run. The lab command checks its own fixture digests.

## Score it

```
python -m evals.scoring --registry registry.json --labels labels.json --results results/ [--split holdout] [--format json]
```

The ledger defaults to `frozen.json` beside the registry. `--split` is required when the registry holds both splits.

| Exit | Meaning |
| --- | --- |
| 0 | Every gate is met |
| 1 | At least one gate is not met |
| 2 | No gate failed, but at least one is undefined |
| 3 | Invalid input, including an unfrozen or changed benchmark, or any unreadable run |

## Read the report

- Every ratio shows its count, value and Wilson 95% interval. A zero denominator is "undefined", never 0% or 100%.
- The case is the sample. Repeats never add samples. Repeats that disagree leave the case unresolved.
- **precision**: distinct claims (case, metric, direction) that match a label. **case_precision**: flagged cases that were correct detections.
- **recall**: fault cases with at least one matching finding. Unresolved, missing and wrong-direction results are misses. **finding_recall**: labelled claims matched.
- **false_positive_rate**: flagged clean cases over resolved clean cases. Unresolved controls are listed as incomplete.
- **coverage**: supported fault and clean cases that reached a verdict.
- **top3_cause**: all labelled faults whose component is among the first three divergent operations. A match is exact text.
- **reproducibility**: replayed findings present in every run of their case.
- **Enforcement** needs 100 independent clean controls (distinct bug families with no fault), no unresolved required control, a false-positive Wilson upper bound below 5%, and no failure-mode case that passed. Zero false positives needs at least 73 controls to get under 5%, so the 100 minimum is the stricter rule.
- Unsupported cases are listed and left out of every ratio. Unmeasured strata are listed; a stratum with no cases has no evidence at all.

## Latency

`evals.scoring.latency.assess_latency` implements the exploratory protocol: five warmups dropped per arm, at least 30 successful pairs for medians and 200 for p95, errors and timeouts counted, 10,000 paired bootstrap draws with a recorded seed. It warns only when the lower 95% bound of the increase exceeds both 50 ms and 15%. It is advisory and is not part of the gates or the command line, since stored runs hold no timing samples. The caller must use a fixed hardware class and randomized matched order, inspect p95 stability across runs, and preselect endpoints.

## What still needs people

- A separate reviewer who labels evidence independently of the implementers.
- Two independent, maintained external projects, with permission or a compatible licence, each with a real issue and pinned pre-fix and fixed revisions.
- Interviews with five maintainers across at least three projects, with consent.
- A two-week advisory pilot, including the comparison of ordinary CI, paired metrics and intervention evidence.
- Blinded human raters for any open-response quality claim.
- Building the 120-case holdout and the separate missing-data, cancelled and failed-run cases.
