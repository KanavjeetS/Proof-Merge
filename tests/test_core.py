import json
import unittest

from packages.core.compare import Budget, Observation, compare


READS = Budget("sql.select.count", 3, 2, "queries/request")
ATTEMPTS = Budget("model.attempt.count", 1, 1, "attempts/request")


def reads(*samples: int | None, case: str = "orders-20") -> Observation:
    return Observation(case, READS.metric, samples)


class ComparisonTests(unittest.TestCase):
    def test_reproduced_sql_violation_has_paired_evidence(self) -> None:
        result = compare((reads(1, 1, 1),), (reads(21, 21, 21),), (READS,))

        self.assertEqual(result["verdict"], "fail")
        self.assertEqual(result["coverage"], {"required": 1, "observed": 1})
        finding, = result["findings"]
        self.assertEqual((finding["base"], finding["head"], finding["delta"]), (1, 21, 20))
        self.assertEqual(finding["relative_delta"], 20)
        self.assertEqual(finding["sample_size"], 3)
        self.assertEqual(finding["cause_status"], "hypothesis")

    def test_budget_requires_crossing_both_limits_in_each_pair(self) -> None:
        result = compare((reads(1, 3, 1),), (reads(3, 4, 2),), (READS,))

        self.assertEqual(result["verdict"], "pass")
        self.assertEqual(result["measurements"][0]["breaches"], 0)

    def test_mixed_pairs_cannot_yield_pass_or_fail(self) -> None:
        result = compare((reads(1, 1, 1),), (reads(21, 1, 21),), (READS,))

        self.assertEqual(result["verdict"], "inconclusive")
        self.assertEqual(result["coverage"], {"required": 1, "observed": 1})
        self.assertEqual(result["missingness"][0]["reason"], "inconsistent_pairs")

    def test_incomplete_pairs_cannot_yield_pass_or_fail(self) -> None:
        for candidate in (reads(1, 1), reads(21, 21, None), reads(1, 1, 1, 1)):
            with self.subTest(candidate=candidate):
                result = compare((reads(1, 1, 1),), (candidate,), (READS,))
                self.assertEqual(result["verdict"], "inconclusive")
                self.assertEqual(result["coverage"], {"required": 1, "observed": 0})

    def test_required_fail_takes_precedence_over_unrelated_missingness(self) -> None:
        missing_attempts = Observation("support", ATTEMPTS.metric, (None, None, None))
        result = compare(
            (reads(1, 1, 1), missing_attempts),
            (reads(21, 21, 21),),
            (READS, ATTEMPTS),
        )

        self.assertEqual(result["verdict"], "fail")
        self.assertEqual(result["coverage"], {"required": 2, "observed": 1})
        self.assertEqual(result["missingness"][0]["metric"], ATTEMPTS.metric)

    def test_empty_check_selection_is_inconclusive(self) -> None:
        self.assertEqual(compare((), (), ())["verdict"], "inconclusive")
        self.assertEqual(compare((), (), (READS,))["coverage"], {"required": 1, "observed": 0})

    def test_relative_delta_is_undefined_from_zero(self) -> None:
        result = compare((reads(0, 0, 0),), (reads(21, 21, 21),), (READS,))

        self.assertEqual(result["verdict"], "fail")
        self.assertIsNone(result["findings"][0]["relative_delta"])

    def test_duplicates_and_invalid_counts_are_rejected(self) -> None:
        sample = reads(1, 1, 1)
        with self.assertRaisesRegex(ValueError, "Duplicate observation"):
            compare((sample, sample), (sample,), (READS,))
        with self.assertRaisesRegex(ValueError, "Duplicate budget"):
            compare((sample,), (sample,), (READS, READS))
        with self.assertRaisesRegex(ValueError, "nonnegative integers"):
            reads(True, 1, 1)
        with self.assertRaisesRegex(ValueError, "nonnegative integers"):
            reads(-1, 1, 1)

    def test_report_serialization_is_stable_across_input_order(self) -> None:
        base = (reads(0, 0, 0, case="orders-empty"), reads(1, 1, 1))
        head = (reads(0, 0, 0, case="orders-empty"), reads(21, 21, 21))
        first = compare(base, head, (READS, ATTEMPTS))
        second = compare(base[::-1], head[::-1], (ATTEMPTS, READS))

        self.assertEqual(json.dumps(first, allow_nan=False), json.dumps(second, allow_nan=False))
