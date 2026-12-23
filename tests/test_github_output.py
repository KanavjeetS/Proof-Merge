import unittest

try:
    import httpx  # noqa: F401
    import jwt  # noqa: F401
except ModuleNotFoundError:
    raise unittest.SkipTest("The worker dependencies are not installed") from None

from services.worker.check_output import code, final_fields, queued_fields
from services.worker.github import OUTPUT_LIMIT

HOSTILE = "x`@octocat <img src=y> [a](http://evil) |\n# heading\u202e"


def run(state="complete", verdict="pass", enforcement="advisory", **extra):
    return {
        "state": state, "verdict": verdict, "enforcement": enforcement, "reason_code": None, "coverage": None,
        "missingness": None, "base_sha": "a" * 40, "head_sha": "b" * 40, "target_sha": "c" * 40, **extra,
    }


class CheckOutputTests(unittest.TestCase):
    def test_every_row_of_the_decision_table(self):
        rows = [
            ("complete", "pass", "success", "success"),
            ("complete", "fail", "neutral", "failure"),
            ("complete", "inconclusive", "neutral", "failure"),
            ("failed", "inconclusive", "neutral", "failure"),
            ("cancelled", None, "cancelled", "cancelled"),
            ("superseded", None, "cancelled", "cancelled"),
        ]
        for state, verdict, advisory, enforced in rows:
            for mode, expected in (("advisory", advisory), ("enforced", enforced)):
                with self.subTest(state=state, verdict=verdict, mode=mode):
                    fields = final_fields(run(state, verdict, mode), [])
                    self.assertEqual((fields["status"], fields["conclusion"]), ("completed", expected))

    def test_a_withdrawn_pass_is_never_a_success(self):
        for mode in ("advisory", "enforced"):
            fields = final_fields(run(enforcement=mode), [], superseded=True)
            self.assertEqual(fields["conclusion"], "cancelled")
            self.assertNotIn("success", fields["output"]["summary"])

    def test_incomplete_runs_state_why_and_coverage(self):
        fields = final_fields(run(
            verdict="inconclusive", reason_code="evidence_incomplete", coverage={"required": 4, "observed": 3},
            missingness=[{"case": "orders-20", "metric": "sql.select.count", "reason": "missing_pairs"}],
        ), [])
        summary = fields["output"]["summary"]
        for expected in ("Why this is incomplete", "`evidence_incomplete`", "`3` of `4`", "`missing_pairs`", "a" * 40):
            self.assertIn(expected, summary)

    def test_untrusted_text_stays_inside_one_code_span(self):
        rendered = code(HOSTILE)
        self.assertTrue(rendered.startswith("`") and rendered.endswith("`"))
        self.assertEqual(rendered.count("`"), 2)
        self.assertNotIn("\n", rendered)
        self.assertNotIn("\u202e", rendered)
        self.assertNotIn(" |", rendered.replace("\\|", ""))
        self.assertLessEqual(len(code("y" * 500)), 130)
        finding = {"case": HOSTILE, "metric": "@team", "base": 1, "head": 21, "maximum": 3, "minimum_increase": 2}
        summary = final_fields(run(verdict="fail", reason_code="budget_exceeded"), [finding])["output"]["summary"]
        self.assertEqual(summary.count("`") % 2, 0)
        for line in summary.splitlines():
            outside = "".join(line.split("`")[::2])
            for token in ("@", "<", "](", "http"):
                self.assertNotIn(token, outside)

    def test_output_is_bounded_without_breaking_markup(self):
        entry = {"case": "c" * 500, "metric": "m" * 500, "reason": "r" * 500}
        finding = {name: "z" * 500 for name in ("case", "metric", "base", "head", "maximum", "minimum_increase")}
        summary = final_fields(run(verdict="fail"), [finding] * 500)["output"]["summary"]
        self.assertLessEqual(len(summary), OUTPUT_LIMIT)
        self.assertIn("450 more findings", summary)
        summary = final_fields(run(verdict="inconclusive", missingness=[entry] * 500), [])["output"]["summary"]
        self.assertLessEqual(len(summary), OUTPUT_LIMIT)
        self.assertEqual(queued_fields(run())["status"], "queued")
