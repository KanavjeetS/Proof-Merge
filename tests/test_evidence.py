import copy
import unittest

from evals.lab.workloads import lab_descriptor, lab_evidence
from packages.core.canonical import canonical_json, parse_json_object
from packages.core.evidence import evaluate, parse_evidence
from packages.core.fields import ContractError
from packages.core.policy import DEFAULT_POLICY, MODEL_ATTEMPTS, ORACLE_FAILURES, SQL_READS, decide, parse_policy
from packages.core.workload import parse_descriptor, parse_workload

ORDERS = ("orders-20",)
DUPLICATE = ("support-duplicate",)


def descriptor(cases, **changes):
    return parse_descriptor({**lab_descriptor(cases), **changes})


class EvaluationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.orders = lab_evidence("a" * 64, "orders-20")
        cls.duplicate = lab_evidence("a" * 64, "support-duplicate")

    def evaluate(self, document, workload):
        return evaluate(parse_evidence(document), DEFAULT_POLICY, workload)

    def samples(self, document, arm, metric, samples):
        for item in document["observations"][arm]:
            if item["metric"] == metric:
                item["samples"] = samples

    def head_like_base(self):
        document = copy.deepcopy(self.orders)
        document["observations"]["head"] = copy.deepcopy(document["observations"]["base"])
        document["cases"]["orders-20"]["head"] = copy.deepcopy(document["cases"]["orders-20"]["base"])
        return document

    def test_violation_names_the_first_divergent_operation(self):
        report = self.evaluate(self.orders, descriptor(ORDERS))
        self.assertEqual(report["verdict"], "fail")
        finding = report["findings"][0]
        self.assertEqual((finding["base"], finding["head"], finding["input_size"]), (1, 21, 20))
        self.assertEqual(finding["first_divergence"]["operation"], "SELECT items")
        self.assertEqual(finding["cause_status"], "hypothesis")

    def test_supplemental_telemetry_cannot_pass_unless_the_workload_accepts_it(self):
        document = self.head_like_base()
        self.assertEqual(self.evaluate(document, descriptor(ORDERS))["verdict"], "pass")
        document["cases"]["orders-20"]["sources"][SQL_READS]["completeness"] = "supplemental"
        self.assertEqual(self.evaluate(document, descriptor(ORDERS))["verdict"], "inconclusive")
        accepted = descriptor(ORDERS, accept_in_process_telemetry=True)
        self.assertEqual(self.evaluate(document, accepted)["verdict"], "pass")
        document["cases"]["orders-20"]["sources"][SQL_READS]["completeness"] = "missing"
        self.assertEqual(self.evaluate(document, accepted)["verdict"], "inconclusive")

    def test_absent_required_case_and_truncated_pairs_are_inconclusive(self):
        report = self.evaluate(self.orders, descriptor(("orders-20", "orders-5")))
        self.assertEqual(report["verdict"], "fail")
        self.assertEqual({gap["case"] for gap in report["missingness"]}, {"orders-5"})
        document = self.head_like_base()
        self.samples(document, "head", SQL_READS, [1, 1])
        self.assertEqual(self.evaluate(document, descriptor(ORDERS))["verdict"], "inconclusive")

    def test_oracle_failing_on_both_revisions_never_passes(self):
        document = self.head_like_base()
        for arm in ("base", "head"):
            self.samples(document, arm, ORACLE_FAILURES, [1, 1, 1])
            for attempt in document["cases"]["orders-20"][arm]:
                attempt["oracle"] = "invariants"
        report = self.evaluate(document, descriptor(ORDERS))
        self.assertEqual(report["verdict"], "inconclusive")
        self.assertIn("baseline_failing", {gap["reason"] for gap in report["missingness"]})

    def test_samples_must_match_their_attempts(self):
        def wrong_answer(attempts):
            attempts[1]["oracle"] = "status"

        def more_reads(attempts):
            attempts[2]["sql"][0]["calls"] += 50

        for change in (list.clear, list.pop, wrong_answer, more_reads):
            with self.subTest(change=change.__name__):
                document = self.head_like_base()
                change(document["cases"]["orders-20"]["head"])
                with self.assertRaisesRegex(ContractError, "does not match its attempts"):
                    parse_evidence(document)

    def test_a_policy_cannot_allow_wrong_answers(self):
        for change in ({"maximum": 1}, {"minimum_increase": 2}):
            document = copy.deepcopy(DEFAULT_POLICY)
            document["budgets"][ORACLE_FAILURES].update(change)
            with self.subTest(change=change), self.assertRaisesRegex(ContractError, "wrong answers"):
                parse_policy(document)

    def test_measurements_outside_the_workload_are_rejected(self):
        with self.assertRaisesRegex(ContractError, "outside the approved workload"):
            self.evaluate(self.orders, descriptor(DUPLICATE))

    def test_malformed_evidence_is_rejected(self):
        def change(path, value):
            document = copy.deepcopy(self.orders)
            target = document
            for part in path[:-1]:
                target = target[part]
            target[path[-1]] = value
            return document

        attempt = ("cases", "orders-20", "head", 0)
        invalid = [
            change(("schema",), 2),
            change(("schema",), True),
            change(("verdict",), "pass"),
            change(("comparison_digest",), "A" * 64),
            change(("observations", "head", 0, "samples"), [1, 1, 1, 1]),
            change(("observations", "head", 0, "samples"), [-1]),
            change(("observations", "head", 1), self.orders["observations"]["head"][0]),
            change((*attempt, "headers"), {}),
            change((*attempt, "sql", 0, "operation"), "SELECT * FROM users WHERE id = 7"),
            change((*attempt, "pair"), 2),
        ]
        for document in invalid:
            with self.subTest(document=str(document)[:80]), self.assertRaises(ContractError):
                parse_evidence(document)

    def test_simulated_cost_requires_rates_and_known_usage(self):
        rates = {"uncached_input": "1", "cached_read": "0.1", "cache_write": "1", "output": "2"}
        card = {"model": "fixture-classifier-v1", "region": "none", "billing_tier": "fixture",
                "as_of": "2026-12-01", "usd_per_million": rates}
        unpriced = self.evaluate(self.duplicate, descriptor(DUPLICATE))["usage"]["head"]
        self.assertEqual((unpriced["attempts"], unpriced["total_nano_usd"]), (6, None))
        priced = self.evaluate(self.duplicate, descriptor(DUPLICATE, pricing=[card]))["usage"]
        # 20 uncached x 1000 + 100 cached x 100 + 5 output x 2000 = 40,000 nano-USD per attempt.
        self.assertEqual(priced["base"]["total_nano_usd"], 120_000)
        self.assertEqual(priced["head"]["total_nano_usd"], 240_000)
        self.assertEqual(priced["head"]["per_success_nano_usd"], "80000")
        self.assertEqual(priced["head"]["provenance"], "simulated")

    def test_intervention_needs_control_quality_and_holdout(self):
        cases = ("support-duplicate", "support-vote")
        first, second = (lab_evidence("a" * 64, case) for case in cases)
        document = copy.deepcopy(first)
        for arm in ("base", "head"):
            document["observations"][arm] += second["observations"][arm]
        document["cases"] |= second["cases"]
        workload = lab_descriptor(cases)
        workload["cases"][1]["holdout"] = True

        def trial(changed, control, quality=0, vote=2):
            def arm(count):
                return [
                    {"case": "support-duplicate", "metric": MODEL_ATTEMPTS, "samples": [count] * 3},
                    {"case": "support-duplicate", "metric": ORACLE_FAILURES, "samples": [quality] * 3},
                    {"case": "support-vote", "metric": MODEL_ATTEMPTS, "samples": [vote] * 3},
                    {"case": "support-vote", "metric": ORACLE_FAILURES, "samples": [0] * 3},
                ]
            return {"key": "restore", "kind": "retry_limit",
                    "observations": {"intervened": arm(changed), "noop": arm(control)}}

        def status(entry, holdout=True):
            workload["cases"][1]["holdout"] = holdout
            document["interventions"] = [entry]
            finding = self.evaluate(document, parse_descriptor(workload))["findings"][0]
            return finding["interventions"][0]["status"], finding["cause_status"]

        self.assertEqual(status(trial(1, 2)), ("supported", "supported"))
        self.assertEqual(status(trial(2, 2)), ("rejected", "rejected"))
        self.assertEqual(status(trial(1, 1)), ("rejected", "rejected"))
        self.assertEqual(status(trial(1, 2, quality=1)), ("rejected", "rejected"))
        self.assertEqual(status(trial(1, 2, vote=3)), ("rejected", "rejected"))
        self.assertEqual(status(trial(None, 2)), ("inconclusive", "hypothesis"))
        self.assertEqual(status(trial(1, 2), holdout=False), ("inconclusive", "hypothesis"))


