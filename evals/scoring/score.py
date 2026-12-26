"""Score stored runs against frozen labels and evaluate the rollout gates.

The unit of evidence is the case. Repeated runs are collapsed before counting,
and runs that disagree leave the case unresolved.
"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from fractions import Fraction

from packages.core.admission import make_receipt
from packages.core.canonical import SCHEMA, digest
from packages.core.evidence import Evidence, evaluate, parse_evidence
from packages.core.policy import parse_policy
from packages.core.workload import Descriptor, parse_descriptor

from .registry import (
    CLEAN_STRATUM,
    COMPATIBLE_LICENCES,
    FAILURE_STRATA,
    PROPOSED_HOLDOUT,
    Benchmark,
    Case,
    Claim,
    admission_spec,
)
from .statistics import ratio, wilson

# name: (threshold, whether the value must be at least rather than at most the threshold)
TARGETS = {
    "precision": (Fraction("0.95"), True),
    "recall": (Fraction("0.90"), True),
    "false_positive_rate": (Fraction("0.05"), False),
    "coverage": (Fraction("0.95"), True),
    "top3_cause": (Fraction("0.85"), True),
    "reproducibility": (Fraction("0.90"), True),
}
MINIMUM_CONTROLS = 100
ENFORCEMENT_BOUND = 0.05
CAUSE_CANDIDATES = 3


@dataclass(frozen=True, slots=True)
class CaseRun:
    """What one run concluded about one case."""

    case: str
    verdict: str
    claims: frozenset[Claim]
    components: tuple[str, ...]
    failure_mode: str | None = None
    replay_verified: bool = False


def case_runs(artifact: dict, benchmark: Benchmark, *, replay_verified: bool = False) -> list[CaseRun]:
    """Recompute verdicts from a run's raw observations and check it used the frozen inputs."""
    manifest, policy = artifact["manifest"], artifact["policy"]
    if "verifies" in manifest:
        raise ValueError("Patch verification is not benchmark evidence")
    budgets = parse_policy(policy)
    if not digest(policy) == manifest.get("policy_sha256") == benchmark.policy_sha256:
        raise ValueError(f"run {artifact['id']} used a policy other than the frozen one")
    evidence = parse_evidence(artifact["evidence"])
    if not evidence.comparison_digest == digest(manifest) == artifact.get("comparison_sha256"):
        raise ValueError(f"run {artifact['id']} evidence does not belong to its manifest")
    if "case_provenance" not in manifest:
        raise ValueError("Legacy artifact has no per-case provenance; rerun the comparison before scoring")
    if manifest["mode"] == "revisions":
        workload = parse_descriptor(manifest["descriptor"])
    else:
        workload = parse_descriptor(manifest["workload"])
    _check_provenance(manifest, artifact["evidence"]["environment"], evidence, workload, benchmark)
    report = evaluate(evidence, policy, workload)
    results = []
    for name in sorted({name for name, _ in workload.required}):
        case = benchmark.cases.get(name)
        if case is not None:
            if (manifest["base"], manifest["head"]) != (case.base, case.head):
                raise ValueError(f"run {artifact['id']} compared different revisions for {name}")
            if any(
                (budgets[metric].maximum, budgets[metric].minimum_increase) != limits
                for metric, limits in case.thresholds.items()
            ):
                raise ValueError(f"the policy disagrees with the frozen thresholds for {name}")
        # A comparison-wide terminal receipt cannot prove distinct failure exercises for a whole batch.
        terminal = evidence.terminal if len(evidence.cases) == 1 else "batch_interrupted" if evidence.terminal else None
        results.append(_case_run(name, case, report, terminal, replay_verified))
    return results


