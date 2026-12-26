"""Exercise the hosted receipt protocol using real Git inputs and a scripted guest, not hosted VMs."""

import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from packages.core.canonical import digest
from packages.core.policy import MODEL_ATTEMPTS, SQL_READS
from services.runner.docker_driver import DockerDriver, GuestError
from services.runner.fixture_image import ImageIdentity
from tests.test_runner_supervisor import FakeDriver
from tools.hosted_fixture_vm import (
    ARMS,
    BRANCH,
    MAX_RECEIPT_BYTES,
    REPOSITORY,
    _ci_context,
    _prepare,
    assemble,
    main,
    measure,
)


class FakeHostedGuest(FakeDriver):
    isolation = DockerDriver.isolation
    resources = DockerDriver.resources

    def __init__(self):
        def behaviour(source, _env):
            head = 'CLASSIFY_ATTEMPTS = int(os.environ.get("APP_CLASSIFY_ATTEMPTS", "2"))' in source
            return {"reads": lambda case: 21 if head and case.key == "orders-20" else 1,
                    "calls": 2 if head else 1}
        super().__init__(behaviour)

    def image(self):
        return "sha256:" + "1" * 64

    def installed(self):
        from services.runner.dependencies import parse_lock
        from tests.repositories import reference_revision
        return parse_lock(reference_revision("base")["requirements.lock"].decode())

    def docker(self, *_args):
        return "sha256:" + "2" * 64

    def check(self):
        return "28.3.0"

    def survivors(self):
        return ["test-guest"] if self.open else []


class HostedFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.context = {"repo": REPOSITORY, "commit": "a" * 40, "tree": "b" * 40, "run_id": "123", "attempt": "1",
                       "runner": "github-hosted/ubuntu-24.04/x64", "image_version": "20261129.29.1", "kernel": "7.0.0-1020-azure",
                       "python": "3.11.0", "boot_sha256": digest("aggregate-test-only")}
        cls.envelopes = {}
        for pair in (1, 2, 3):
            for arm in ARMS:
                context = {**cls.context, "boot_sha256": digest(["test-only", arm, pair])}
                guest = FakeHostedGuest()
                prepared = _prepare(Path(temporary.name) / f"{pair}-{arm}", guest)
                cls.envelopes[arm, pair] = measure(prepared, guest, context, arm, pair)
                assert guest.open == 0

    def test_six_scripted_arms_recompute_owned_fixture_counts(self):
        card = assemble(self.envelopes, self.context)
        self.assertEqual(card["verdict"], "fail")
        self.assertEqual(card["scope"], "synthetic-development-only")
        self.assertEqual(len(card["arm_boots"]), 6)
        self.assertEqual(len(card["arm_receipts"]), 6)
        counts = {(row["case"], row["metric"]): (row["base"], row["head"]) for row in card["measurements"]}
        self.assertEqual(counts[("orders-20", SQL_READS)], (1, 21))
        self.assertEqual(counts[("orders-empty", SQL_READS)], (1, 1))
        self.assertEqual(counts[("support-ticket", MODEL_ATTEMPTS)], (1, 2))
        self.assertTrue(all(len(str(value)) < MAX_RECEIPT_BYTES for value in self.envelopes.values()))
        self.assertNotIn("Synthetic ticket", str(self.envelopes))

    def altered(self, change):
        envelopes = copy.deepcopy(self.envelopes)
        target = envelopes["head", 1]["receipt"]
        change(target)
        # Test inconsistent internals even if a sender recomputes the outer digest.
        envelopes["head", 1]["sha256"] = digest(target)
        return envelopes

    def test_mixed_boots_images_or_workflow_attempts_fail_closed(self):
        for change, expected in (
            (lambda item: item["context"].update(boot_sha256=self.context["boot_sha256"]), "distinct Linux boots"),
            (lambda item: item["context"].update(attempt="2"), "different workflow"),
            (lambda item: item["context"].update(kernel="7.0.0-1018-aws"), "runtime versions"),
            (lambda item: item["manifest"]["runner"].update(image="sha256:" + "f" * 64), "immutable image"),
            (lambda item: item["manifest"].update(base="a" * 40), "immutable image"),
            (lambda item: item.update(database_image_id="sha256:" + "f" * 64), "different PostgreSQL images"),
            (lambda item: item.update(cleanup="survivors remain"), "cleanup evidence"),
            (lambda item: item.update(pair=2), "wrong arm or pair"),
        ):
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, expected):
                assemble(self.altered(change), self.context)

    def test_missing_duplicate_and_tampered_observations_never_pass(self):
        missing = {**self.envelopes}
        missing.pop(("head", 2))
        with self.assertRaisesRegex(ValueError, "Exactly six"):
            assemble(missing, self.context)
        for change, expected in (
            (lambda item: item["measurement"]["observations"].pop(), "incomplete"),
            (lambda item: item["measurement"]["observations"].append(item["measurement"]["observations"][0]), "duplicated"),
            (lambda item: item["measurement"]["observations"][0].update(samples=[None]), "integer"),
            (lambda item: item["measurement"]["observations"][0].update(samples=[999]), "does not match"),
            (lambda item: item["measurement"]["cases"]["orders-20"]["attempt"].update(oracle="missing"), "response oracle"),
            (lambda item: item["measurement"]["cases"]["orders-20"].update(provenance_sha256="a" * 64), "provenance"),
        ):
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, expected):
                assemble(self.altered(change), self.context)
        corrupt = copy.deepcopy(self.envelopes)
        corrupt["head", 1]["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "receipt digest"):
            assemble(corrupt, self.context)

    def aggregate_cli(self, envelopes):
        """Model CI input/output, mocking only the live Actions checkout/runner context."""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "summary"
            env = {f"PM_RECEIPT_{pair}_{side.upper()}": json.dumps(value)
                   for (side, pair), value in envelopes.items()}
            with (patch.dict("os.environ", {**env, "GITHUB_STEP_SUMMARY": str(path)}, clear=True),
                  patch("tools.hosted_fixture_vm._ci_context", return_value=self.context),
                  patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", new_callable=io.StringIO)):
                code = main(["--commit", self.context["commit"], "aggregate"])
            return code, path.read_text() if path.exists() else ""

    def test_mixed_kernels_publish_count_portability_but_fail_strict_job(self):
        envelopes = self.altered(lambda row: row["context"].update(kernel="7.0.0-1018-aws"))
        code, summary = self.aggregate_cli(envelopes)
        self.assertEqual(code, 3)
        self.assertIn("Mixed kernels: portability only", summary)
        self.assertIn("7.0.0-1018-aws` | 1-head |", summary)
        self.assertIn("7.0.0-1020-azure` | 1-base, 2-base, 2-head, 3-base, 3-head |", summary)
        self.assertIn("all 18 response oracles passed", summary)
        self.assertIn("1 → 21", summary)
        self.assertNotIn("Exact hosted runtime: verified", summary)
        code, summary = self.aggregate_cli(self.envelopes)
        self.assertEqual(code, 0)
        self.assertIn("Exact hosted runtime: verified", summary)
        self.assertNotIn("Mixed kernels:", summary)

    def test_common_failures_never_emit_either_evidence_class(self):
        changes = (
            lambda r: r["manifest"]["runner"].update(image="sha256:" + "f" * 64),
            lambda r: r.update(database_image_id="sha256:" + "f" * 64),
            lambda r: r.update(docker_version="28.1.0"),
            lambda r: r["context"].update(image_version="20261225.1"),
            lambda r: r["context"].update(python="3.12.0"),
            lambda r: r["context"].update(boot_sha256=self.envelopes["base", 1]["receipt"]["context"]["boot_sha256"]),
            lambda r: r["context"].update(boot_sha256=self.context["boot_sha256"]),
            lambda r: r["context"].update(kernel="7.0` | unexpected |"),
            lambda r: r["context"].update(image_version="unreported"),
            lambda r: r["measurement"]["cases"]["orders-empty"]["attempt"].update(oracle="missing"),
            lambda r: r["measurement"]["observations"][0].update(samples=[99]),
        )
        for change in changes:
            with self.subTest(change=change):
                self.assertEqual(self.aggregate_cli(self.altered(change)), (3, ""))
        # A plausible rehashed wrong count that matches the raw attempts still fails the fixture-specific oracle.
        def wrong_count(row):
            case = row["measurement"]["cases"]["orders-20"]["attempt"]
            case["sql"][0]["calls"] += 1
            next(o for o in row["measurement"]["observations"]
                 if o["case"] == "orders-20" and o["metric"] == SQL_READS)["samples"] = [22]
        self.assertEqual(self.aggregate_cli(self.altered(wrong_count)), (3, ""))

    def test_ci_command_rejects_nonhosted_or_nonowned_workflows(self):
        with patch.dict("os.environ", {}, clear=True), self.assertRaisesRegex(ValueError, "restricted"):
            _ci_context("a" * 40)
        env = {"GITHUB_REPOSITORY": "external/fork", "GITHUB_HEAD_REF": BRANCH, "GITHUB_EVENT_NAME": "pull_request",
               "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": "Linux", "RUNNER_ARCH": "X64"}
        with patch.dict("os.environ", env, clear=True), self.assertRaisesRegex(ValueError, "restricted"):
            _ci_context("a" * 40)

    def test_unknown_model_operation_cannot_enter_output(self):
        envelopes = self.altered(lambda item: item["measurement"]["cases"]["support-ticket"]["attempt"]["model"][0]
                                  .update(operation="unapproved-payload"))
        with self.assertRaisesRegex(ValueError, "model operation is not allowlisted"):
            assemble(envelopes, self.context)

    def test_owned_fixture_loads_and_inspects_locally_without_registry_upload(self):
        calls = []
        fixture_id, config, layer, manifest = ("sha256:" + x * 64 for x in "1234")
        reference = "python@" + manifest

        for store_id in (config, manifest):
            calls.clear()

            def fake_docker(*args, store_id=store_id, **kwargs):
                calls.append(args)
                if args[:2] == ("image", "inspect") and any(x.startswith("--platform") for x in args):
                    raise GuestError("docker_failed", "unknown flag: --platform (Docker 28.0)")
                return f'linux/amd64 {store_id} ["{layer}"]' if reference in args else fixture_id

            driver = DockerDriver(reproducible=True)
            with (patch.object(driver, "docker", side_effect=fake_docker), patch.object(driver, "check"),
                  patch.object(driver, "_warm_database"), patch("services.runner.docker_driver.fixture_base_pins",
                                                               return_value=(reference, config)),
                  patch("services.runner.docker_driver.assemble_image",
                        return_value=ImageIdentity(fixture_id, fixture_id, fixture_id, layer)) as composed):
                self.assertEqual(driver.image(), fixture_id)
            self.assertEqual(composed.call_args.args[3:5], (config, [layer]))
            self.assertIn("--platform=linux/amd64", calls[0])
            self.assertTrue(all(reference in call for call in calls[:3]))
            self.assertEqual([call[:2] for call in calls[1:]], [("image", "inspect"), ("image", "save"),
                             ("buildx", "build"), ("image", "load"), ("image", "inspect")])
            self.assertNotIn("--push", calls[3])
            self.assertIn(f"BASE={reference}", calls[3])

    def test_owned_fixture_rejects_wrong_daemon_platform_or_identity_before_build(self):
        driver = DockerDriver(reproducible=True)
        config = "sha256:" + "1" * 64
        for platform, image_id in (("linux/arm64", config), ("linux/amd64", "sha256:" + "e" * 64)):
            with (patch.object(driver, "docker", return_value=f"{platform} {image_id} []") as docker,
                  patch("services.runner.docker_driver.fixture_base_pins", return_value=("python@sha256:" + "2" * 64, config)),
                  self.assertRaisesRegex(GuestError, "base platform or identity")):
                driver._build_fixture_image("proofmerge-runner:" + "e" * 20)
            self.assertEqual(docker.call_count, 2)

    def test_owned_fixture_rejects_unexpected_daemon_identity(self):
        driver = DockerDriver(reproducible=True)
        reference, config = "python@sha256:" + "3" * 64, "sha256:" + "1" * 64

        def docker(*args, **kwargs):
            return f'linux/amd64 {config} ["layer"]' if reference in args else "sha256:" + "a" * 64

        other = ImageIdentity(*("sha256:" + s * 64 for s in "bcde"))
        with (patch.object(driver, "docker", side_effect=docker),
              patch("services.runner.docker_driver.fixture_base_pins", return_value=(reference, config)),
              patch("services.runner.docker_driver.assemble_image", return_value=other),
              self.assertRaisesRegex(GuestError, "Loaded fixture ID")):
            driver._build_fixture_image("proofmerge-runner:" + "e" * 20)
