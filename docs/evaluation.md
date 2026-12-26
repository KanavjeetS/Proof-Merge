# Running an evaluation

The binding rules are in [ProofMerge-Evaluations.md](../ProofMerge-Evaluations.md). This page says how to apply them with `evals/scoring`. The only results so far come from the synthetic lab, which is development data and not external validation.

## Try it on the lab

```
python -m evals.scoring.lab
```

This runs the ten bundled cases twice and scores them against `evals/registry/`. It exits 1: the enforcement gate is not met because the lab has 3 eligible synthetic clean families and 100 independent holdout controls are needed. Five cases are clean, but two of them are small-input variants of the order regression, so they are not independent.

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

Run each case so that the workload case key equals the registry case ID, using the frozen policy and revisions, with three fresh matched pairs. Keep the stored run directories together (`<results>/<run-id>/report.json`). Replay each confirmed finding at least once, or reproducibility stays undefined. An ordinary unlinked repeat is useful for stability checking but does not establish replay provenance. The scorer requires the parent receipt in the same results directory and rejects loops, missing parents and any change to pinned measurement inputs. New run receipts explicitly distinguish `parent_kind: replay` from `parent_kind: patch`. Patch verification and its replay descendants remain exportable operational checks but are excluded from all benchmark ratios. A legacy linked receipt with a verified `manifest.verifies` is inferred as a patch; an older receipt without it must meet exact replay rules. A matched repeat still is not proof of physical execution by an untrusted writer.

The scorer recomputes the verdict from observations. It checks the outer comparison ID, evidence-to-manifest binding, policy, selected cases, telemetry set, base/head revisions, split, thresholds, fixture recipe digest, deterministic-input seed, oracle and benchmark environment. Each case in the evidence also carries its manifest provenance digest. The lab checks the recorded interpreter/SQLite/OS against the manifest; the revision path uses the pinned runner image, database image, database setting, isolation and resource profile. This is consistency checking, **not** a signature, measured-boot attestation, or proof that an untrusted writer executed a run.

For the bundled fixtures the recipe digest covers the scenario's parameters (including scripted model replies) and normalized lab source bytes. For revision runs it covers the selected case's parsed recipe plus the identity of the approved workload bundle, which already covers fixture bytes. Neither form publishes raw prompts or customer records. Seed 0 identifies fixed verifier inputs; it does not promise deterministic application internals. Missing observations must be recorded explicitly as missing samples, not silently dropped.

Freeze `repository` as the normalized `github.com/owner/name` observed from the trusted local origin, or `git-content:<object-format>:<base-tree-id>` for other or offline origins. The latter pins content, not ownership; retain source/licence records separately. Credential-bearing origins are never exported. Before opening a holdout, independently pin each supported case's `runtime_sha256` to the canonical digest of the approved `runtime` (bundled) or `runner` (revision) document. Missing pins block enforcement, incompatible pins reject scoring. The portable development lab deliberately does not pin one OS/interpreter for all users.

Markdown export includes the per-case replay input hashes, fixed seed and oracle without exposing raw fixture payloads. JSON export retains the full structured context.

A revision CLI run interrupted **after preparation** now saves a terminal receipt: exit 4 for cancellation, 3 for a guest/infrastructure error. Compare/export/score keep the planned case identity but record **zero observations**; no raw exception text is persisted. A preflight failure cannot establish measurement provenance and produces no receipt. To qualify as a cancellation or failed-run exercise use a separately registered, single-case run with its corresponding terminal outcome. Ordinary missing-data abstentions and interrupted multi-case batches are not interchangeable with these exercises. The rollout headline combines sample-size, failure-case and all metric gates; undefined precision/recall is never a green light.

**Migration:** the bundled registry is now version 2; the v1 digest ledger entry is preserved. Original evidence remains exportable/readable as historical data. Strict scoring deliberately rejects artifacts without the new per-case provenance (CLI exit 3). Rerun against the reviewed v2 registry. Never backfill a guessed seed or digest to make an old run pass.

## External benchmark intake

[External benchmark intake and curation](external-benchmark-intake.md) describes the runner-only preflight command, required licence evidence, exact linked replays and operator separation. It includes upstream defect/control candidates from two maintained projects, not an executed external benchmark. The runner must never receive the curator-only labels.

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
- **Enforcement** needs 100 independent clean controls (distinct held-out family/revision-pair groups with no fault), no unresolved required control, a false-positive Wilson upper bound below 5%, and a frozen holdout split with supported missing-data, cancelled and failed-run cases. Every registered failure-mode case must actually execute and abstain. Supported holdout cases must have frozen compatible source-licence evidence and a verified per-case admission receipt bound to their actual comparison manifest. Ordinary CLI results without that receipt cannot qualify as held-out benchmark evidence. Cases sharing a revision pair (even with swapped revisions or clone names) count once; pairs containing known faults are excluded from the independent controls. A curator must still evaluate semantic independence. A missing result or false alarm blocks enforcement too. Zero false positives needs at least 73 controls to get under 5%, so the 100 minimum is the stricter rule.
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