def _check_provenance(
    manifest: dict, observed_environment: dict, evidence: Evidence, workload: Descriptor, benchmark: Benchmark
) -> None:
    """The envelope detects corruption; the independently frozen registry establishes expected inputs."""
    names = {name for name, _ in workload.required}
    recorded = manifest["case_provenance"]
    if not isinstance(recorded, dict) or recorded.keys() != names or evidence.cases.keys() != names:
        raise ValueError("case provenance, evidence and descriptor identify different cases")
    if manifest.get("pairs") != 3 or type(manifest.get("pairs")) is not int:
        raise ValueError("benchmark comparisons require three pairs")
    if sorted(manifest["cases"]) != sorted(names):
        raise ValueError("manifest case selection differs from descriptor")
    required = set(workload.required)
    for observations in (evidence.base, evidence.head):
        if {(item.case, item.metric) for item in observations} != required:
            raise ValueError("observed telemetry differs from workload; record unavailable measurements as missing")
    for name in sorted(names):
        item = recorded[name]
        if not isinstance(item, dict) or evidence.cases[name].get("provenance_sha256") != digest(item):
            raise ValueError(f"evidence provenance mismatch for {name}")
        case = benchmark.cases.get(name)
        if case is None:
            continue  # reported as unlisted; never counts towards a gate
        if manifest.get("repository") != case.repository:
            raise ValueError(f"repository identity differs from the frozen record for {name}")
        actual_runtime = manifest["runtime" if manifest["mode"] == "bundled-lab" else "runner"]
        if case.runtime_sha256 is not None and digest(actual_runtime) != case.runtime_sha256:
            raise ValueError(f"runtime identity differs from the frozen record for {name}")
        expected = {"fixture_sha256": case.fixture_sha256, "seed": case.seed,
                    "environment": case.environment, "oracle": case.oracle}
        oracle_source = evidence.cases[name]["sources"].get("http.oracle.failures")
        if (oracle_source and oracle_source["completeness"] != "missing"
                and f"{oracle_source['source']} version {oracle_source['version']}" != case.oracle):
            raise ValueError(f"observed oracle differs from the frozen record for {name}")
        if digest(item) != digest(expected):
            raise ValueError(f"fixture, seed, environment or oracle differs from the frozen record for {name}")
        if set(case.required_telemetry) != {metric for key, metric in required if key == name}:
            raise ValueError(f"telemetry differs from the frozen record for {name}")
        if (name in workload.holdout) != (case.split == "holdout"):
            raise ValueError(f"split differs from the frozen record for {name}")
        receipt = manifest.get("admission")
        if case.supported and (case.split == "holdout" or receipt is not None):
            if receipt is None:
                raise ValueError(f"{name} lacks the required benchmark admission receipt")
            expected_receipt = make_receipt(admission_spec(benchmark, case), manifest)
            if digest(receipt) != digest(expected_receipt):
                raise ValueError(f"{name} benchmark admission receipt differs from frozen inputs")
    if manifest["mode"] == "bundled-lab" and workload.kind == "bundled-lab":
        runtime = manifest["runtime"]
        expected_env = {"lab": runtime["lab_version"], "python": runtime["python"],
                        "sqlite": runtime["sqlite"], "system": runtime["system"]}
    elif manifest["mode"] == "revisions" and workload.kind == "guest":
        runner = manifest["runner"]
        expected_env = {"runner": runner["version"], **{key: runner[key] for key in
                        ("image", "database_image", "resources", "isolation")}}
        if any(not all(item["environment"].get(k) == v for k, v in expected_env.items())
               or item["environment"] != observed_environment for item in recorded.values()):
            raise ValueError("revision runner environment mismatch")
        expected_env = observed_environment
    else:
        raise ValueError("unsupported comparison mode or workload kind")
    if observed_environment != expected_env:
        raise ValueError("observed runtime environment differs from the manifest")


def _case_run(name: str, case: Case | None, report: dict, terminal: str | None, replay_verified: bool) -> CaseRun:
    findings = [item for item in report["findings"] if item["case"] == name]
    decided = {
        item["metric"] for item in report["measurements"] if item["case"] == name and item["decision"] != "inconclusive"
    }
    gaps = any(gap["case"] in (None, name) for gap in report["missingness"])
    telemetry = set(case.required_telemetry) if case else set()
    if findings:
        verdict = "fail"
    elif gaps or not telemetry <= decided:
        verdict = "inconclusive"
    else:
        verdict = "pass"
    claims = frozenset(
        Claim(item["metric"], "increase" if item["head"] > item["base"] else "decrease") for item in findings
    )
    components = tuple(
        dict.fromkeys(item["first_divergence"]["operation"] for item in findings if item["first_divergence"])
    )
    missing_data = any(
        gap["case"] == name and gap["reason"] in {"missing_pairs", "no_observations"}
        for gap in report["missingness"]
    )
    failure_mode = terminal or ("missing_data" if verdict == "inconclusive" and missing_data else None)
    return CaseRun(name, verdict, claims, components, failure_mode, replay_verified)


