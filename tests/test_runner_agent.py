import json
import logging
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

try:
    import httpx
except ModuleNotFoundError:
    raise unittest.SkipTest("The control extra is not installed") from None

from evals.lab.workloads import LAB_KEY, lab_descriptor
from packages.core.canonical import digest
from packages.core.evidence import evaluate, parse_evidence
from packages.core.fields import ContractError
from packages.core.policy import DEFAULT_POLICY, policy_digest
from packages.core.workload import parse_descriptor
from services.runner.agent import (
    Repository,
    Runner,
    Settings,
    Unsupported,
    load_settings,
    require_branch_commit,
    unmeasured_evidence,
)
from services.runner.comparison import load_bundle
from services.runner.docker_driver import GuestStopped
from tests.repositories import BUNDLE, git, reference_repository


class FakeDriver:
    isolation = "container"
    resources = "test"

    def __init__(self):
        self.sweeps = 0

    def sweep(self):
        self.sweeps += 1
        return 0


class Gateway:
    """Serve one lease and record what the runner sends back."""

    def __init__(self, workload, *, base="a" * 40, head="b" * 40, policy=DEFAULT_POLICY, heartbeat=(200, {}), change=None, limit=None):
        self.manifest = {
            "schema": 1, "mode": "explicit", "github_repository_id": 1, "base": base, "head": head, "target": None,
            "fork": None,
            "workload": workload, "policy_digest": policy_digest(DEFAULT_POLICY), "pairs": 3, "seed": 0,
        }
        self.comparison = digest(self.manifest)
        self.manifest.update(change or {})
        self.policy, self.heartbeat = policy, heartbeat
        self.completions, self.authorization = [], []
        self.leases, self.limit = 1, limit

    def __call__(self, request):
        self.authorization.append((request.url.path.rsplit("/", 1)[1], request.headers["Authorization"]))
        if request.url.path.endswith("/leases"):
            if not self.leases:
                return httpx.Response(204)
            self.leases -= 1
            return httpx.Response(200, json={
                "run_id": str(uuid4()), "generation": 1, "capability": "capability", "expires_at": "x",
                "heartbeat_seconds": 0.02, "repository": {"full_name": "acme/api", "github_repository_id": 1},
                "comparison_digest": self.comparison, "manifest": self.manifest, "policy": self.policy,
                "workload": self.manifest["workload"],
            })
        if request.url.path.endswith("/heartbeat"):
            return self.heartbeat() if callable(self.heartbeat) else httpx.Response(
                self.heartbeat[0], json=self.heartbeat[1])
        if self.limit is not None and len(request.content) > self.limit:
            return httpx.Response(413, json={})
        self.completions.append(json.loads(request.content))
        return httpx.Response(200, json={})


LAB = {"key": LAB_KEY, "version": 1, "digest": digest(lab_descriptor())}


