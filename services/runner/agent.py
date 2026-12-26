"""Outbound runner. Polls the gateway for a lease, measures it and uploads evidence.

The runner holds a runner token and local clones. It has no GitHub write token,
no database login and no authority over the verdict.
"""

import argparse
import json
import logging
import random
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from evals.lab.workloads import LAB_KEY, lab_descriptor, lab_evidence
from packages.core.canonical import digest, is_digest, parse_json_object
from packages.core.fields import ContractError, boolean, items, record, string
from packages.core.policy import policy_digest

from .comparison import Bundle, Prepared, Request, load_bundle
from .docker_driver import DockerDriver, GuestError, GuestStopped
from .revisions import RevisionError
from .source import UnsupportedSource

_LOG = logging.getLogger("proofmerge.runner")
IDLE_SECONDS = 5.0
MAX_BACKOFF_SECONDS = 60.0
FETCH_SECONDS = 120
SWEEP_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class Repository:
    path: Path
    fetch: bool
    trust_container_revisions: bool = False


@dataclass(frozen=True, slots=True)
class Settings:
    gateway: str
    token: str
    repositories: dict[str, Repository]
    workloads: tuple[Path, ...]


def load_settings(path: Path) -> Settings:
    """Read the runner configuration. The token stays in its own file, outside the document."""
    fields = record(
        parse_json_object(path.read_bytes()), "runner configuration",
        ("gateway_url", "token_file", "repositories", "workloads"),
    )
    gateway = string(fields["gateway_url"], "gateway_url").rstrip("/")
    location = urlsplit(gateway)
    if location.scheme != "https" and location.hostname not in {"127.0.0.1", "localhost", "gateway"}:
        raise ContractError("gateway_url must use HTTPS outside a local network")
    repositories = {}
    for entry in items(fields["repositories"], "repositories", 500):
        repository = record(entry, "repository", ("full_name", "path"), ("fetch", "trust_container_revisions"))
        repositories[string(repository["full_name"], "full_name")] = Repository(
            (path.parent / string(repository["path"], "path", 1024)).resolve(),
            boolean(repository.get("fetch", False), "fetch"),
            boolean(repository.get("trust_container_revisions", False), "trust_container_revisions"),
        )
    workloads = tuple(
        (path.parent / string(item, "workload", 1024)).resolve()
        for item in items(fields["workloads"], "workloads", 100)
    )
    token = (path.parent / string(fields["token_file"], "token_file", 1024)).read_text("utf-8").strip()
    return Settings(gateway, string(token, "runner token"), repositories, workloads)


