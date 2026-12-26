"""Disposable Linux guests on Docker. See docs/decisions/0002-guest-boundary.md.

Containers are labelled with their run and deadline, so a later sweep removes
anything that an interrupted supervisor could not.
"""

import hashlib
import json
import logging
import os
import secrets
import struct
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from queue import Empty, Queue

from .dependencies import canonical_name
from .fixture_image import assemble_image, fixture_base_pins

ROOT = Path(__file__).resolve().parents[2]
BASE_IMAGE = "python:3.11-slim-bookworm@sha256:239247b4474bd06f64928957080b8b3f0e6b889288c1d1c9cbe77ad489628254"
DATABASE_IMAGE = "postgres:16-alpine@sha256:20edbde7749f822887a1a022ad526fde0a47d6b2be9a8364433605cf65099416"
LABEL = "io.proofmerge.run"
DEADLINE_LABEL = "io.proofmerge.deadline"
MAX_OUTPUT_LINE = 8 * 1024 * 1024
COMMAND_TIMEOUT = 60
# The first use of an image may download it and always reads its layers from disk.
COLD_START_TIMEOUT = 300
DOWNLOAD_TIMEOUT = 900
CLEANUP_TIMEOUT = 120
_IMAGE_INPUTS = ("services/runner/image", "packages/adapters", "packages/core")
_HARDENING = (
    "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
    "--ipc", "private", "--log-driver", "none", "--restart", "no",
)


