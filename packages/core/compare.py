"""Evaluate required count budgets against three independently reset pairs."""

from dataclasses import dataclass
from statistics import median
from urllib.parse import quote

REQUIRED_PAIRS = 3


@dataclass(frozen=True, slots=True)
class Observation:
    case: str
    metric: str
    samples: tuple[int | None, ...]

    def __post_init__(self) -> None:
        if not self.case.strip() or not self.metric.strip():
            raise ValueError("A case and metric are required for each observation")
        if any(sample is not None and (type(sample) is not int or sample < 0) for sample in self.samples):
            raise ValueError("Count observations must be nonnegative integers or missing")


@dataclass(frozen=True, slots=True)
class Budget:
    metric: str
    maximum: int
    minimum_increase: int
    unit: str

    def __post_init__(self) -> None:
        if not self.metric.strip() or not self.unit.strip():
            raise ValueError("A metric and unit are required for each budget")
        if any(type(limit) is not int or limit < 0 for limit in (self.maximum, self.minimum_increase)):
            raise ValueError("Budget limits must be nonnegative integers")


def compare(
    base: tuple[Observation, ...],
    head: tuple[Observation, ...],
    budgets: tuple[Budget, ...],
) -> dict:
    """Summarize required observations in stable case and metric order.

    Supply an observation containing missing samples for each expected case and
    metric whose data could be absent from both revisions.
    """
    base_samples = _index(base)
    head_samples = _index(head)
    budget_by_metric = {budget.metric: budget for budget in budgets}
    if len(budget_by_metric) != len(budgets):
        raise ValueError("Duplicate budget metric")

    keys = sorted(key for key in base_samples.keys() | head_samples.keys() if key[1] in budget_by_metric)
    absent_metrics = sorted(budget_by_metric.keys() - {key[1] for key in keys})
    measurements = []
    findings = []
    missingness = [
        {"case": None, "metric": metric, "reason": "no_observations"}
        for metric in absent_metrics
    ]
    observed = 0
    if not budget_by_metric:
        missingness.append({"case": None, "metric": None, "reason": "no_required_checks"})

    for case, metric in keys:
        key = (case, metric)
        measurement = _evaluate(case, budget_by_metric[metric], base_samples.get(key), head_samples.get(key))
        measurements.append(measurement)
        if measurement["sample_size"] == REQUIRED_PAIRS and measurement["reason"] != "missing_pairs":
            observed += 1
        if measurement["decision"] == "fail":
            findings.append(measurement.copy())
        if measurement["decision"] == "inconclusive":
            missingness.append({"case": case, "metric": metric, "reason": measurement["reason"]})

    verdict = "fail" if findings else "inconclusive" if missingness else "pass"
    return {
        "verdict": verdict,
        "coverage": {"required": len(keys) + len(absent_metrics), "observed": observed},
        "measurements": measurements,
        "findings": findings,
        "missingness": missingness,
    }


def _index(observations: tuple[Observation, ...]) -> dict[tuple[str, str], tuple[int | None, ...]]:
    indexed = {(item.case, item.metric): item.samples for item in observations}
    if len(indexed) != len(observations):
        raise ValueError("Duplicate observation for case and metric")
    return indexed


def _evaluate(
    case: str,
    budget: Budget,
    base: tuple[int | None, ...] | None,
    head: tuple[int | None, ...] | None,
) -> dict:
    paired = [
        (before, after)
        for before, after in zip(base or (), head or (), strict=False)
        if before is not None and after is not None
    ]
    before = median(before for before, _ in paired) if paired else None
    after = median(after for _, after in paired) if paired else None
    delta = after - before if before is not None and after is not None else None
    complete = (
        base is not None
        and head is not None
        and len(base) == len(head) == len(paired) == REQUIRED_PAIRS
    )
    breaches = sum(
        after_sample > budget.maximum and after_sample - before_sample >= budget.minimum_increase
        for before_sample, after_sample in paired
    )

    decision = "inconclusive"
    reason = "missing_pairs"
    if complete:
        if breaches == REQUIRED_PAIRS:
            decision, reason = "fail", "budget_exceeded"
        elif breaches == 0:
            decision, reason = "pass", "within_budget"
        else:
            reason = "inconsistent_pairs"

    return {
        "key": f"{quote(case, safe='')}:{quote(budget.metric, safe='')}",
        "case": case,
        "metric": budget.metric,
        "unit": budget.unit,
        "base": before,
        "head": after,
        "delta": delta,
        "relative_delta": delta / before if delta is not None and before else None,
        "maximum": budget.maximum,
        "minimum_increase": budget.minimum_increase,
        "sample_size": len(paired),
        "required_sample_size": REQUIRED_PAIRS,
        "base_samples": list(base) if base is not None else None,
        "head_samples": list(head) if head is not None else None,
        "breaches": breaches,
        "decision": decision,
        "reason": reason,
        "confidence": "reproduced_in_three_pairs" if decision != "inconclusive" else "inconclusive",
        "cause_status": "hypothesis" if decision == "fail" else None,
    }
