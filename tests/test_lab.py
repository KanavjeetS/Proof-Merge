import unittest
from unittest.mock import patch

from evals.lab.workloads import CASES, run_lab_with_evidence
from packages.adapters.model import FixtureGateway, MissingReply
from packages.adapters.sql import SqlReadCounter


def _samples(observations, case, metric):
    return next(
        observation.samples
        for observation in observations
        if observation.case == case and observation.metric == metric
    )


class LabTests(unittest.TestCase):
    def test_all_paired_http_fixtures(self):
        expected = {
            "orders-1": (1, 2),
            "orders-5": (1, 6),
            "orders-20": (1, 21),
            "orders-100": (1, 101),
            "orders-empty": (1, 1),
            "orders-page": (1, 6),
            "support-duplicate": (1, 2),
            "support-vote": (2, 2),
            "support-retry": (2, 2),
            "support-timeout": (1, 1),
        }
        self.assertEqual(CASES, tuple(expected))
        base, head, evidence = run_lab_with_evidence()

        for case, counts in expected.items():
            with self.subTest(case=case):
                metric = (
                    "sql.select.count"
                    if case.startswith("orders-")
                    else "inference.attempt.count"
                )
                self.assertEqual(_samples(base, case, metric), (counts[0],) * 3)
                self.assertEqual(_samples(head, case, metric), (counts[1],) * 3)
                self.assertEqual(_samples(base, case, "http.oracle.failures"), (0,) * 3)
                self.assertEqual(_samples(head, case, "http.oracle.failures"), (0,) * 3)
        self.assertEqual(
            evidence["orders-20"]["pair_order"],
            [["base", "head"], ["head", "base"], ["base", "head"]],
        )
        self.assertEqual(
            sorted(evidence["orders-20"]["head"][0]["sql_fingerprints"].values()),
            [1, 20],
        )
        self.assertEqual(evidence["orders-page"]["offset"], 3)
        duplicate = evidence["support-duplicate"]["head"][0]
        self.assertEqual(
            [item["reason"] for item in duplicate["attempts"]], ["initial", "repeat"]
        )
        self.assertIsNone(duplicate["estimated_cost"])
        self.assertIsNone(duplicate["billed_attempts"])
        self.assertEqual(
            [
                item["reason"]
                for item in evidence["support-retry"]["head"][0]["attempts"]
            ],
            ["initial", "retry"],
        )
        self.assertEqual(
            [
                item["reason"]
                for item in evidence["support-vote"]["head"][0]["attempts"]
            ],
            ["initial", "initial"],
        )
        self.assertEqual(evidence["support-timeout"]["head"][0]["http_status"], 503)

    def test_selecting_case_returns_only_its_observations(self):
        base, head, evidence = run_lab_with_evidence("orders-20")
        self.assertEqual([observation.case for observation in base], ["orders-20"] * 2)
        self.assertEqual([observation.case for observation in head], ["orders-20"] * 2)
        self.assertEqual(list(evidence), ["orders-20"])
        with self.assertRaises(ValueError):
            run_lab_with_evidence("absent")

    @patch("evals.lab.orders.observe_json", return_value=None)
    def test_transport_failure_yields_missing_required_observations(self, _):
        base, head, evidence = run_lab_with_evidence("orders-20")
        for observations in (base, head):
            self.assertTrue(all(row.samples == (None,) * 3 for row in observations))
        self.assertEqual(evidence["orders-20"]["head"][0]["oracle"], "missing")

    @patch("evals.lab.orders.observe_json", return_value=(200, {"orders": []}))
    def test_oracle_rejects_semantically_wrong_results(self, _):
        base, _, evidence = run_lab_with_evidence("orders-20")
        self.assertEqual(_samples(base, "orders-20", "sql.select.count"), (None,) * 3)
        self.assertEqual(_samples(base, "orders-20", "http.oracle.failures"), (1,) * 3)
        self.assertEqual(evidence["orders-20"]["base"][0]["oracle"], "invariants")

    def test_sql_fingerprints_hide_bound_values(self):
        counter = SqlReadCounter()
        counter.record("INSERT INTO t VALUES (10)")
        counter.record("SELECT a FROM t WHERE x = 'O''Malley' AND b = 123")
        counter.record("SELECT a FROM t WHERE x = 'anonymous' AND b = 456")
        self.assertEqual(list(counter.counts.values()), [2])
        self.assertEqual(len(next(iter(counter.counts))), 64)

    def test_unknown_gateway_attempt_fails_closed(self):
        with self.assertRaises(MissingReply):
            FixtureGateway({}).call("classify")
