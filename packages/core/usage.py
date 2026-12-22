"""Normalize approved usage mappings and estimate spend for one invoice in USD."""

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from enum import StrEnum
from fractions import Fraction


class UsageProvenance(StrEnum):
    SIMULATED = "simulated"
    OBSERVED = "observed"


class UsageMapping(StrEnum):
    """Supported contracts include reasoning in output and bill cache writes separately."""

    INPUT_INCLUDES_CACHE_READS = "input_includes_cache_reads"
    INPUT_EXCLUDES_CACHE_READS = "input_excludes_cache_reads"


class ChargeState(StrEnum):
    CHARGEABLE = "chargeable"
    NONCHARGEABLE = "nonchargeable"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class BillingKey:
    model_snapshot: str
    region: str
    billing_tier: str

    def __post_init__(self) -> None:
        if any(not value.strip() for value in (self.model_snapshot, self.region, self.billing_tier)):
            raise ValueError("Model snapshot, region and billing tier are required")


@dataclass(frozen=True, slots=True)
class ProviderUsage:
    billing_key: BillingKey
    provenance: UsageProvenance
    input_tokens: int | None
    cached_read_tokens: int | None
    cache_write_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class NormalizedUsage:
    billing_key: BillingKey
    provenance: UsageProvenance
    uncached_input_tokens: int | None
    cached_read_tokens: int | None
    cache_write_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None

    def __post_init__(self) -> None:
        if not isinstance(self.provenance, UsageProvenance):
            raise ValueError("An approved usage provenance is required")
        for count in (
            self.uncached_input_tokens,
            self.cached_read_tokens,
            self.cache_write_tokens,
            self.output_tokens,
            self.reasoning_tokens,
        ):
            if count is not None and (type(count) is not int or count < 0):
                raise ValueError("Token counts must be nonnegative integers or missing")
        if (
            self.reasoning_tokens is not None
            and self.output_tokens is not None
            and self.reasoning_tokens > self.output_tokens
        ):
            raise ValueError("Reasoning tokens exceed inclusive output tokens")


def normalize_usage(usage: ProviderUsage, mapping: UsageMapping) -> NormalizedUsage:
    """Apply the adapter's approved contract to raw counts, preserving unknown values."""
    if not isinstance(mapping, UsageMapping):
        raise ValueError("Unsupported provider usage mapping")
    raw_input = usage.input_tokens
    cached = usage.cached_read_tokens
    if raw_input is not None and (type(raw_input) is not int or raw_input < 0):
        raise ValueError("Input token count must be a nonnegative integer or missing")

    uncached = raw_input
    if mapping is UsageMapping.INPUT_INCLUDES_CACHE_READS:
        if cached is not None and (type(cached) is not int or cached < 0):
            raise ValueError("Cached read token count must be a nonnegative integer or missing")
        if raw_input is None or cached is None:
            uncached = None
        else:
            uncached = raw_input - cached
            if uncached < 0:
                raise ValueError("Cached read tokens exceed inclusive input tokens")

    return NormalizedUsage(
        billing_key=usage.billing_key,
        provenance=usage.provenance,
        uncached_input_tokens=uncached,
        cached_read_tokens=cached,
        cache_write_tokens=usage.cache_write_tokens,
        output_tokens=usage.output_tokens,
        reasoning_tokens=usage.reasoning_tokens,
    )


@dataclass(frozen=True, slots=True)
class RateCard:
    """USD rates per million tokens for an effective pricing snapshot."""

    billing_key: BillingKey
    as_of: str
    uncached_input_usd_per_million: Decimal | None
    cached_read_usd_per_million: Decimal | None
    cache_write_usd_per_million: Decimal | None
    output_usd_per_million: Decimal | None

    def __post_init__(self) -> None:
        if not self.as_of.strip():
            raise ValueError("A rate card effective date is required")
        for rate in (
            self.uncached_input_usd_per_million,
            self.cached_read_usd_per_million,
            self.cache_write_usd_per_million,
            self.output_usd_per_million,
        ):
            if rate is not None and (not isinstance(rate, Decimal) or not rate.is_finite() or rate < 0):
                raise ValueError("Rates must be finite nonnegative Decimals or missing")


@dataclass(frozen=True, slots=True)
class UsageAttempt:
    charge_state: ChargeState
    usage: NormalizedUsage | None = None


@dataclass(frozen=True, slots=True)
class CostEstimate:
    provenance: UsageProvenance
    total_nano_usd: int | None
    per_success_nano_usd: Decimal | None
    successful_tasks: int
    priced_attempts: int
    nonchargeable_attempts: int
    unknown_attempts: int


def estimate_cost(
    attempts: tuple[UsageAttempt, ...],
    rate_cards: tuple[RateCard, ...],
    successful_tasks: int,
    *,
    provenance: UsageProvenance,
) -> CostEstimate:
    """Estimate an invoice over all attempts, including charges for failed tasks."""
    if type(successful_tasks) is not int or successful_tasks < 0:
        raise ValueError("Successful task count must be a nonnegative integer")
    if not isinstance(provenance, UsageProvenance):
        raise ValueError("An approved usage provenance is required")
    rate_by_key = {rate.billing_key: rate for rate in rate_cards}
    if len(rate_by_key) != len(rate_cards):
        raise ValueError("Duplicate billing key in rate cards")

    subtotal = Fraction(0)
    priced = 0
    nonchargeable = 0
    unknown = 0
    for attempt in attempts:
        if not isinstance(attempt.charge_state, ChargeState):
            raise ValueError("An approved charge state is required")
        if attempt.usage is not None and attempt.usage.provenance is not provenance:
            raise ValueError("Simulated and observed usage require separate estimates")
        if attempt.charge_state is ChargeState.NONCHARGEABLE:
            nonchargeable += 1
            continue

        amount = None
        if attempt.charge_state is ChargeState.CHARGEABLE and attempt.usage is not None:
            amount = _price_attempt(attempt.usage, rate_by_key.get(attempt.usage.billing_key))
        if amount is None:
            unknown += 1
        else:
            priced += 1
            subtotal += amount

    total = None
    per_success = None
    if not unknown:
        total = round(subtotal)
        if successful_tasks:
            # The ratio preserves the exact subtotal before whole-invoice rounding.
            # Decimal rendering uses 34 significant digits for recurring ratios.
            with localcontext(Context(prec=34, rounding=ROUND_HALF_EVEN)):
                per_success = Decimal(subtotal.numerator) / Decimal(subtotal.denominator * successful_tasks)
    return CostEstimate(provenance, total, per_success, successful_tasks, priced, nonchargeable, unknown)


def _price_attempt(usage: NormalizedUsage, rate: RateCard | None) -> Fraction | None:
    if rate is None:
        return None
    categories = (
        (usage.uncached_input_tokens, rate.uncached_input_usd_per_million),
        (usage.cached_read_tokens, rate.cached_read_usd_per_million),
        (usage.cache_write_tokens, rate.cache_write_usd_per_million),
        (usage.output_tokens, rate.output_usd_per_million),
    )
    # Fraction converts Decimal rates exactly, independent of Decimal context precision.
    total = Fraction(0)
    for count, usd_per_million in categories:
        if count is None:
            return None
        if count == 0:
            continue
        if usd_per_million is None:
            return None
        total += Fraction(usd_per_million) * count * 1000
    return total
