import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path

from evals.scoring import lab
from evals.scoring.__main__ import main
from evals.scoring.registry import Claim, freeze_entry, parse_benchmark, runner_view
from evals.scoring.score import CaseRun, exit_code, score
from packages.core.canonical import digest
from packages.core.policy import DEFAULT_POLICY, MODEL_ATTEMPTS, ORACLE_FAILURES, SQL_READS

MORE_SQL = Claim(SQL_READS, "increase")


def documents(*specs):
    """Build a registry and labels from (case id, stratum) or (case id, stratum, case overrides)."""
    cases, labels = [], []
    for spec in specs:
        name, stratum = spec[:2]
        overrides = spec[2] if len(spec) > 2 else {}
        fault = stratum not in ("clean_control", "missing_data", "cancelled", "failed_run")
        verdict = "fail" if fault else "pass" if stratum == "clean_control" else "inconclusive"
        cases.append({
            "id": name, "repository": "synthetic", "licence": "internal", "revisions": {"base": "a", "head": "b"},
            "seed": 1, "fixture_sha256": "0" * 64, "environment": {"database": "sqlite"}, "oracle": "http 1",
            "required_telemetry": [SQL_READS], "thresholds": {SQL_READS: {"maximum": 3, "minimum_increase": 2}},
            "split": "holdout", "supported": True, **overrides.get("case", {}),
        })
        labels.append({
            "id": name,
            "expected_outcome": {
                "verdict": verdict,
                "findings": [{"metric": SQL_READS, "direction": "increase"}] if fault else [],
            },
            "relevant_component": "SELECT items" if fault else None,
            "reference_fix": "Join the item rows" if fault else None,
            "bug_family": f"family-{name}", "stratum": stratum, **overrides.get("label", {}),
        })
    head = {"schema": 1, "benchmark_id": "unit", "version": 1}
    registry = {**head, "description": "unit", "policy_sha256": digest(DEFAULT_POLICY), "cases": cases}
    return registry, {**head, "cases": labels}


def benchmark(*specs):
    return parse_benchmark(*documents(*specs))


def flagged(name, *components, claims=(MORE_SQL,)):
    return CaseRun(name, "fail", frozenset(claims), components or ("SELECT items",))


def clean(name, verdict="pass"):
    return CaseRun(name, verdict, frozenset(), ())


def counts(card, name):
    return card["metrics"][name]["numerator"], card["metrics"][name]["denominator"]


