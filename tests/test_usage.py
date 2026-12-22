import unittest
from dataclasses import replace
from decimal import ROUND_UP, Decimal, localcontext

from packages.core.usage import (
    BillingKey,
    ChargeState,
    ProviderUsage,
    RateCard,
    UsageAttempt,
    UsageMapping,
    UsageProvenance,
    estimate_cost,
    normalize_usage,
)

BILLING = BillingKey("fixture-model-v1", "test-region", "standard")
RAW = ProviderUsage(BILLING, UsageProvenance.SIMULATED, 100, 40, 12, 20, 5)
RATES = RateCard(BILLING, "2026-01-01", Decimal("2"), Decimal("0.5"), Decimal("3"), Decimal("4"))
INCLUSIVE = UsageMapping.INPUT_INCLUDES_CACHE_READS


class UsageNormalizationTests(unittest.TestCase):
    def test_inclusive_mapping_subtracts_cache_reads_once(self) -> None:
        usage = normalize_usage(RAW, INCLUSIVE)

        self.assertEqual(usage.uncached_input_tokens, 60)
        self.assertEqual(usage.cache_write_tokens, 12)
        self.assertEqual(usage.output_tokens, 20)
        self.assertEqual(usage.reasoning_tokens, 5)

    def test_disjoint_mapping_preserves_input(self) -> None:
        usage = normalize_usage(RAW, UsageMapping.INPUT_EXCLUDES_CACHE_READS)

        self.assertEqual(usage.uncached_input_tokens, 100)
        self.assertEqual(usage.cached_read_tokens, 40)

    def test_inclusive_input_is_unknown_without_cache_read_count(self) -> None:
        usage = normalize_usage(replace(RAW, cached_read_tokens=None), INCLUSIVE)

        self.assertIsNone(usage.uncached_input_tokens)
        self.assertIsNone(usage.cached_read_tokens)

    def test_unknown_contract_and_inconsistent_counts_are_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            normalize_usage(RAW, "unspecified")
        for invalid in (
            replace(RAW, cached_read_tokens=101),
            replace(RAW, reasoning_tokens=21),
            replace(RAW, input_tokens=True),
            replace(RAW, cache_write_tokens=-1),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_usage(invalid, INCLUSIVE)


class UsagePricingTests(unittest.TestCase):
    def test_cost_counts_reasoning_only_within_output_and_includes_failed_attempts(self) -> None:
        charge = UsageAttempt(ChargeState.CHARGEABLE, normalize_usage(RAW, INCLUSIVE))
        retry_throttled = UsageAttempt(ChargeState.NONCHARGEABLE)
        result = estimate_cost((charge, retry_throttled, charge), (RATES,), 1, provenance=RAW.provenance)

        self.assertEqual(result.total_nano_usd, 512_000)
        self.assertEqual(result.per_success_nano_usd, Decimal("512000"))
        self.assertEqual((result.priced_attempts, result.nonchargeable_attempts, result.unknown_attempts), (2, 1, 0))
        self.assertEqual(result.provenance, UsageProvenance.SIMULATED)

    def test_partial_billing_or_usage_keeps_totals_unknown(self) -> None:
        incomplete = normalize_usage(replace(RAW, cached_read_tokens=None), INCLUSIVE)
        known = UsageAttempt(ChargeState.CHARGEABLE, normalize_usage(RAW, INCLUSIVE))
        for unknown in (
            UsageAttempt(ChargeState.UNKNOWN, known.usage),
            UsageAttempt(ChargeState.CHARGEABLE, incomplete),
            UsageAttempt(ChargeState.CHARGEABLE),
        ):
            with self.subTest(unknown=unknown):
                result = estimate_cost((known, unknown), (RATES,), 1, provenance=RAW.provenance)
                self.assertIsNone(result.total_nano_usd)
                self.assertIsNone(result.per_success_nano_usd)
                self.assertEqual((result.priced_attempts, result.unknown_attempts), (1, 1))

    def test_missing_rate_or_key_keeps_totals_unknown(self) -> None:
        attempt = UsageAttempt(ChargeState.CHARGEABLE, normalize_usage(RAW, INCLUSIVE))
        for rate_cards in ((), (replace(RATES, cached_read_usd_per_million=None),)):
            with self.subTest(rate_cards=rate_cards):
                result = estimate_cost((attempt,), rate_cards, 1, provenance=RAW.provenance)
                self.assertIsNone(result.total_nano_usd)

    def test_zero_category_requires_no_rate_and_zero_successes_has_no_ratio(self) -> None:
        raw = replace(RAW, cache_write_tokens=0)
        attempt = UsageAttempt(ChargeState.CHARGEABLE, normalize_usage(raw, INCLUSIVE))
        rate = replace(RATES, cache_write_usd_per_million=None)
        result = estimate_cost((attempt,), (rate,), 0, provenance=RAW.provenance)

        self.assertEqual(result.total_nano_usd, 220_000)
        self.assertIsNone(result.per_success_nano_usd)

    def test_rounds_only_after_adding_invoice_lines(self) -> None:
        raw = replace(RAW, input_tokens=0, cached_read_tokens=0, cache_write_tokens=0, output_tokens=1, reasoning_tokens=0)
        attempt = UsageAttempt(ChargeState.CHARGEABLE, normalize_usage(raw, INCLUSIVE))
        rate = replace(RATES, output_usd_per_million=Decimal("0.0005"))

        with localcontext() as ambient:
            ambient.prec = 2
            ambient.rounding = ROUND_UP
            result = estimate_cost((attempt, attempt), (rate,), 3, provenance=RAW.provenance)

        self.assertEqual(result.total_nano_usd, 1)
        self.assertEqual(result.per_success_nano_usd, Decimal("0.3333333333333333333333333333333333"))

    def test_provenance_cannot_be_mixed(self) -> None:
        simulated = UsageAttempt(ChargeState.CHARGEABLE, normalize_usage(RAW, INCLUSIVE))
        observed = normalize_usage(replace(RAW, provenance=UsageProvenance.OBSERVED), INCLUSIVE)
        with self.assertRaisesRegex(ValueError, "separate estimates"):
            estimate_cost((simulated, UsageAttempt(ChargeState.CHARGEABLE, observed)), (RATES,), 1, provenance=RAW.provenance)

    def test_invalid_rates_and_duplicate_billing_keys_are_refused(self) -> None:
        for price in (0.5, Decimal("NaN"), Decimal("Infinity"), Decimal("-1")):
            with self.subTest(price=price), self.assertRaises(ValueError):
                replace(RATES, output_usd_per_million=price)
        with self.assertRaisesRegex(ValueError, "Duplicate billing key"):
            estimate_cost((), (RATES, RATES), 0, provenance=RAW.provenance)