class RunnerTests(unittest.TestCase):
    def setUp(self):
        logging.getLogger("proofmerge.runner").disabled = True
        self.addCleanup(setattr, logging.getLogger("proofmerge.runner"), "disabled", False)
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.shutdown = threading.Event()

    def runner(self, gateway, repositories=None):
        client = httpx.Client(transport=httpx.MockTransport(gateway), base_url="http://127.0.0.1")
        self.addCleanup(client.close)
        settings = Settings("http://127.0.0.1", "runner-token", repositories or {}, (BUNDLE,))
        return Runner(settings, client, FakeDriver(), self.shutdown)

    def outcome(self, gateway, **options):
        self.assertTrue(self.runner(gateway, **options).poll())
        self.assertEqual(len(gateway.completions), 1)
        return gateway.completions[0]

    def test_uploads_lab_evidence_with_the_run_capability_only(self):
        gateway = Gateway(LAB)
        body = self.outcome(gateway)
        report = evaluate(parse_evidence(body["evidence"]), DEFAULT_POLICY, parse_descriptor(lab_descriptor()))
        self.assertEqual((body["outcome"], body["generation"], report["verdict"]), ("evidence", 1, "fail"))
        self.assertNotIn("verdict", body)
        self.assertEqual(dict(gateway.authorization)["leases"], "Bearer runner-token")
        self.assertEqual(dict(gateway.authorization)["complete"], "Bearer capability")
        self.assertFalse(self.runner(gateway).poll())

    def test_refuses_inputs_that_do_not_match_the_lease(self):
        bundle = load_bundle(BUNDLE)
        guest = {"key": "reference-api", "version": 1, "digest": bundle.digest}
        for gateway, reason in (
            (Gateway(LAB, change={"head": "c" * 40}), "manifest_mismatch"),
            (Gateway(LAB, policy={"schema": 1, "budgets": {}}), "policy_mismatch"),
            (Gateway({**LAB, "digest": "0" * 64}), "lab_version_mismatch"),
            (Gateway({**guest, "digest": "0" * 64}), "workload_unavailable"),
            (Gateway(guest), "repository_unavailable"),
        ):
            with self.subTest(reason=reason):
                body = self.outcome(gateway)
                self.assertEqual((body["outcome"], body["reason_code"]), ("infrastructure_error", reason))

    def test_fork_commit_is_refused_without_a_virtual_machine(self):
        repo = self.directory / "repo"
        ids = reference_repository(repo)
        git(repo, "update-ref", "refs/pull/7/head", ids["head"])
        git(repo, "reset", "-q", "--hard", ids["base"])
        workload = {"key": "reference-api", "version": 1, "digest": load_bundle(BUNDLE).digest}
        gateway = Gateway(workload, base=ids["base"], head=ids["head"])
        repositories = {"acme/api": Repository(repo, False, trust_container_revisions=True)}
        self.assertEqual(self.outcome(gateway, repositories=repositories)["reason_code"], "fork_requires_vm")
        # The base revision runs too, and a manual comparison chooses it freely.
        reversed_gateway = Gateway(workload, base=ids["head"], head=ids["base"])
        self.assertEqual(self.outcome(reversed_gateway, repositories=repositories)["reason_code"], "fork_requires_vm")

    def test_even_same_repo_revisions_need_explicit_local_container_trust(self):
        workload = {"key": "reference-api", "version": 1, "digest": load_bundle(BUNDLE).digest}
        repositories = {"acme/api": Repository(self.directory / "unused", fetch=True)}
        with patch("services.runner.agent._git") as fetch, patch("services.runner.agent.Prepared") as prepare:
            body = self.outcome(Gateway(workload), repositories=repositories)
        self.assertEqual(body["reason_code"], "repository_requires_vm")
        fetch.assert_not_called()
        prepare.assert_not_called()

    def test_only_the_repository_s_own_branches_are_trusted(self):
        repo = self.directory / "repo"
        head = reference_repository(repo)["head"]
        require_branch_commit(repo, head)
        git(repo, "remote", "add", "origin", "https://github.com/acme/api.git")
        # A checked-out fork pull request leaves a local branch and perhaps the contributor's remote.
        git(repo, "update-ref", "refs/remotes/contributor/main", head)
        with self.assertRaisesRegex(Unsupported, "fork_requires_vm"):
            require_branch_commit(repo, head)
        git(repo, "update-ref", "refs/remotes/origin/main", head)
        require_branch_commit(repo, head)
        git(repo, "config", "--add", "remote.origin.fetch", "+refs/pull/*/head:refs/remotes/origin/pr/*")
        with self.assertRaisesRegex(Unsupported, "pull_refs_fetched"):
            require_branch_commit(repo, head)

    def test_a_pull_request_from_a_fork_is_refused_whatever_the_clone_contains(self):
        repo = self.directory / "repo"
        ids = reference_repository(repo)
        workload = {"key": "reference-api", "version": 1, "digest": load_bundle(BUNDLE).digest}
        gateway = Gateway(workload, base=ids["base"], head=ids["head"])
        gateway.manifest["fork"] = True
        gateway.comparison = digest(gateway.manifest)
        body = self.outcome(gateway, repositories={"acme/api": Repository(repo, False)})
        self.assertEqual(body["reason_code"], "fork_requires_vm")

    def test_oversized_evidence_ends_the_run_with_a_reason(self):
        evidence = self.outcome(Gateway(LAB, limit=2_000))["evidence"]
        self.assertEqual(evidence["limitations"][0]["code"], "evidence_too_large")

    def test_brief_gateway_errors_do_not_abandon_the_lease(self):
        answers = iter([503, 503, 200, 500, 502, 503])

        def heartbeat():
            status = next(answers, None)
            return httpx.Response(status, json={}) if status else httpx.Response(409, json={"code": "cancel_requested"})

        self.assertEqual([body["outcome"] for body in self.interrupted(Gateway(LAB, heartbeat=heartbeat))], ["cancelled"])
        self.assertEqual(self.interrupted(Gateway(LAB, heartbeat=(503, {}))), [])

    def test_expired_guests_are_removed_while_idle(self):
        gateway = Gateway(LAB)
        gateway.leases = 0
        runner = self.runner(gateway)
        runner.sweep()
        runner.sweep()
        self.assertEqual(runner._driver.sweeps, 1)

    def interrupted(self, gateway):
        runner = self.runner(gateway)

        def wait(lease, stop):
            stop.wait(5)
            raise GuestStopped

        runner._measure = wait
        runner.poll()
        return gateway.completions

    def test_cancellation_is_acknowledged_and_a_lost_lease_is_silent(self):
        cancelled = self.interrupted(Gateway(LAB, heartbeat=(409, {"code": "cancel_requested"})))
        self.assertEqual([body["outcome"] for body in cancelled], ["cancelled"])
        self.assertEqual(self.interrupted(Gateway(LAB, heartbeat=(409, {"code": "lease_lost"}))), [])

    def test_unrecognized_renewal_rejections_stop_without_publishing(self):
        for status, body in ((403, {}), (404, {}), (422, {}), (302, {}), (409, {"code": "unexpected"})):
            with self.subTest(status=status):
                self.assertEqual(self.interrupted(Gateway(LAB, heartbeat=(status, body))), [])
        self.assertEqual(self.interrupted(Gateway(LAB, heartbeat=lambda: httpx.Response(409, content=b"not JSON"))), [])

    def test_shutdown_returns_the_run_to_the_queue(self):
        self.shutdown.set()
        body = self.interrupted(Gateway(LAB))[0]
        self.assertEqual((body["outcome"], body["reason_code"]), ("infrastructure_error", "runner_shutdown"))

    def test_unsupported_revision_is_reported_as_missing_evidence(self):
        evidence = parse_evidence(unmeasured_evidence("a" * 64, "left-pad==1.0 is not in the approved runner image"))
        report = evaluate(evidence, DEFAULT_POLICY, parse_descriptor(lab_descriptor(("orders-20",))))
        self.assertEqual(report["verdict"], "inconclusive")
        self.assertIn("unsupported_revision", {gap["reason"] for gap in report["missingness"]})

    def test_configuration_requires_https_beyond_the_local_network(self):
        (self.directory / "token").write_text("secret\n")
        document = {"gateway_url": "https://pm.example.com", "token_file": "token", "repositories": [], "workloads": []}
        path = self.directory / "runner.json"
        path.write_text(json.dumps(document))
        self.assertEqual(load_settings(path).token, "secret")
        path.write_text(json.dumps({**document, "gateway_url": "http://pm.example.com"}))
        with self.assertRaisesRegex(ContractError, "HTTPS"):
            load_settings(path)