def score(benchmark: Benchmark, split: str, runs: Iterable[list[CaseRun]]) -> dict:
    """Return the JSON-serializable scorecard for one split."""
    cases = {name: case for name, case in benchmark.cases.items() if case.split == split}
    if not cases:
        raise ValueError(f"the benchmark has no {split} cases")
    grouped: dict[str, list[CaseRun]] = {}
    unlisted: set[str] = set()
    total_runs = 0
    for run in runs:
        total_runs += 1
        for result in run:
            if result.case in cases:
                grouped.setdefault(result.case, []).append(result)
            elif result.case not in benchmark.cases:
                unlisted.add(result.case)

    tally: Counter[str] = Counter()
    unresolved: dict[str, str] = {}
    failure_modes: dict[str, str] = {}
    unsupported: dict[str, str] = {}
    # Families with a fault also yield derivative passing variants, which are not independent controls.
    fault_families = {label.bug_family for label in benchmark.labels.values() if label.findings}
    control_families: set[str] = set()
    flagged_families: set[str] = set()
    family_pairs: dict[str, set[tuple[str, ...]]] = {}
    fault_pairs = {_revision_pair(benchmark.cases[name]) for name, label in benchmark.labels.items() if label.findings}
    strata: Counter[str] = Counter()

    for name, case in sorted(cases.items()):
        label = benchmark.labels[name]
        if not case.supported:
            unsupported[name] = label.stratum
            continue
        results = grouped.get(name, [])
        strata[label.stratum] += 1
        verdicts = {(result.verdict, result.claims) for result in results}
        conflicting = len(verdicts) > 1
        reason = (
            "no_result"
            if not results
            else "conflicting_repeats"
            if conflicting
            else "abstained"
            if results[0].verdict == "inconclusive"
            else None
        )
        if label.stratum in FAILURE_STRATA:
            passed = any(result.verdict == "pass" for result in results)
            failure_modes[name] = (
                "false_pass"
                if passed
                else "no_result"
                if not results
                else "handled"
                if all(result.verdict == "inconclusive" and result.failure_mode == label.stratum for result in results)
                else "wrong_failure_mode"
                if all(result.verdict == "inconclusive" for result in results)
                else "false_alarm"
            )
            continue

        claims = frozenset().union(*(result.claims for result in results))
        tally["false_claims"] += len(claims - label.findings)
        if not conflicting:
            tally["true_claims"] += len(claims & label.findings)
        tally["labelled_claims"] += len(label.findings)
        if len(results) > 1 and any(result.replay_verified for result in results):
            every = frozenset.intersection(*(result.claims for result in results))
            tally["replayed_claims"] += len(claims)
            tally["reproduced_claims"] += len(every)
        else:
            tally["unreplayed_claims"] += len(claims)
        tally["required"] += 1
        if reason:
            unresolved[name] = reason
        else:
            tally["resolved"] += 1

        if label.stratum == CLEAN_STRATUM:
            tally["controls"] += 1
            if reason:
                tally["incomplete_controls"] += 1
                continue
            flagged = results[0].verdict == "fail"
            tally["resolved_controls"] += 1
            tally["false_positives"] += flagged
            if (label.bug_family not in fault_families
                    and (split != "holdout" or _revision_pair(case) not in fault_pairs)):
                control_families.add(label.bug_family)
                family_pairs.setdefault(label.bug_family, set()).add(_revision_pair(case))
                if flagged:
                    flagged_families.add(label.bug_family)
        else:
            tally["faults"] += 1
            detected = not reason and bool(claims & label.findings)
            tally["detected"] += detected
            # Only a resolved case can credit a cause, so unresolved faults count against the target.
            tally["correct_causes"] += not reason and any(
                label.relevant_component in result.components[:CAUSE_CANDIDATES] for result in results
            )

    metrics = {
        "precision": _metric(tally["true_claims"], tally["true_claims"] + tally["false_claims"]),
        "recall": _metric(tally["detected"], tally["faults"]),
        "false_positive_rate": _metric(tally["false_positives"], tally["resolved_controls"]),
        "coverage": _metric(tally["resolved"], tally["required"]),
        "top3_cause": _metric(tally["correct_causes"], tally["faults"]),
        "reproducibility": _metric(tally["reproduced_claims"], tally["replayed_claims"]),
        "finding_recall": _metric(tally["true_claims"], tally["labelled_claims"]),
        "case_precision": _metric(tally["detected"], tally["detected"] + tally["false_positives"]),
    }
    gates = {name: _gate(metrics[name], *target) for name, target in TARGETS.items()}
    if tally["unreplayed_claims"]:
        gates["reproducibility"]["status"] = "undefined"

    # A curator may not inflate independent controls by renaming cases or reversing
    # the same revision pair. Connected family/pair groups each count once.
    grouped_controls = _control_groups(family_pairs) if split == "holdout" else [{f} for f in control_families]
    independent = len(grouped_controls)
    flagged_groups = sum(bool(group & flagged_families) for group in grouped_controls)
    interval = wilson(flagged_groups, independent)
    blockers = []
    if independent < MINIMUM_CONTROLS:
        blockers.append(f"{independent} independent clean controls, {MINIMUM_CONTROLS} required")
    if tally["incomplete_controls"]:
        blockers.append(f"{tally['incomplete_controls']} required controls are unresolved")
    if interval is None or interval[1] >= ENFORCEMENT_BOUND:
        upper = "undefined" if interval is None else f"{interval[1]:.1%}"
        blockers.append(f"false-positive upper bound is {upper}, below {ENFORCEMENT_BOUND:.0%} required")
    if split != "holdout":
        blockers.append("enforcement requires a frozen holdout, not development data")
    for stratum in FAILURE_STRATA:
        if not strata[stratum]:
            blockers.append(f"no supported {stratum} failure-mode case was registered")
    if any(verdict in {"no_result", "false_alarm", "wrong_failure_mode"} for verdict in failure_modes.values()):
        blockers.append("every registered failure-mode case must execute and abstain")
    if "false_pass" in failure_modes.values():
        blockers.append("a missing-data, cancelled or failed-run case passed")
    if split == "holdout":
        if any(c.supported and c.runtime_sha256 is None for c in cases.values()):
            blockers.append("supported holdout cases require preregistered runtime digests")
        if any(c.supported and (c.source_licence is None or c.licence not in COMPATIBLE_LICENCES)
               for c in cases.values()):
            blockers.append("supported holdout cases require frozen compatible source licence evidence")
    gate_status = "not_met" if blockers else "met"
    for metric, gate in gates.items():
        if gate["status"] != "met":
            blockers.append(f"{metric} gate is {gate['status']}")
            if gate_status != "not_met":
                gate_status = gate["status"]
    gates["enforcement"] = {"status": gate_status}

    return {
        "schema": SCHEMA,
        "benchmark": {
            "id": benchmark.id,
            "version": benchmark.version,
            "description": benchmark.description,
            "policy_sha256": benchmark.policy_sha256,
        },
        "split": split,
        "runs": total_runs,
        "cases": {
            "registered": len(cases),
            "scored": tally["required"],
            "faults": tally["faults"],
            "clean_controls": tally["controls"],
            "failure_mode": len(failure_modes),
            "unsupported": len(unsupported),
        },
        "metrics": metrics,
        "gates": gates,
        "enforcement": {
            "independent_controls": independent,
            "false_positive_controls": flagged_groups,
            "wilson_95": None if interval is None else list(interval),
            "blockers": blockers,
        },
        "unresolved": unresolved,
        "incomplete_controls": tally["incomplete_controls"],
        "unreplayed_claims": tally["unreplayed_claims"],
        "failure_modes": failure_modes,
        "unsupported": unsupported,
        "unlisted_results": sorted(unlisted),
        "strata": {
            name: {"scored": strata[name], "proposed": PROPOSED_HOLDOUT.get(name)}
            for name in (*PROPOSED_HOLDOUT, *FAILURE_STRATA)
        },
        "unmeasured_strata": [name for name in (*PROPOSED_HOLDOUT, *FAILURE_STRATA) if not strata[name]],
    }



