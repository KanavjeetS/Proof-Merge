"""Score stored runs against frozen labels and evaluate the rollout gates.

The unit of evidence is the case. Repeated runs are collapsed before counting,
and runs that disagree leave the case unresolved.
"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from fractions import Fraction

from packages.core.canonical import SCHEMA, digest
from packages.core.evidence import evaluate, parse_evidence
from packages.core.policy import parse_policy
from packages.core.workload import parse_descriptor

from .registry import (
    CLEAN_STRATUM,
    FAILURE_STRATA,
    PROPOSED_HOLDOUT,
    Benchmark,
    Case,
    Claim,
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


def case_runs(artifact: dict, benchmark: Benchmark) -> list[CaseRun]:
    """Recompute verdicts from a run's raw observations and check it used the frozen inputs."""
    manifest, policy = artifact["manifest"], artifact["policy"]
    budgets = parse_policy(policy)
    if digest(policy) != benchmark.policy_sha256:
        raise ValueError(f"run {artifact['id']} used a policy other than the frozen one")
    evidence = parse_evidence(artifact["evidence"])
    if evidence.comparison_digest != digest(manifest):
        raise ValueError(f"run {artifact['id']} evidence does not belong to its manifest")
    workload = parse_descriptor(manifest["workload"])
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
        results.append(_case_run(name, case, report))
    return results


def _case_run(name: str, case: Case | None, report: dict) -> CaseRun:
    findings = [item for item in report["findings"] if item["case"] == name]
    decided = {
        item["metric"] for item in report["measurements"] if item["case"] == name and item["decision"] != "inconclusive"
    }
    gaps = any(gap["case"] == name for gap in report["missingness"])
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
    return CaseRun(name, verdict, claims, components)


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
                if all(result.verdict == "inconclusive" for result in results)
                else "false_alarm"
            )
            continue

        claims = frozenset().union(*(result.claims for result in results))
        tally["false_claims"] += len(claims - label.findings)
        if not conflicting:
            tally["true_claims"] += len(claims & label.findings)
        tally["labelled_claims"] += len(label.findings)
        if len(results) > 1:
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
            if label.bug_family not in fault_families:
                control_families.add(label.bug_family)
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

    interval = wilson(len(flagged_families), len(control_families))
    blockers = []
    if len(control_families) < MINIMUM_CONTROLS:
        blockers.append(f"{len(control_families)} independent clean controls, {MINIMUM_CONTROLS} required")
    if tally["incomplete_controls"]:
        blockers.append(f"{tally['incomplete_controls']} required controls are unresolved")
    if interval is None or interval[1] >= ENFORCEMENT_BOUND:
        upper = "undefined" if interval is None else f"{interval[1]:.1%}"
        blockers.append(f"false-positive upper bound is {upper}, below {ENFORCEMENT_BOUND:.0%} required")
    if "false_pass" in failure_modes.values():
        blockers.append("a missing-data, cancelled or failed-run case passed")
    gates["enforcement"] = {"status": "not_met" if blockers else "met"}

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
            "independent_controls": len(control_families),
            "false_positive_controls": len(flagged_families),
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
