import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from evals.lab.workloads import run_lab_with_evidence
from packages.cli.__main__ import main
from tests.repositories import BUNDLE


class CLITests(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        original = Path.cwd()
        self.addCleanup(os.chdir, original)
        os.chdir(workspace.name)

    def call(self, *args):
        output = StringIO()
        errors = StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = main(list(args))
        return code, output.getvalue(), errors.getvalue()

    def test_workload_prints_what_an_operator_registers(self):
        code, output, errors = self.call("workload", str(BUNDLE))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["kind"], "guest")
        self.assertRegex(errors, r"^bundle digest: [0-9a-f]{64}\n$")
        self.assertNotIn("Synthetic ticket", output)
        self.assertEqual(self.call("workload", "missing")[0], 3)

    def test_compare_replay_and_exports(self):
        code, summary, errors = self.call("compare", "--demo", "--case", "orders-20")
        self.assertEqual((code, errors), (1, ""))
        self.assertIn("1 -> 21", summary)
        run_id = summary.splitlines()[0].split()[1]

        code, report, _ = self.call("export", run_id)
        original = json.loads(report)
        self.assertEqual(code, 0)
        self.assertEqual(original["report"]["coverage"], {"required": 2, "observed": 2})
        self.assertEqual(original["manifest"]["cases"], ["orders-20"])
        self.assertIsNone(original["parent_id"])

        code, summary, _ = self.call("replay", run_id, "--case", "orders-20")
        self.assertEqual(code, 1)
        replay_id = summary.splitlines()[0].split()[1]
        self.assertNotEqual(run_id, replay_id)
        replay = json.loads(self.call("export", replay_id)[1])
        self.assertEqual(replay["parent_id"], run_id)
        self.assertEqual(replay["comparison_sha256"], original["comparison_sha256"])
        self.assertEqual(replay["report"]["measurements"], original["report"]["measurements"])
        self.assertEqual(json.loads(self.call("export", run_id)[1]), original)

        code, markdown, _ = self.call("export", run_id, "--format", "markdown")
        self.assertEqual(code, 0)
        self.assertIn("orders-20 | sql.select.count | 1 | 21 | 20 | 3", markdown)
        code, generated, _ = self.call("export", run_id, "--format", "pytest", "--case", "orders-20")
        self.assertEqual(code, 0)
        module = {}
        exec(compile(generated, "<generated pytest>", "exec"), module)
        with self.assertRaises(AssertionError):
            module["test_proofmerge_regression"]()
        base, _, _ = run_lab_with_evidence("orders-20")
        with patch.dict(module, {"run_lab_with_evidence": lambda _: (base, base, {})}):
            module["test_proofmerge_regression"]()

    def test_demo_rejects_revision_options_without_writing_evidence(self):
        options = [("--repo", "."), ("--workload", "bundle"), ("--intervention", "fix")]
        for flag, value in [*options, ("--base", "a"), ("--head", "b"), ("--mode", "merge-base"), ("--case", "")]:
            with self.subTest(flag=flag):
                code, output, errors = self.call("compare", "--demo", flag, value)
                self.assertEqual((code, output), (3, ""))
                self.assertIn(flag if flag != "--case" else "case", errors)
        runs = Path(".proofmerge/runs")
        self.assertFalse(runs.exists())

        _, summary, _ = self.call("compare", "--demo", "--case", "orders-empty")
        run_id = summary.split()[1]
        for flag, value in options:
            with self.subTest(replay=flag):
                code, output, errors = self.call("replay", run_id, "--case", "orders-empty", flag, value)
                self.assertEqual((code, output), (3, ""))
                self.assertIn(flag, errors)
        self.assertEqual(list(runs.iterdir()), [runs / run_id])

    def test_installed_demo_controls_include_legitimate_multiple_attempts(self):
        for case in ("orders-empty", "support-vote"):
            with self.subTest(case=case):
                code, summary, errors = self.call("compare", "--demo", "--case", case)
                self.assertEqual((code, errors), (0, ""))
                self.assertTrue(summary.startswith("pass "))

    def test_required_case_absent_from_both_arms_remains_inconclusive(self):
        orders_base, orders_head, orders = run_lab_with_evidence("orders-empty")
        support_base, support_head, support = run_lab_with_evidence("support-vote")
        partial = (orders_base + support_base, orders_head + support_head, orders | support)
        with patch("evals.lab.workloads.run_lab_with_evidence", return_value=partial):
            code, summary, _ = self.call("compare", "--demo")
        self.assertEqual(code, 2)
        run_id = summary.splitlines()[0].split()[1]
        report = json.loads(self.call("export", run_id)[1])["report"]
        self.assertEqual(report["coverage"], {"required": 20, "observed": 4})

    def test_missing_and_changed_evidence_are_reported(self):
        missing = "04133a3f-ee2a-45d7-ba99-b92b424cb57c"
        code, _, errors = self.call("export", missing)
        self.assertEqual(code, 3)
        self.assertIn("inaccessible", errors)

        _, summary, _ = self.call("compare", "--demo", "--case", "orders-20")
        run_id = summary.splitlines()[0].split()[1]
        report = Path(".proofmerge", "runs", run_id, "report.json")
        report.write_text(report.read_text().replace('"verdict":"fail"', '"verdict":"pass"'))
        code, _, errors = self.call("export", run_id)
        self.assertEqual(code, 3)
        self.assertIn("invalid schema or digest", errors)

    def test_init_preserves_existing_policy_and_revision_mode_fails_closed(self):
        policy = Path("proofmerge-policy.json")
        self.assertEqual(self.call("init")[0], 0)
        self.assertEqual(json.loads(policy.read_text())["schema"], 1)
        policy.write_text("preserve me")
        self.assertEqual(self.call("init")[0], 0)
        self.assertEqual(policy.read_text(), "preserve me")
        self.assertEqual(self.call("compare", "--demo")[0], 3)
        policy.unlink()
        code, _, errors = self.call("compare", "--base", "main", "--head", "HEAD")
        self.assertEqual(code, 3)
        self.assertIn("need --base, --head and --workload", errors)