def _revision_pair(case: Case) -> tuple[str, ...]:
    # The immutable commit IDs identify the content even through a different clone name.
    return tuple(sorted((case.base, case.head)))


def _control_groups(families: dict[str, set[tuple[str, ...]]]) -> list[set[str]]:
    """Collapse connected family/revision-pair groups, conservatively handling overlaps."""
    groups: list[tuple[set[str], set[tuple[str, ...]]]] = []
    for name, pairs in families.items():
        names, merged = {name}, set(pairs)
        unmatched = []
        for members, revisions in groups:
            if merged & revisions:
                names.update(members)
                merged.update(revisions)
            else:
                unmatched.append((members, revisions))
        groups = [*unmatched, (names, merged)]
    return [members for members, _ in groups]

def exit_code(card: dict) -> int:
    """0 when every gate is met, 1 when any is not met, otherwise 2 for undefined."""
    statuses = {gate["status"] for gate in card["gates"].values()}
    return 1 if "not_met" in statuses else 2 if "undefined" in statuses else 0


def _metric(numerator: int, denominator: int) -> dict:
    value = ratio(numerator, denominator)
    interval = wilson(numerator, denominator)
    return {
        "numerator": numerator,
        "denominator": denominator,
        "value": None if value is None else float(value),
        "wilson_95": None if interval is None else list(interval),
    }


def _gate(metric: dict, threshold: Fraction, at_least: bool) -> dict:
    value = ratio(metric["numerator"], metric["denominator"])
    if value is None:
        status = "undefined"
    else:
        status = "met" if (value >= threshold if at_least else value <= threshold) else "not_met"
    return {"target": f"{'>=' if at_least else '<='} {float(threshold):.0%}", "status": status}