class GuestError(RuntimeError):
    """The guest infrastructure failed. This says nothing about the candidate."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class GuestStopped(GuestError):
    def __init__(self) -> None:
        super().__init__("stopped", "The comparison was stopped")


def _environment() -> dict[str, str]:
    """Pass Docker only what it needs to find its daemon, never the caller's secrets."""
    names = ("PATH", "SystemRoot", "WINDIR", "ProgramData", "ProgramFiles", "USERPROFILE", "HOME", "DOCKER_HOST",
             "DOCKER_CONTEXT", "DOCKER_CONFIG", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR", "XDG_RUNTIME_DIR")
    return {name: os.environ[name] for name in names if name in os.environ}


class Channel:
    """A guest process attached to this supervisor through its standard streams."""

    def __init__(self, arguments: list[str], secret_env: dict[str, str], trusted: bool = False) -> None:
        # Only the verifier is trusted to write to the operator's error messages.
        self._errors = tempfile.TemporaryFile() if trusted else None  # noqa: SIM115 - closed with the channel
        self._process = subprocess.Popen(
            ["docker", *arguments], env={**_environment(), **secret_env},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._errors or subprocess.DEVNULL,
        )
        self._lines: Queue[bytes | None] = Queue()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        assert self._process.stdout is not None
        while line := self._process.stdout.readline(MAX_OUTPUT_LINE + 1):
            self._lines.put(line)
            if len(line) > MAX_OUTPUT_LINE:
                break
        self._lines.put(None)

    def send(self, data: bytes) -> None:
        assert self._process.stdin is not None
        try:
            self._process.stdin.write(data)
            self._process.stdin.flush()
        except OSError:
            raise GuestError("guest_exited", "A guest exited before it received its input") from None

    def message(self, timeout: float, stop: threading.Event) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            if stop.is_set():
                raise GuestStopped
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GuestError("guest_timeout", "The verifier did not finish before its deadline")
            try:
                line = self._lines.get(timeout=min(0.5, remaining))
            except Empty:
                continue
            if line is None or len(line) > MAX_OUTPUT_LINE:
                raise GuestError("guest_exited", f"The verifier exited without a result: {self._last_error()}")
            try:
                value = json.loads(line)
            except ValueError:
                raise GuestError("guest_protocol", "The verifier sent an invalid message") from None
            if not isinstance(value, dict):
                raise GuestError("guest_protocol", "The verifier sent an invalid message")
            return value

    def _last_error(self) -> str:
        if self._errors is None:
            return "no error output"
        with suppress(subprocess.TimeoutExpired):
            self._process.wait(5)
        self._errors.seek(0, 2)
        self._errors.seek(max(0, self._errors.tell() - 4096))
        lines = self._errors.read().decode("utf-8", "replace").strip().splitlines()
        return lines[-1][:300] if lines else f"exit status {self._process.returncode}"

    def close(self) -> None:
        # Stop the client first. Closing a pipe while the reader thread waits on it would block for as long as it runs.
        self._process.kill()
        self._process.wait(10)
        self._reader.join(10)
        for stream in (self._process.stdin, self._process.stdout):
            if stream is not None:
                with suppress(OSError):
                    stream.close()
        if self._errors is not None:
            self._errors.close()


class DockerDriver:
    isolation = "container"
    resources = "2 vCPU, 1 GiB application, 512 MiB database, 256 MiB verifier"

    def __init__(self, *, reproducible: bool = False) -> None:
        self._image: str | None = None
        self._reproducible = reproducible

    def docker(
        self, *arguments: str, timeout: float = COMMAND_TIMEOUT, secret_env: dict[str, str] | None = None,
        preserve_output: bool = False,
    ) -> str:
        try:
            result = subprocess.run(
                ["docker", *arguments], env={**_environment(), **(secret_env or {})}, stdin=subprocess.DEVNULL,
                capture_output=True, timeout=timeout, check=False,
            )
        except FileNotFoundError:
            raise GuestError("docker_missing", "Install Docker to compare revisions") from None
        except subprocess.TimeoutExpired:
            raise GuestError("docker_timeout", f"docker {arguments[0]} timed out") from None
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", "replace").strip().splitlines() or ["no error output"]
            raise GuestError(
                "docker_failed", f"docker {arguments[0]} exited with {result.returncode}: {detail[-1][:300]}"
            )
        if preserve_output:
            return result.stdout.decode("utf-8", "strict")
        return result.stdout.decode("utf-8", "replace").strip()

    def check(self) -> str:
        """Return the server version after confirming that it runs Linux guests."""
        system, version = self.docker("version", "--format", "{{.Server.Os}} {{.Server.Version}}").split(" ", 1)
        if system != "linux":
            raise GuestError("docker_not_linux", "Switch Docker to Linux containers")
        if int(version.split(".")[0]) < 28:
            raise GuestError("docker_outdated", "Docker 28 or newer is required for isolated networks")
        return version

    def image(self) -> str:
        """Return the runner image ID, building it once for each version of its inputs."""
        if self._image:
            return self._image
        self.check()
        fingerprint = hashlib.sha256(BASE_IMAGE.encode())
        if self._reproducible:
            fingerprint.update(b"\0owned-overlay-image-v2")
        for directory in _IMAGE_INPUTS:
            for path in sorted((ROOT / directory).rglob("*")):
                if path.is_file() and path.suffix != ".pyc":
                    fingerprint.update(path.relative_to(ROOT).as_posix().encode() + b"\0")
                    fingerprint.update(path.read_bytes().replace(b"\r\n", b"\n"))
        tag = f"proofmerge-runner:{fingerprint.hexdigest()[:20]}"
        if self._reproducible:
            # Never trust a pre-existing mutable tag in the hosted evidence path.
            self._image = self._build_fixture_image(tag)
        else:
            try:
                self._image = self.docker("image", "inspect", tag, "--format", "{{.Id}}")
            except GuestError:
                self.docker(
                    "build", "-q", "-t", tag, "-f", str(ROOT / "services/runner/image/Dockerfile"),
                    "--build-arg", f"BASE={BASE_IMAGE}", str(ROOT), timeout=DOWNLOAD_TIMEOUT,
                )
                self._image = self.docker("image", "inspect", tag, "--format", "{{.Id}}")
        self._warm_database()
        return self._image

    def _build_fixture_image(self, tag: str) -> str:
        """Assemble a complete local image; report the daemon-inspected ID, never an input fingerprint."""
        # Bind a single manifest to the committed Python index, not to whatever a mutable tag resolves to.
        # Docker 28.0 has the buildx raw-inspect capability but not image inspect --platform (API 1.49).
        def raw(reference: str) -> str:
            return self.docker("buildx", "imagetools", "inspect", "--raw", reference,
                               preserve_output=True, timeout=DOWNLOAD_TIMEOUT)

        platform_ref, config_id = fixture_base_pins(BASE_IMAGE, raw)
        self.docker("pull", "--platform=linux/amd64", "-q", platform_ref, timeout=DOWNLOAD_TIMEOUT)
        metadata = self.docker("image", "inspect", platform_ref, "--format",
                               "{{.Os}}/{{.Architecture}} {{.Id}} {{json .RootFS.Layers}}")
        platform, base_id, layers = metadata.split(" ", 2)
        if platform != "linux/amd64" or base_id not in (config_id, platform_ref.split("@")[1]):
            raise GuestError("fixture_base_mismatch", "Daemon base platform or identity differs from pinned manifest")
        with tempfile.TemporaryDirectory(prefix="proofmerge-owned-image-") as directory:
            workspace = Path(directory)
            self.docker("image", "save", "-o", str(workspace / "base.tar"), platform_ref,
                        timeout=DOWNLOAD_TIMEOUT)
            self.docker("buildx", "build", "-q", "-f", str(ROOT / "services/runner/image/fixture.Dockerfile"),
                        "--platform", "linux/amd64", "--build-arg", f"BASE={platform_ref}", "--provenance=false",
                        "--sbom=false", "--output", f"type=local,dest={workspace / 'stage'}", str(ROOT),
                        timeout=DOWNLOAD_TIMEOUT)
            archive = workspace / "fixture.tar"
            identity = assemble_image(workspace / "base.tar", workspace / "stage/overlay.tar",
                                      tag, config_id, json.loads(layers), archive)
            self.docker("image", "load", "-q", "-i", str(archive), timeout=DOWNLOAD_TIMEOUT)
            actual = self.docker("image", "inspect", tag, "--format", "{{.Id}}")
            if not identity.owns(actual):
                raise GuestError("fixture_image_mismatch", "Loaded fixture ID differs from assembled image")
            logging.getLogger(__name__).warning("Owned fixture image: base=%s overlay=%s loaded=%s",
                                                base_id, identity.layer, actual)
            return actual

    def _warm_database(self) -> None:
        """Fetch the database image and start it once, so no measurement pays for either."""
        try:
            self.docker("image", "inspect", DATABASE_IMAGE, "--format", "{{.Id}}")
        except GuestError:
            self.docker("pull", "-q", DATABASE_IMAGE, timeout=DOWNLOAD_TIMEOUT)
        self.docker(
            "run", "--rm", "--network", "none", *_HARDENING, DATABASE_IMAGE, "postgres", "--version",
            timeout=COLD_START_TIMEOUT,
        )

    def installed(self) -> dict[str, str]:
        """List the distributions inside the image, which is the approved dependency set.

        Importing the server stack once also loads the image into memory, so the first measured arm does not wait for a
        slow disk.
        """
        container = f"proofmerge-{secrets.token_hex(6)}-image"
        try:
            listing = self.docker(
                "run", "--rm", "--name", container, "--network", "none", *_HARDENING, self.image(), "python", "-c",
                "import fastapi, psycopg, sqlalchemy, uvicorn; import json, importlib.metadata as m; "
                "print(json.dumps({d.name: d.version for d in m.distributions()}))",
                timeout=COLD_START_TIMEOUT,
            )
        except GuestError:
            # Docker keeps a container whose client gave up before it started.
            with suppress(GuestError):
                self.docker("rm", "-f", container, timeout=CLEANUP_TIMEOUT)
            raise
        return {canonical_name(name): version for name, version in json.loads(listing).items()}

    @contextmanager
    def arm(
        self, run: str, job: dict, source: bytes, environment: dict[str, str], seconds: float, stop: threading.Event
    ) -> Iterator[Channel]:
        """Start one fresh set of guests and destroy all of them on every exit path."""
        image = self.image()
        name = f"proofmerge-{secrets.token_hex(6)}"
        labels = ("--label", f"{LABEL}={run}", "--label", f"{DEADLINE_LABEL}={int(time.time() + seconds)}")
        channels: list[Channel] = []
        deadline = time.monotonic() + seconds
        application_env = {
            "OPENAI_BASE_URL": "http://verifier:8081/v1", "OPENAI_API_KEY": "fixture-only",
            "PROOFMERGE_APP": job["app"], **environment,
        }
        job = {**job, "admin_password": secrets.token_hex(16), "app_password": secrets.token_hex(16),
               "control_token": secrets.token_hex(16)}
        try:
            self.docker(
                "network", "create", "--internal", "--ipv6=false",
                "--opt", "com.docker.network.bridge.gateway_mode_ipv4=isolated", *labels, name,
            )
            if job["database"] == "postgresql":
                self._database(name, labels, job["admin_password"], deadline - time.monotonic())
                application_env["DATABASE_URL"] = f"postgresql+psycopg://app:{job['app_password']}@db:5432/app"
            elif job["database"] == "sqlite":
                application_env["DATABASE_URL"] = "sqlite:////srv/data/app.db"
                application_env["PROOFMERGE_CONTROL_TOKEN"] = job["control_token"]

            verifier = self._attach(
                name, "verifier", labels, image, "verifier.py", {}, memory="256m", cpus="0.5", trusted=True,
            )
            channels.append(verifier)
            verifier.send(json.dumps(job).encode() + b"\n")
            ready = verifier.message(deadline - time.monotonic(), stop)
            if ready.get("event") != "ready":
                raise GuestError("guest_protocol", "The verifier did not become ready")
            application = self._attach(name, "app", labels, image, "boot.py", application_env, memory="1g", cpus="1")
            channels.append(application)
            application.send(struct.pack(">Q", len(source)) + source)
            yield verifier
        finally:
            try:
                for channel in channels:
                    channel.close()
            finally:
                self._remove(name)

    def _attach(
        self, network: str, alias: str, labels: tuple[str, ...], image: str, script: str, env: dict[str, str],
        *, memory: str, cpus: str, trusted: bool = False,
    ) -> Channel:
        names = [argument for key in env for argument in ("--env", key)]
        return Channel(
            [
                "run", "--rm", "-i", "--name", f"{network}-{alias}", "--hostname", alias,
                "--network", network, "--network-alias", alias, *labels, *_HARDENING,
                "--memory", memory, "--memory-swap", memory, "--cpus", cpus, "--pids-limit", "128",
                "--tmpfs", "/srv:rw,noexec,nosuid,nodev,size=256m,uid=10001,gid=10001,mode=0700",
                "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m", *names, image, "python", script,  # noqa: S108
            ],
            env, trusted,
        )

    def _database(self, network: str, labels: tuple[str, ...], password: str, seconds: float) -> None:
        self.docker(
            "run", "-d", "--rm", "--name", f"{network}-db", "--network", network, "--network-alias", "db", *labels,
            "--read-only", "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
            "--user", "postgres", "--log-driver", "none",
            "--memory", "512m", "--memory-swap", "512m", "--cpus", "1", "--pids-limit", "128", "--shm-size", "64m",
            "--tmpfs", "/var/lib/postgresql/data:rw,noexec,nosuid,nodev,size=384m,uid=70,gid=70,mode=0700",
            "--tmpfs", "/var/run/postgresql:rw,noexec,nosuid,nodev,size=1m,uid=70,gid=70",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=16m",  # noqa: S108
            "--env", "POSTGRES_PASSWORD", "--env", "POSTGRES_DB=app", DATABASE_IMAGE,
            "-c", "shared_preload_libraries=pg_stat_statements", "-c", "pg_stat_statements.track=all",
            "-c", "pg_stat_statements.track_utility=on", "-c", "pg_stat_statements.track_planning=on",
            # The verifier compares plans with calls, so every execution must be planned.
            "-c", "plan_cache_mode=force_custom_plan",
            "-c", "pg_stat_statements.max=5000", "-c", "pg_stat_statements.save=off",
            "-c", "fsync=off", "-c", "full_page_writes=off", "-c", "synchronous_commit=off",
            "-c", "shared_buffers=64MB", "-c", "max_connections=40", "-c", "autovacuum=off",
            secret_env={"POSTGRES_PASSWORD": password}, timeout=max(1.0, seconds),
        )

    def _remove(self, name: str) -> None:
        """Remove one arm's containers and network, or raise. The network goes last, as proof that nothing uses it."""
        attached = self.docker("ps", "-aq", "--filter", f"network={name}", timeout=CLEANUP_TIMEOUT).split()
        names = [f"{name}-{role}" for role in ("app", "verifier", "db")]
        # A name that never started makes the command fail after it has removed the others.
        with suppress(GuestError):
            self.docker("rm", "-f", "-v", *attached, *names, timeout=CLEANUP_TIMEOUT)
        for attempt in range(5):
            try:
                self.docker("network", "rm", name, timeout=CLEANUP_TIMEOUT)
                return
            except GuestError:
                if not self.docker("network", "ls", "-q", "--filter", f"name={name}", timeout=CLEANUP_TIMEOUT):
                    return
                time.sleep(0.2 * (attempt + 1))
        raise GuestError("cleanup_failed", "A guest network could not be removed")

    def survivors(self, run: str | None = None) -> list[str]:
        """List guest containers and networks that still exist, for one run or for all."""
        label = f"label={LABEL}={run}" if run else f"label={LABEL}"
        return [
            *self.docker("ps", "-a", "--filter", label, "--format", "{{.Names}}").split(),
            *self.docker("network", "ls", "--filter", label, "--format", "{{.Name}}").split(),
        ]

    def sweep(self) -> int:
        """Remove guests whose deadline has passed because their supervisor disappeared."""
        removed = 0
        template = f'{{{{.Name}}}} {{{{.Label "{DEADLINE_LABEL}"}}}}'
        listing = self.docker("network", "ls", "--filter", f"label={LABEL}", "--format", template)
        for line in listing.splitlines():
            name, _, deadline = line.partition(" ")
            if deadline.isdigit() and int(deadline) < time.time():
                self._remove(name)
                removed += 1
        return removed
