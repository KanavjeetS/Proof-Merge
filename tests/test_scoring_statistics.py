import unittest
from fractions import Fraction

from evals.scoring.latency import Timing, assess_latency
from evals.scoring.statistics import median, paired_bootstrap, percentile, ratio, wilson


def arm(duration, count=35):
    return [Timing("ok", duration)] * count


class StatisticsTests(unittest.TestCase):
    def test_ratios_are_exact_and_undefined_stays_none(self):
        self.assertEqual(ratio(19, 20), Fraction("0.95"))
        self.assertEqual(ratio(0, 3), 0)
        self.assertIsNone(ratio(0, 0))
        self.assertIsNone(median([]))
        self.assertEqual(median([4, 1, 3, 2]), 2.5)

    def test_wilson_reference_values(self):
        # With no successes the upper bound is z^2 / (n + z^2) = 3.841459 / 43.841459.
        low, high = wilson(0, 40)
        self.assertEqual(low, 0.0)
        self.assertAlmostEqual(high, 0.087622, places=5)
        low, high = wilson(40, 40)
        self.assertEqual(high, 1.0)
        self.assertAlmostEqual(low, 1 - 0.087622, places=5)
        low, high = wilson(5, 10)
        self.assertAlmostEqual(low, 0.236593, places=5)
        self.assertAlmostEqual(high, 0.763407, places=5)
        # 3.8415 / 103.8415 and 3.8415 / 76.8415: 100 clean controls pass the 5% bound, 72 do not.
        self.assertLess(wilson(0, 100)[1], 0.05)
        self.assertGreater(wilson(0, 72)[1], 0.05)
        self.assertLess(wilson(0, 73)[1], 0.05)
        self.assertIsNone(wilson(0, 0))
        with self.assertRaises(ValueError):
            wilson(2, 1)

    def test_percentile_interpolates(self):
        self.assertEqual(percentile([10, 0], 0.5), 5)
        self.assertAlmostEqual(percentile(list(range(101)), 0.95), 95)

    def test_bootstrap_is_reproducible_and_paired(self):
        pairs = [(float(value), float(value + 7)) for value in range(30)]

        def difference(sample):
            return (median([after - before for before, after in sample]),)

        # Every pair differs by 7, so any resample of whole pairs must report exactly 7.
        self.assertEqual(paired_bootstrap(pairs, difference, seed=3, draws=50), ((7.0, 7.0),))

        def base_median(sample):
            return (median([before for before, _ in sample]),)

        first = paired_bootstrap(pairs, base_median, seed=3, draws=200)
        self.assertEqual(first, paired_bootstrap(pairs, base_median, seed=3, draws=200))
        self.assertNotEqual(first, paired_bootstrap(pairs, base_median, seed=4, draws=200))
        with self.assertRaises(ValueError):
            paired_bootstrap([], base_median, seed=1)


class LatencyTests(unittest.TestCase):
    def status(self, base, head, **options):
        return assess_latency(base, head, seed=11, **options)["status"]

    def test_warning_needs_both_budgets_strictly_exceeded(self):
        self.assertEqual(self.status(arm(100), arm(151)), "warning")
        # Exactly +50 ms is within the absolute budget.
        self.assertEqual(self.status(arm(100), arm(150)), "within_budget")
        # +60 ms is only 6% of one second.
        self.assertEqual(self.status(arm(1000), arm(1060)), "within_budget")
        # +30% is only 30 ms.
        self.assertEqual(self.status(arm(100), arm(130)), "within_budget")

    def test_straddling_interval_is_uncertain(self):
        head = [Timing("ok", 100.0 if index % 2 else 300.0) for index in range(36)]
        report = assess_latency(arm(100, 36), head, seed=11)
        self.assertEqual(report["status"], "uncertain")
        self.assertEqual(report["increase_ms_95"], [0.0, 200.0])

    def test_warmups_are_discarded_and_sample_minimums_hold(self):
        slow_start = [Timing("ok", 5000.0)] * 5 + arm(100, 30)
        report = assess_latency(arm(100), slow_start, seed=11)
        self.assertEqual((report["status"], report["measured_pairs"], report["head_ms"]), ("within_budget", 30, 100.0))
        self.assertEqual(self.status(arm(100, 34), arm(200, 34)), "insufficient")
        self.assertEqual(self.status(arm(100, 204), arm(200, 204), endpoint="p95"), "insufficient")

    def test_p95_endpoint(self):
        report = assess_latency(arm(100, 205), arm(200, 205), seed=11, endpoint="p95")
        self.assertEqual((report["status"], report["required_pairs"]), ("warning", 200))

    def test_errors_and_timeouts_are_preserved(self):
        head = [*arm(100, 35), Timing("timeout"), Timing("error", 3.0)]
        report = assess_latency(arm(100, 37), head, seed=11)
        self.assertEqual(report["failures"]["head"], {"error": 1, "timeout": 1})
        self.assertEqual(report["measured_pairs"], 30)
        # Dropping the failed requests must not turn them into a clean result.
        self.assertEqual(report["status"], "uncertain")

    def test_invalid_input(self):
        for build in (
            lambda: Timing("slow", 1),
            lambda: Timing("ok"),
            lambda: Timing("ok", 0),
            lambda: assess_latency(arm(1), arm(1, 36), seed=1),
            lambda: assess_latency(arm(1), arm(1), seed=1, endpoint="p99"),
        ):
            with self.assertRaises(ValueError):
                build()


if __name__ == "__main__":
    unittest.main()