class Unsupported(ValueError):
    """The lease cannot be measured here. Retrying on this runner would not help."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Heartbeat(threading.Thread):
    """Renew the lease in the background and stop the work as soon as it is lost."""

    def __init__(self, renew: Callable[[], str | None], seconds: float) -> None:
        super().__init__(daemon=True)
        self._renew = renew
        self._seconds = seconds
        self._finished = threading.Event()
        self.stop = threading.Event()
        self.reason: str | None = None

    def run(self) -> None:
        while not self._finished.wait(self._seconds):
            reason = self._renew()
            if reason is not None:
                self.reason = reason
                self.stop.set()
                return

    def finish(self) -> None:
        self._finished.set()
        self.join(10)


class Runner:
    def __init__(
        self, settings: Settings, client: httpx.Client, driver: DockerDriver, shutdown: threading.Event
    ) -> None:
        self._settings = settings
        self._client = client
        self._driver = driver
        self._shutdown = shutdown
        self._bundles = {bundle.digest: bundle for bundle in map(load_bundle, settings.workloads)}
        self._next_sweep = 0.0

    def sweep(self) -> None:
        """Remove guests that an earlier, crashed runner left behind, even when no new work arrives."""
        if time.monotonic() < self._next_sweep:
            return
        self._next_sweep = time.monotonic() + SWEEP_SECONDS
        try:
            removed = self._driver.sweep()
        except GuestError as error:
            _LOG.warning("expired guests could not be checked: %s", error)
            return
        if removed:
            _LOG.warning("removed expired guests count=%s", removed)

    def poll(self) -> bool:
        """Process at most one lease. Return False when no work is available."""
        response = self._client.post("/v1/runner/leases", headers=_bearer(self._settings.token))
        if response.status_code == 204:
            return False
        response.raise_for_status()
        lease = response.json()
        _LOG.info("lease claimed run=%s generation=%s", lease["run_id"], lease["generation"])
        self._process(lease)
        return True

    def _process(self, lease: dict[str, Any]) -> None:
        path = f"/v1/runner/leases/{lease['run_id']}"
        headers = _bearer(lease["capability"])
        failures = 0

        def renew() -> str | None:
            nonlocal failures
            if self._shutdown.is_set():
                return "shutdown"
            try:
                response = self._client.post(
                    f"{path}/heartbeat", headers=headers, json={"generation": lease["generation"]}
                )
                status = response.status_code
            except httpx.TransportError:
                status = 503
            if status >= 500:
                failures += 1
                # Four missed 20-second heartbeats approach the 90-second lease, so assume it is lost.
                return "lease_lost" if failures >= 4 else None
            failures = 0
            if status == 409:
                try:
                    detail = response.json()
                except ValueError:
                    return "lease_lost"
                if isinstance(detail, dict) and detail.get("code") == "cancel_requested":
                    return "cancel_requested"
            # Only the documented successful renewal authorizes continued work.
            return None if status == 200 else "lease_lost"

        heartbeat = Heartbeat(renew, lease["heartbeat_seconds"])
        heartbeat.start()
        outcome: dict[str, Any]
        try:
            outcome = {"outcome": "evidence", "evidence": self._measure(lease, heartbeat.stop)}
        except GuestStopped:
            outcome = {"outcome": "cancelled"}
            if heartbeat.reason == "shutdown":
                outcome = {"outcome": "infrastructure_error", "reason_code": "runner_shutdown"}
        except (Unsupported, GuestError) as error:
            _LOG.warning("run=%s could not be measured: %s", lease["run_id"], error)
            outcome = {"outcome": "infrastructure_error", "reason_code": error.code}
        except Exception:
            _LOG.exception("run=%s failed unexpectedly", lease["run_id"])
            outcome = {"outcome": "infrastructure_error", "reason_code": "runner_error"}
        finally:
            heartbeat.finish()
        if heartbeat.reason == "lease_lost":
            _LOG.warning("run=%s lease lost, result discarded", lease["run_id"])
            return
        body = {"generation": lease["generation"], **outcome}
        if self._complete(path, headers, body) == 413:
            # Measuring again would produce the same size, so end the run with a reason instead of retrying it.
            detail = "The evidence exceeds the size that the gateway accepts"
            body["evidence"] = unmeasured_evidence(lease["comparison_digest"], detail, "evidence_too_large")
            self._complete(path, headers, body)

    def _complete(self, path: str, headers: dict[str, str], body: dict[str, Any]) -> int | None:
        """Deliver the result, retrying transport failures. A repeated delivery is rejected as stale."""
        for attempt in range(4):
            try:
                response = self._client.post(f"{path}/complete", headers=headers, json=body, timeout=30)
            except httpx.TransportError:
                self._shutdown.wait(2**attempt)
                continue
            if response.status_code < 500:
                _LOG.info("completed outcome=%s status=%s", body["outcome"], response.status_code)
                return response.status_code
            self._shutdown.wait(2**attempt)
        _LOG.error("completion could not be delivered; the lease will expire")
        return None

    def _measure(self, lease: dict[str, Any], stop: threading.Event) -> dict:
        manifest = lease["manifest"]
        comparison = lease["comparison_digest"]
        if not is_digest(comparison) or digest(manifest) != comparison:
            raise Unsupported("manifest_mismatch")
        if policy_digest(lease["policy"]) != manifest["policy_digest"]:
            raise Unsupported("policy_mismatch")
        workload = manifest["workload"]
        if workload["key"] == LAB_KEY:
            if workload["digest"] != digest(lab_descriptor()):
                raise Unsupported("lab_version_mismatch")
            return lab_evidence(comparison)
        bundle = self._bundles.get(workload["digest"])
        if bundle is None:
            raise Unsupported("workload_unavailable")
        repository = self._settings.repositories.get(lease["repository"]["full_name"])
        if repository is None:
            raise Unsupported("repository_unavailable")
        return self._compare(lease, bundle, repository, stop)

    def _compare(self, lease: dict[str, Any], bundle: Bundle, repository: Repository, stop: threading.Event) -> dict:
        manifest = lease["manifest"]
        container = self._driver.isolation != "vm"
        if container:
            if manifest["fork"]:
                raise Unsupported("fork_requires_vm")
            if not repository.trust_container_revisions:
                raise Unsupported("repository_requires_vm")
        if repository.fetch:
            _git(repository.path, "fetch", "--quiet", "--prune", "origin", failure="fetch_failed")
        if container:
            for side in ("base", "head"):
                require_branch_commit(repository.path, manifest[side])
        request = Request(repository.path, manifest["base"], manifest["head"], lease["policy"], bundle, mode="explicit")
        try:
            prepared = Prepared(request, self._driver)
        except (UnsupportedSource, RevisionError) as error:
            _LOG.warning("run=%s is unsupported: %s", lease["run_id"], error)
            return unmeasured_evidence(lease["comparison_digest"], str(error))
        return prepared.execute(self._driver, lease["comparison_digest"], stop)


def unmeasured_evidence(comparison_digest: str, detail: str, code: str = "unsupported_revision") -> dict:
    """Describe a run that cannot be measured as missing evidence rather than a retryable failure."""
    return {
        "schema": 1,
        "comparison_digest": comparison_digest,
        "observations": {"base": [], "head": []},
        "cases": {},
        "limitations": [{"code": code, "detail": detail[:256]}],
        "environment": {},
    }


def require_branch_commit(repo: Path, sha: str) -> None:
    """Refuse a commit that is not on one of the repository's own branches, such as a fork's head.

    Checking out a fork's pull request creates a local branch or another remote, so only `origin` counts.
    A clone without remotes has no other source than its own branches.
    """
    remotes = _git(repo, "remote", failure="commit_unavailable").split()
    if remotes:
        settings = _git(repo, "config", "--list", failure="commit_unavailable").splitlines()
        if any(line.startswith("remote.origin.fetch=") and "refs/pull/" in line for line in settings):
            raise Unsupported("pull_refs_fetched")
    references = _git(
        repo, "for-each-ref", "--count=1", "--format=%(refname)", f"--contains={sha}",
        "refs/remotes/origin" if remotes else "refs/heads",
        failure="commit_unavailable",
    )
    if not references:
        raise Unsupported("fork_requires_vm")


def _git(repo: Path, *arguments: str, failure: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *arguments],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=FETCH_SECONDS, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise Unsupported(failure) from None
    if result.returncode != 0:
        raise Unsupported(failure)
    return result.stdout.strip()


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def serve(runner: Runner, shutdown: threading.Event) -> None:
    """Poll until shutdown, backing off with jitter while the gateway is unavailable."""
    delay = IDLE_SECONDS
    while not shutdown.is_set():
        runner.sweep()
        try:
            if runner.poll():
                delay = IDLE_SECONDS
                continue
            delay = IDLE_SECONDS
        except httpx.HTTPError as error:
            delay = min(delay * 2, MAX_BACKOFF_SECONDS)
            _LOG.warning("gateway unavailable (%s); next attempt in about %.0fs", type(error).__name__, delay)
        shutdown.wait(delay * random.uniform(0.75, 1.25))  # noqa: S311 - jitter, not a secret


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="proofmerge-runner", description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--once", action="store_true", help="Process at most one lease, then exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        settings = load_settings(args.config)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"proofmerge-runner: {error}", file=sys.stderr)
        return 3
    shutdown = threading.Event()
    for name in ("SIGINT", "SIGTERM"):
        signal.signal(getattr(signal, name), lambda *_: shutdown.set())
    with httpx.Client(base_url=settings.gateway, timeout=15, follow_redirects=False) as client:
        runner = Runner(settings, client, DockerDriver(), shutdown)
        if args.once:
            return 0 if runner.poll() else 2
        serve(runner, shutdown)
    return 0


if __name__ == "__main__":
    sys.exit(main())
