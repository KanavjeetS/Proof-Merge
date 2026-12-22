"""Exact ratios and reproducible intervals. An undefined value stays None."""

import math
import random
import statistics
from collections.abc import Callable, Sequence
from fractions import Fraction

Z_95 = statistics.NormalDist().inv_cdf(0.975)
BOOTSTRAP_DRAWS = 10_000


def ratio(numerator: int, denominator: int) -> Fraction | None:
    """Keep ratios exact so a value on a target boundary is never lost to rounding."""
    return Fraction(numerator, denominator) if denominator else None


def wilson(successes: int, total: int) -> tuple[float, float] | None:
    """Return the two-sided Wilson 95% score interval, which stays informative at 0 and 1."""
    if not 0 <= successes <= total:
        raise ValueError("Successes must lie between zero and the total")
    if not total:
        return None
    share = successes / total
    spread = Z_95**2 / total
    centre = share + spread / 2
    half = Z_95 * math.sqrt(share * (1 - share) / total + spread / (4 * total))
    low = 0.0 if successes == 0 else (centre - half) / (1 + spread)
    high = 1.0 if successes == total else (centre + half) / (1 + spread)
    return low, high


def median(values: Sequence[float]) -> float | None:
    return statistics.median(values) if values else None


def percentile(values: Sequence[float], share: float) -> float:
    """Interpolate linearly between the two nearest ranks."""
    ordered = sorted(values)
    position = share * (len(ordered) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def paired_bootstrap(
    pairs: Sequence[tuple[float, float]],
    estimates: Callable[[Sequence[tuple[float, float]]], tuple[float, ...]],
    seed: int,
    draws: int = BOOTSTRAP_DRAWS,
) -> tuple[tuple[float, float], ...]:
    """Resample whole pairs and return a percentile 95% interval for each estimate."""
    if not pairs or draws < 1:
        raise ValueError("Bootstrap needs at least one pair and one draw")
    generator = random.Random(seed)  # noqa: S311 - reproducibility, not secrecy
    samples = [estimates(generator.choices(pairs, k=len(pairs))) for _ in range(draws)]
    return tuple((percentile(column, 0.025), percentile(column, 0.975)) for column in zip(*samples, strict=True))