class ScoringTests(unittest.TestCase):
    def test_hand_computed_scorecard(self):
        frozen = benchmark(
            ("hit", "query_growth"), ("wrong", "query_growth"), ("silent", "query_growth"),
            ("open", "query_growth"), ("ok", "clean_control"), ("noisy", "clean_control"),
            ("unsure", "clean_control"), ("absent", "clean_control"),
        )
        run = [
            flagged("hit"),
            flagged("wrong", claims=(Claim(SQL_READS, "decrease"),)),
            clean("silent"),
            clean("open", "inconclusive"),
            clean("ok"),
            flagged("noisy"),
            clean("unsure", "inconclusive"),
        ]
        card = score(frozen, "holdout", [run])
        # Claims: hit is true, wrong direction and the noisy control are false.
        self.assertEqual(counts(card, "precision"), (1, 3))
        # Faults: only "hit" is detected. Wrong direction, silent and unresolved are misses.
        self.assertEqual(counts(card, "recall"), (1, 4))
        self.assertEqual(counts(card, "case_precision"), (1, 2))
        self.assertEqual(counts(card, "false_positive_rate"), (1, 2))
        self.assertEqual(counts(card, "coverage"), (5, 8))
        self.assertEqual(counts(card, "top3_cause"), (2, 4))
        self.assertEqual(card["incomplete_controls"], 2)
        self.assertEqual(
            card["unresolved"], {"absent": "no_result", "open": "abstained", "unsure": "abstained"}
        )
        self.assertEqual(card["gates"]["precision"]["status"], "not_met")
        self.assertEqual(exit_code(card), 1)

    def test_repeats_never_add_samples_and_duplicate_claims_count_once(self):
        frozen = benchmark(("hit", "query_growth"), ("ok", "clean_control"))
        run = [flagged("hit"), flagged("hit"), clean("ok")]
        card = score(frozen, "holdout", [run, run, run])
        self.assertEqual(card["runs"], 3)
        for name in ("precision", "recall", "false_positive_rate", "reproducibility"):
            self.assertEqual(card["metrics"][name]["denominator"], 1, name)
        self.assertEqual(card["enforcement"]["independent_controls"], 1)

    def test_conflicting_repeats_are_unresolved(self):
        frozen = benchmark(("hit", "query_growth"), ("ok", "clean_control"))
        card = score(frozen, "holdout", [[flagged("hit"), clean("ok")], [clean("hit"), flagged("ok")]])
        self.assertEqual(card["unresolved"], {"hit": "conflicting_repeats", "ok": "conflicting_repeats"})
        self.assertEqual(counts(card, "recall"), (0, 1))
        self.assertEqual(counts(card, "top3_cause"), (0, 1))
        self.assertEqual(counts(card, "precision"), (0, 1))
        self.assertEqual(counts(card, "reproducibility"), (0, 2))
        self.assertEqual(card["metrics"]["false_positive_rate"]["value"], None)
        self.assertEqual(card["gates"]["false_positive_rate"]["status"], "undefined")

    def test_cause_must_rank_among_the_first_three(self):
        frozen = benchmark(("third", "query_growth"), ("fourth", "query_growth"))
        card = score(frozen, "holdout", [[
            flagged("third", "x", "y", "SELECT items"),
            flagged("fourth", "x", "y", "z", "SELECT items"),
        ]])
        self.assertEqual(counts(card, "top3_cause"), (1, 2))

    def test_no_results_leave_ratios_undefined(self):
        card = score(benchmark(("ok", "clean_control")), "holdout", [])
        self.assertIsNone(card["metrics"]["precision"]["value"])
        self.assertIsNone(card["metrics"]["precision"]["wilson_95"])
        self.assertEqual(card["gates"]["precision"]["status"], "undefined")
        self.assertEqual(card["gates"]["coverage"]["status"], "not_met")

    def test_unreplayed_findings_leave_reproducibility_undefined(self):
        card = score(benchmark(("hit", "query_growth")), "holdout", [[flagged("hit")]])
        self.assertEqual(card["gates"]["reproducibility"]["status"], "undefined")
        self.assertEqual(card["unreplayed_claims"], 1)

    def test_unsupported_and_failure_cases_stay_outside_the_ratios(self):
        frozen = benchmark(
            ("slow", "latency", {"case": {"supported": False}}),
            ("gap", "missing_data"), ("stopped", "cancelled"), ("broken", "failed_run"),
        )
        card = score(frozen, "holdout", [[flagged("slow"), clean("gap", "inconclusive"), clean("stopped"),
                                          flagged("extra")]])
        self.assertEqual(card["unsupported"], {"slow": "latency"})
        self.assertEqual(card["failure_modes"], {"broken": "no_result", "gap": "handled", "stopped": "false_pass"})
        self.assertEqual(counts(card, "coverage"), (0, 0))
        self.assertEqual(card["unlisted_results"], ["extra"])
        self.assertIn("latency", card["unmeasured_strata"])
        self.assertIn("a missing-data, cancelled or failed-run case passed", card["enforcement"]["blockers"])
        self.assertEqual(exit_code(card), 1)

    def test_enforcement_and_exit_codes(self):
        specs = [(f"ok-{index}", "clean_control") for index in range(100)]
        specs.append(("hit", "query_growth"))
        frozen = benchmark(*specs)
        run = [flagged("hit"), *(clean(f"ok-{index}") for index in range(100))]
        card = score(frozen, "holdout", [run, run])
        self.assertEqual(card["gates"]["enforcement"]["status"], "met")
        self.assertEqual(exit_code(card), 0)
        self.assertEqual(exit_code(score(frozen, "holdout", [run])), 2)
        short = score(frozen, "holdout", [run[:-1], run[:-1]])
        self.assertIn("1 required controls are unresolved", short["enforcement"]["blockers"])
        # Two false positives in 100 give a Wilson upper bound of about 7%.
        noisy = [*run[:-2], flagged("ok-98"), flagged("ok-99")]
        card = score(frozen, "holdout", [noisy, noisy])
        self.assertEqual(card["gates"]["false_positive_rate"]["status"], "met")
        self.assertEqual(card["gates"]["enforcement"]["status"], "not_met")

    def test_derivative_controls_are_not_independent(self):
        family = {"label": {"bug_family": "shared"}}
        frozen = benchmark(
            ("hit", "query_growth", family), ("small", "clean_control", family),
            ("one", "clean_control", {"label": {"bug_family": "twin"}}),
            ("two", "clean_control", {"label": {"bug_family": "twin"}}),
        )
        card = score(frozen, "holdout", [[flagged("hit"), clean("small"), clean("one"), clean("two")]])
        self.assertEqual(card["cases"]["clean_controls"], 3)
        self.assertEqual(card["enforcement"]["independent_controls"], 1)


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.registry, self.labels = documents(("hit", "query_growth"), ("ok", "clean_control"))

    def rejects(self, message, change):
        registry, labels = copy.deepcopy((self.registry, self.labels))
        change(registry, labels)
        with self.assertRaisesRegex(ValueError, message):
            parse_benchmark(registry, labels)

    def test_runner_view_holds_no_labels(self):
        view = json.dumps(runner_view(self.registry, self.labels))
        for secret in ("expected_outcome", "relevant_component", "reference_fix", "bug_family", "stratum",
                       "Join the item rows", "SELECT items"):
            self.assertNotIn(secret, view)

    def test_leaks_are_rejected(self):
        self.rejects("leaked", lambda r, _: r["cases"][0].update(reference_fix="x"))
        self.rejects("leaked", lambda r, _: r["cases"][0]["environment"].update(stratum="query_growth"))
        self.rejects("leaked", lambda r, _: r["cases"][0].update(oracle="expects: Join the item rows"))

    def test_strict_contract(self):
        self.rejects("unknown fields", lambda r, _: r["cases"][0].update(note="x"))
        self.rejects("missing licence", lambda r, _: r["cases"][0].pop("licence"))
        self.rejects("case ids must be unique", lambda r, _: r["cases"].append(r["cases"][0]))
        self.rejects("exactly one label", lambda _, labels: labels["cases"].pop())
        self.rejects("verdict", lambda _, labels: labels["cases"][1]["expected_outcome"].update(verdict="fail"))
        self.rejects("requiring its telemetry", lambda _, labels: labels["cases"][0]["expected_outcome"].update(
            findings=[{"metric": MODEL_ATTEMPTS, "direction": "increase"}]))
        self.rejects("thresholds", lambda r, _: r["cases"][0]["thresholds"].update(
            {ORACLE_FAILURES: {"maximum": 0, "minimum_increase": 1}}))

    def test_bug_family_stays_in_one_split(self):
        def change(registry, labels):
            registry["cases"][1]["split"] = "development"
            labels["cases"][1]["bug_family"] = "family-hit"

        self.rejects("two splits", change)


