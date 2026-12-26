"""Exercise frozen input admission against real Git objects and a scripted guest, not Docker."""

import copy
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from evals.scoring.__main__ import score_directory
from evals.scoring.holdout import execute, main, preflight, validate_prepared
from evals.scoring.registry import freeze_entry, load_runner_registry, parse_benchmark, parse_runner_registry
from evals.scoring.score import case_runs
from packages.cli.__main__ import main as cli
from packages.cli.artifacts import load_run
from packages.cli.render import render_markdown
from packages.core.canonical import digest
from packages.core.policy import DEFAULT_POLICY, ORACLE_FAILURES, SQL_READS
from services.runner.comparison import Prepared, Request, compare_revisions, load_bundle
from services.runner.dependencies import parse_lock
from services.runner.docker_driver import GuestStopped
from tests.repositories import BUNDLE, commit, create, git, reference_revision
from tests.test_revision_scoring import ScriptedGuest
from tests.test_scoring import documents


class HoldoutPreflightTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        repo = create(self.root / "repo")
        # An artificial unit-test licence, never a real upstream licence or permission.
        licence = b"Unit test licence bytes"
        self.ids = {side: commit(repo, {**reference_revision(side), "LICENSE": licence}, side)
                    for side in ("base", "head")}
        git(repo, "remote", "add", "origin", "https://github.com/example/fixture.git")
        workload = self.root / "workload"
        workload.mkdir()
        document = json.loads((BUNDLE / "workload.json").read_text())
        document["cases"][0]["holdout"] = True
        (workload / "workload.json").write_text(json.dumps(document))
        (workload / "fixture.sql").write_bytes((BUNDLE / "fixture.sql").read_bytes())
        bundle = load_bundle(workload)
        self.guest = ScriptedGuest()
        request = Request(repo, self.ids["base"], self.ids["head"], DEFAULT_POLICY, bundle, ("orders-1",), mode="explicit")
        self.manifest = Prepared(request, self.guest).manifest
        self.registry, self.labels = documents(("orders-1", "clean_control"))
        frozen = self.registry["cases"][0]
        frozen.update(self.manifest["case_provenance"]["orders-1"],
                      repository=self.manifest["repository"], revisions=self.ids,
                      runtime_sha256=digest(self.manifest["runner"]), licence="MIT",
                      source_licence={"path": "LICENSE", **{f"{side}_sha256": hashlib.sha256(licence).hexdigest()
                                                              for side in ("base", "head")}},
                      required_telemetry=[SQL_READS, ORACLE_FAILURES])
        frozen["thresholds"][ORACLE_FAILURES] = {"maximum": 0, "minimum_increase": 1}
        self.mapping = {"orders-1": {"repo": str(repo), "workload": str(workload)}}
        self.installed = parse_lock(reference_revision("base")["requirements.lock"].decode())

    def plan(self, document=None, mapping=None, policy=None):
        return preflight(parse_runner_registry(document or self.registry), self.mapping if mapping is None else mapping,
                         policy or DEFAULT_POLICY, "holdout", self.installed)

    def write_inputs(self, registry=None):
        registry = registry or self.registry
        ledger = {"schema": 1, "benchmarks": {"unit": {"1": freeze_entry(self.registry, self.labels)}}}
        for name, value in (("registry", registry), ("frozen", ledger), ("policy", DEFAULT_POLICY), ("inputs", self.mapping)):
            (self.root / f"{name}.json").write_text(json.dumps(value))
        return [field for name in ("registry", "frozen", "policy", "inputs")
                for field in (f"--{name}", str(self.root / f"{name}.json"))] + ["--split", "holdout"]

    def test_label_blind_cli_preflight_reads_no_labels_and_runs_no_code(self):
        args = self.write_inputs()
        with patch("evals.scoring.holdout.DockerDriver", side_effect=AssertionError("no Docker")), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(args), 0)
        card = json.loads(out.getvalue())
        self.assertEqual(card["status"], "preflight_only")
        self.assertEqual(card["cases"][0]["source_sha256"], self.manifest["source_sha256"])
        self.assertNotIn(str(self.root), out.getvalue())
        self.assertFalse((self.root / "labels.json").exists())

    def test_preflight_checks_frozen_digest_licence_identity_fixture_and_mapping(self):
        self.write_inputs()
        parsed = load_runner_registry(self.root / "registry.json", self.root / "frozen.json")
        self.assertEqual(list(parsed.cases), ["orders-1"])
        for field, value, expected in (
            ("licence", "unknown", "compatible source licence"),
            ("source_licence", {"path": "LICENSE", "base_sha256": "0" * 64, "head_sha256": "0" * 64}, "licence evidence"),
            ("fixture_sha256", "0" * 64, "fixture"),
            ("repository", "github.com/other/repo", "repository"),
            ("runtime_sha256", None, "SHA-256"),
            ("seed", 1, "seed"),
        ):
            with self.subTest(field=field):
                registry = copy.deepcopy(self.registry)
                registry["cases"][0][field] = value
                with self.assertRaisesRegex(ValueError, expected):
                    self.plan(registry)
        with self.assertRaisesRegex(ValueError, "missing orders-1"):
            self.plan(mapping={})
        leaked = copy.deepcopy(self.registry)
        leaked["cases"][0]["reference_fix"] = "answer"
        with self.assertRaisesRegex(ValueError, "labels leaked"):
            self.plan(leaked)
        self.write_inputs({**self.registry, "description": "changed after freezing"})
        with self.assertRaisesRegex(ValueError, "benchmark version"):
            load_runner_registry(self.root / "registry.json", self.root / "frozen.json")

    def test_execution_rechecks_actual_runtime_and_writes_linked_pair(self):
        plan = self.plan()
        invalid = copy.deepcopy(self.manifest)
        invalid["runner"]["image"] = "another-image"
        with self.assertRaisesRegex(ValueError, "runtime differs"):
            validate_prepared(plan[0], invalid)
        with patch.object(self.guest, "image", return_value="another-image"), patch.object(
            self.guest, "arm", side_effect=AssertionError("must not execute")
        ), self.assertRaisesRegex(ValueError, "runtime differs"):
            execute(plan, self.guest, self.root / "unsafe")
        self.assertFalse((self.root / "unsafe").exists())
        results = self.root / "results"
        receipts = execute(plan, self.guest, results)
        self.assertEqual(len(receipts), 1)
        first, repeat = (load_run(results, receipts[0][key]) for key in ("run", "replay"))
        self.assertEqual(repeat["parent_id"], first["id"])
        self.assertEqual(repeat["comparison_sha256"], first["comparison_sha256"])
        self.assertEqual(self.guest.open, 0)
        card = score_directory(parse_benchmark(self.registry, self.labels), results, "holdout")
        self.assertEqual(card["cases"]["clean_controls"], 1)
        self.assertEqual(card["enforcement"]["independent_controls"], 1)
        self.assertEqual(card["gates"]["enforcement"]["status"], "not_met")

    def test_defect_run_uses_the_normal_replayable_markdown_receipt(self):
        self.guest.behaviour = lambda *_: {"reads": lambda _case: 12 if len(self.guest.started) % 6 in (0, 2, 3) else 1}
        results = self.root / "results"
        receipt = execute(self.plan(), self.guest, results)[0]
        artifact = load_run(results, receipt["run"])
        self.assertEqual(artifact["report"]["verdict"], "fail")
        markdown = render_markdown(artifact)
        self.assertIn(f"replay {artifact['id']} --case orders-1", markdown)
        self.assertIn("1 → 12", markdown)

    def test_holdout_requires_admission_and_recomputes_frozen_binding(self):
        plan = self.plan()
        frozen = parse_benchmark(self.registry, self.labels)
        raw = compare_revisions(replace(plan[0].request, admission=None), self.guest)
        no_admission = {**raw, "policy": DEFAULT_POLICY, "id": "normal-cli",
                        "comparison_sha256": digest(raw["manifest"])}
        with self.assertRaisesRegex(ValueError, "requires|required benchmark admission"):
            case_runs(no_admission, frozen)
        results = self.root / "results"
        receipt = execute(plan, self.guest, results)[0]
        artifact = load_run(results, receipt["run"])
        self.assertEqual(case_runs(artifact, frozen)[0].verdict, "pass")
        self.assertIn(frozen.registry_sha256, render_markdown(artifact))
        self.assertIn("not signed execution", render_markdown(artifact))
        for key in ("registry_sha256", "case_sha256", "licence", "source_licence"):
            with self.subTest(key=key):
                altered = copy.deepcopy(artifact)
                altered["manifest"]["admission"]["spec"][key] = "tampered"
                altered["comparison_sha256"] = altered["evidence"]["comparison_digest"] = digest(altered["manifest"])
                with self.assertRaisesRegex(ValueError, "admission receipt differs"):
                    case_runs(altered, frozen)
        for key in ("runtime_sha256", "source_sha256", "lockfile_sha256", "provenance_sha256", "descriptor_sha256"):
            with self.subTest(key=key):
                altered = copy.deepcopy(artifact)
                altered["manifest"]["admission"]["measurement"][key] = "tampered"
                altered["comparison_sha256"] = altered["evidence"]["comparison_digest"] = digest(altered["manifest"])
                with self.assertRaisesRegex(ValueError, "admission receipt differs"):
                    case_runs(altered, frozen)
        changed = {**self.registry, "description": "different frozen registry"}
        with self.assertRaisesRegex(ValueError, "admission receipt differs"):
            case_runs(artifact, parse_benchmark(changed, self.labels))

    def test_actual_pinned_licence_bytes_are_rechecked_before_guest_start(self):
        planned = self.plan()[0]
        admission = planned.request.admission
        bad = replace(admission, source_licence={**admission.source_licence, "base_sha256": "0" * 64})
        with patch.object(self.guest, "arm", side_effect=AssertionError("no guest execution")):
            with self.assertRaisesRegex(ValueError, "admission base licence evidence mismatch"):
                compare_revisions(replace(planned.request, admission=bad), self.guest)

    def test_normal_cli_replay_preserves_verified_admission(self):
        results = self.root / "results"
        first = execute(self.plan(), self.guest, results)[0]
        artifact = load_run(results, first["run"])
        with patch("services.runner.docker_driver.DockerDriver", return_value=self.guest), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            rc = cli(["--runs-dir", str(results), "replay", first["run"], "--case", "orders-1",
                      "--repo", self.mapping["orders-1"]["repo"], "--workload", self.mapping["orders-1"]["workload"]])
        self.assertEqual(rc, 0)
        new = load_run(results, out.getvalue().split()[1])
        self.assertEqual(new["parent_kind"], "replay")
        self.assertEqual(new["manifest"]["admission"], artifact["manifest"]["admission"])

    def test_terminal_run_is_preserved_without_a_fake_repeat(self):
        self.guest.behaviour = lambda *_: GuestStopped()
        with redirect_stderr(io.StringIO()):
            receipts = execute(self.plan(), self.guest, self.root / "results")
        self.assertIsNone(receipts[0]["replay"])
        self.assertEqual(receipts[0]["terminal"], "cancelled")
        evidence = load_run(self.root / "results", receipts[0]["run"])["evidence"]
        self.assertEqual(evidence["terminal"], "cancelled")
        self.assertEqual(self.guest.open, 0)
