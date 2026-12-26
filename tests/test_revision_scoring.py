"""Exercise an actual pinned Git comparison and score it with a scripted (not Docker) guest."""
import copy
import io
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from evals.scoring.__main__ import score_directory
from evals.scoring.registry import parse_benchmark
from evals.scoring.score import case_runs
from packages.cli.__main__ import main as cli
from packages.cli.artifacts import load_run
from packages.core.canonical import digest
from packages.core.evidence import parse_evidence
from packages.core.policy import DEFAULT_POLICY, ORACLE_FAILURES, SQL_READS
from services.runner.comparison import MAX_FIXTURE_BYTES, Request, compare_revisions, load_bundle
from services.runner.dependencies import parse_lock
from services.runner.docker_driver import DATABASE_IMAGE, GuestError, GuestStopped
from tests.repositories import BUNDLE, git, reference_repository, reference_revision
from tests.test_runner_supervisor import FakeDriver
from tests.test_scoring import documents


class ScriptedGuest(FakeDriver):
    def image(self):
        return "sha256:" + "7" * 64

    def installed(self):
        return parse_lock(reference_revision("base")["requirements.lock"].decode())

    def sweep(self):
        return 0

    @contextmanager
    def arm(self, run, job, source, environment, seconds, stop):
        assert source and job["cases"][0]["key"] == "orders-1"
        with super().arm(run, job, b"fixture", environment, seconds, stop) as channel:
            yield channel


class RevisionScoringTests(unittest.TestCase):
    def test_fixture_size_is_capped_before_newline_normalization(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "workload.json").write_bytes((BUNDLE / "workload.json").read_bytes())
            fixture = root / "fixture.sql"
            fixture.write_bytes(b"\r\n" * (MAX_FIXTURE_BYTES // 2))
            self.assertEqual(len(load_bundle(root).fixture), MAX_FIXTURE_BYTES // 2)
            with fixture.open("ab") as stream:
                stream.write(b"more")
            with self.assertRaisesRegex(ValueError, "exceeds the size"):
                load_bundle(root)

    def test_terminal_cli_receipts_preserve_exit_codes_and_distinguish_reasons(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, runs = root / "repo", root / "runs"
            ids = reference_repository(repo)
            bundle = load_bundle(BUNDLE)
            selected = next(case for case in bundle.workload.cases if case.key == "orders-1")
            for mode, fault, exit_code in (("cancelled", GuestStopped(), 4), ("failed_run", GuestError("io", "offline"), 3)):
                with self.subTest(mode=mode):
                    results = runs / mode
                    guest = ScriptedGuest(lambda _s, _e, error=fault: error)
                    with patch("services.runner.docker_driver.DockerDriver", return_value=guest), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                        rc = cli(["--runs-dir", str(results), "compare", "--repo", str(repo), "--workload", str(BUNDLE),
                                  "--base", ids["base"], "--head", ids["head"], "--case", selected.key])
                    self.assertEqual(rc, exit_code)
                    run = load_run(results, next(results.iterdir()).name)
                    self.assertEqual((run["evidence"]["terminal"], run["report"]["verdict"]), (mode, "inconclusive"))
                    self.assertEqual(run["report"]["coverage"]["observed"], 0)
                    self.assertEqual(guest.open, 0)
                    registry, labels = documents((selected.key, mode))
                    c = registry["cases"][0]
                    c.update(run["manifest"]["case_provenance"][selected.key], repository=run["manifest"]["repository"],
                             revisions={"base": ids["base"], "head": ids["head"]}, split="development",
                             required_telemetry=[SQL_READS, ORACLE_FAILURES], runtime_sha256=digest(run["manifest"]["runner"]))
                    c["thresholds"][ORACLE_FAILURES] = {"maximum": 0, "minimum_increase": 1}
                    self.assertEqual(score_directory(parse_benchmark(registry, labels), results, None)["failure_modes"],
                                     {selected.key: "handled"})
                    labels["cases"][0]["stratum"] = "missing_data"
                    self.assertEqual(score_directory(parse_benchmark(registry, labels), results, None)["failure_modes"],
                                     {selected.key: "wrong_failure_mode"})
                    damaged = copy.deepcopy(run["evidence"])
                    damaged["observations"]["base"][0]["samples"] = [None]
                    with self.assertRaisesRegex(ValueError, "terminal receipt"):
                        parse_evidence(damaged)

    def test_pinned_partial_revision_comparison_scores_and_rejects_a_different_image(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory) / "fixture"
            ids = reference_repository(repo)
            git(repo, "remote", "add", "origin", "git@github.com:Example/Service.git")
            bundle = load_bundle(BUNDLE)
            guest = ScriptedGuest()
            selected = next(case for case in bundle.workload.cases if case.key == "orders-1")
            request = Request(repo, ids["base"], ids["head"], DEFAULT_POLICY, bundle, (selected.key,), mode="explicit")
            result = compare_revisions(request, guest)
        expected = {
            "fixture_sha256": digest({"bundle_sha256": bundle.digest, "case": asdict(selected)}),
            "seed": 0, "oracle": "verifier.http version 1",
            "environment": {"runner": "1", "image": guest.image(), "database": "postgresql",
                            "database_image": DATABASE_IMAGE, "isolation": "test", "resources": "none"},
        }
        registry, labels = documents((selected.key, "clean_control"))
        frozen = registry["cases"][0]
        frozen.update(expected, repository="github.com/example/service", runtime_sha256=digest(result["manifest"]["runner"]),
                      revisions={"base": ids["base"], "head": ids["head"]},
                      required_telemetry=[SQL_READS, ORACLE_FAILURES], split="development")
        frozen["thresholds"][ORACLE_FAILURES] = {"maximum": 0, "minimum_increase": 1}
        frozen_case = parse_benchmark(registry, labels)
        artifact = {**result, "policy": DEFAULT_POLICY, "id": "fixture", "comparison_sha256": digest(result["manifest"])}
        self.assertEqual([(r.case, r.verdict) for r in case_runs(artifact, frozen_case)], [(selected.key, "pass")])
        drift = copy.deepcopy(artifact)
        drift["manifest"]["runner"]["image"] = "other"
        drift["evidence"]["comparison_digest"] = drift["comparison_sha256"] = digest(drift["manifest"])
        with self.assertRaisesRegex(ValueError, "runtime identity"):
            case_runs(drift, frozen_case)