class CliTests(unittest.TestCase):
    """Uses real lab artifacts, so the loader and the recomputed verdicts are exercised."""

    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.root = Path(temporary.name)
        cls.results = cls.root / "results"
        first = lab.run_once(cls.results, None)
        lab.run_once(cls.results, first)
        cls.registry = json.loads((lab.REGISTRY / "lab-registry.json").read_text())
        cls.labels = json.loads((lab.REGISTRY / "lab-labels.json").read_text())

    def invoke(self, results=None, registry=None, labels=None, ledger=None, extra=()):
        registry, labels = registry or self.registry, labels or self.labels
        ledger = ledger or {"schema": 1, "benchmarks": {
            registry["benchmark_id"]: {str(registry["version"]): freeze_entry(registry, labels)}}}
        directory = Path(tempfile.mkdtemp(dir=self.root))
        for name, document in (("registry", registry), ("labels", labels), ("frozen", ledger)):
            (directory / f"{name}.json").write_text(json.dumps(document))
        arguments = ["--registry", str(directory / "registry.json"), "--labels", str(directory / "labels.json"),
                     "--results", str(results or self.results), *extra]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(arguments)
        return code, out.getvalue(), err.getvalue()

    def test_lab_score_is_honest_about_enforcement(self):
        code, out, _ = self.invoke(extra=("--format", "json"))
        card = json.loads(out)
        self.assertEqual(code, 1)
        self.assertEqual(counts(card, "recall"), (5, 5))
        self.assertEqual(counts(card, "false_positive_rate"), (0, 5))
        self.assertEqual(counts(card, "reproducibility"), (5, 5))
        self.assertEqual(card["enforcement"]["independent_controls"], 3)
        self.assertEqual(
            {name for name, gate in card["gates"].items() if gate["status"] != "met"}, {"enforcement"}
        )
        self.assertIn("retry_amplification", card["unmeasured_strata"])

    def test_frozen_inputs(self):
        ledger = json.loads((lab.REGISTRY / "frozen.json").read_text())
        changed = {**self.registry, "policy_sha256": "1" * 64}
        code, _, err = self.invoke(registry=changed, ledger=ledger)
        self.assertEqual(code, 3)
        self.assertIn("policy changed", err)
        relabelled = copy.deepcopy(self.labels)
        relabelled["cases"][1]["reference_fix"] = "Something else"
        code, _, err = self.invoke(labels=relabelled, ledger=ledger)
        self.assertEqual(code, 3)
        self.assertIn("new benchmark version", err)
        code, _, err = self.invoke(ledger={"schema": 1, "benchmarks": {}})
        self.assertEqual((code, "has not been frozen" in err), (3, True))

    def test_exit_codes_for_incomplete_and_invalid_input(self):
        empty = self.root / "empty"
        empty.mkdir()
        # Nothing to score still fails coverage and enforcement.
        self.assertEqual(self.invoke(results=empty)[0], 1)
        self.assertEqual(self.invoke(results=self.root / "nowhere")[0], 3)
        broken = self.root / "broken" / "00000000-0000-0000-0000-000000000000"
        broken.mkdir(parents=True)
        (broken / "report.json").write_text("{}")
        self.assertEqual(self.invoke(results=broken.parent)[0], 3)
        with self.assertRaises(SystemExit) as raised, contextlib.redirect_stderr(io.StringIO()):
            main(["--registry", "x"])
        self.assertEqual(raised.exception.code, 3)

    def test_runs_against_other_revisions_are_invalid(self):
        registry = copy.deepcopy(self.registry)
        registry["cases"][0]["revisions"]["head"] = "another"
        code, _, err = self.invoke(registry=registry)
        self.assertEqual(code, 3)
        self.assertIn("different revisions", err)

    def test_lab_command_and_committed_registry(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(lab.main(), 1)
        self.assertIn("## Enforcement gate: not_met", out.getvalue())
        self.assertIn("not external validation", out.getvalue())


if __name__ == "__main__":
    unittest.main()
