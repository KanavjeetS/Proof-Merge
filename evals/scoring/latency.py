"""Exploratory paired latency protocol. It only ever advises, and never enforces."""

from collections.abc import Sequence
from dataclasses import dataclass

from .statistics import BOOTSTRAP_DRAWS, median, paired_bootstrap, percentile

WARMUPS = 5
MINIMUM_PAIRS = {"median": 30, "p95": 200}
RELATIVE_BUDGET = 0.15
ABSOLUTE_BUDGET_MS = 50.0
OUTCOMES = ("ok", "error", "timeout")


@dataclass(frozen=True, slots=True)
class Timing:
    """One request. A failed request keeps its outcome and contributes no duration."""

    outcome: str
    duration_ms: float | None = None

    def __post_init__(self) -> None:
        if self.outcome not in OUTCOMES:
            raise ValueError(f"outcome must be one of {', '.join(OUTCOMES)}")
        if self.outcome == "ok" and not (self.duration_ms is not None and 0 < self.duration_ms < float("inf")):
            raise ValueError("A successful request needs a positive duration")


def assess_latency(base: Sequence[Timing], head: Sequence[Timing], *, seed: int, endpoint: str = "median") -> dict:
    """Judge matched arms, warmups included, in the order the pairs were run.

    A warning needs the lower 95% bound of the increase to exceed both budgets.
    An interval that reaches past both without that is uncertain, and so is a
    clean result when the head arm lost more requests than the base arm.
    """
    if endpoint not in MINIMUM_PAIRS:
        raise ValueError("endpoint must be median or p95")
    if len(base) != len(head):
        raise ValueError("Arms must hold the same number of matched requests")
    measured = list(zip(base, head, strict=True))[WARMUPS:]
    failures = {
        arm: {outcome: sum(pair[side].outcome == outcome for pair in measured) for outcome in ("error", "timeout")}
        for side, arm in enumerate(("base", "head"))
    }
    pairs = [
        (before.duration_ms, after.duration_ms)
        for before, after in measured
        if before.duration_ms is not None and after.duration_ms is not None and before.outcome == after.outcome == "ok"
    ]
    report = {
        "endpoint": endpoint,
        "warmups_discarded": min(WARMUPS, len(base)),
        "measured_pairs": len(pairs),
        "required_pairs": MINIMUM_PAIRS[endpoint],
        "failures": failures,
        "seed": seed,
        "draws": BOOTSTRAP_DRAWS,
        "base_ms": None,
        "head_ms": None,
        "increase_ms_95": None,
        "relative_increase_95": None,
        "status": "insufficient",
    }
    if len(pairs) < MINIMUM_PAIRS[endpoint]:
        return report

    def point(values: Sequence[float]) -> float:
        result = median(values) if endpoint == "median" else percentile(values, 0.95)
        assert result is not None
        return result

    def increases(sample: Sequence[tuple[float, float]]) -> tuple[float, float]:
        before = point([pair[0] for pair in sample])
        after = point([pair[1] for pair in sample])
        return after - before, after / before - 1

    absolute, relative = paired_bootstrap(pairs, increases, seed)
    lost = {arm: sum(counts.values()) for arm, counts in failures.items()}
    if absolute[0] > ABSOLUTE_BUDGET_MS and relative[0] > RELATIVE_BUDGET:
        status = "warning"
    elif (absolute[1] > ABSOLUTE_BUDGET_MS and relative[1] > RELATIVE_BUDGET) or lost["head"] > lost["base"]:
        status = "uncertain"
    else:
        status = "within_budget"
    report.update(
        base_ms=point([pair[0] for pair in pairs]),
        head_ms=point([pair[1] for pair in pairs]),
        increase_ms_95=list(absolute),
        relative_increase_95=list(relative),
        status=status,
    )
    return report