class ContractTests(unittest.TestCase):
    WORKLOAD = {
        "schema": 1, "key": "orders-api", "version": 1, "app": "app.main:app", "database": "postgresql",
        "fixture": "fixture.sql",
        "cases": [{"key": "orders-20", "request": {"method": "GET", "path": "/orders?limit=20"},
                   "expect": {"status": 200, "json": {"orders": []}}, "metrics": [SQL_READS]}],
    }

    def test_workload_always_requires_an_oracle(self):
        self.assertEqual(
            parse_workload(self.WORKLOAD).required(),
            (("orders-20", ORACLE_FAILURES), ("orders-20", SQL_READS)),
        )

    def test_workload_rejects_unsafe_settings(self):
        case = self.WORKLOAD["cases"][0]
        for change in (
            {"env": {"LD_PRELOAD": "x"}},
            {"env": {"DATABASE_URL": "x"}},
            {"fixture": "../fixture.sql"},
            {"app": "os; import x"},
            {"cases": []},
            {"cases": [case, case]},
            {"cases": [{**case, "request": {"method": "GET", "path": "http://169.254.169.254/"}}]},
            {"cases": [{**case, "request": {"method": "GET", "path": "/x\r\nHost: y"}}]},
            {"cases": [{**case, "metrics": [MODEL_ATTEMPTS]}]},
            {"interventions": [{"key": "a", "kind": "code_patch", "env": {"APP_X": "1"}}]},
            {"interventions": [{"key": "a", "kind": "retry_limit", "env": {"APP_X": "1", "APP_Y": "2"}}]},
        ):
            with self.subTest(change=change), self.assertRaises(ContractError):
                parse_workload({**self.WORKLOAD, **change})

    def test_policy_and_decisions(self):
        self.assertEqual(parse_policy(DEFAULT_POLICY)[SQL_READS].maximum, 3)
        with self.assertRaises(ContractError):
            parse_policy({"schema": 1, "budgets": {}})
        expected = {
            ("complete", "pass"): (0, "success", "success"),
            ("complete", "fail"): (1, "neutral", "failure"),
            ("complete", "inconclusive"): (2, "neutral", "failure"),
            ("failed", "inconclusive"): (3, "neutral", "failure"),
            ("cancelled", None): (4, "cancelled", "cancelled"),
            ("superseded", None): (4, "cancelled", "cancelled"),
        }
        for terminal, outcome in expected.items():
            decision = decide(*terminal)
            self.assertEqual((decision.exit_code, decision.advisory, decision.enforced), outcome)
        with self.assertRaises(ValueError):
            decide("running", None)

    def test_json_parsing_is_strict_and_canonical_output_is_stable(self):
        self.assertEqual(canonical_json({"b": 1, "a": "é"}), b'{"a":"\\u00e9","b":1}')
        for data in (b'{"a":1,"a":2}', b'{"a":NaN}', b"[]", b'{"a":' + b"[" * 100_000):
            with self.subTest(data=data[:20]), self.assertRaises(ValueError):
                parse_json_object(data)
