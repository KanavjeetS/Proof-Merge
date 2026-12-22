"""Run the coordinator: receipt intake, check publication and maintenance."""

import json
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from services.common.database import connect
from services.common.evidence_store import FilesystemStore

from .github import DEFAULT_API_URL, GitHubApp, api_url
from .intake import Intake
from .maintenance import Maintenance
from .metrics import Heartbeat, render, serve
from .publisher import Publisher

IDLE_SECONDS = 2.0
MAINTENANCE_SECONDS = 30.0
DRAIN_LIMIT = 50
_LOG = logging.getLogger("services.worker")


class SettingsError(ValueError):
    """The environment does not describe a runnable worker."""


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str
    org_id: UUID
    public_url: str
    evidence_dir: Path
    app_id: int | None
    private_key_file: Path | None
    github_api_url: str
    metrics_address: str


def load_settings(environment: Mapping[str, str]) -> Settings:
    def required(name: str) -> str:
        value = environment.get(name, "")
        if not value:
            raise SettingsError(f"{name} is required")
        return value

    public_url = required("PROOFMERGE_PUBLIC_URL").rstrip("/")
    if urlsplit(public_url).scheme not in ("http", "https") or not urlsplit(public_url).netloc:
        raise SettingsError("PROOFMERGE_PUBLIC_URL must be an http or https URL")
    app_id = environment.get("PROOFMERGE_GITHUB_APP_ID", "")
    key_file = environment.get("PROOFMERGE_GITHUB_PRIVATE_KEY_FILE", "")
    if bool(app_id) != bool(key_file):
        raise SettingsError("Set both the GitHub App ID and its private key file, or neither")
    try:
        return Settings(
            required("PROOFMERGE_WORKER_DATABASE_URL"),
            UUID(required("PROOFMERGE_ORG_ID")),
            public_url,
            Path(required("PROOFMERGE_EVIDENCE_DIR")),
            int(app_id) if app_id else None,
            Path(key_file) if key_file else None,
            api_url(environment.get("PROOFMERGE_GITHUB_API_URL") or DEFAULT_API_URL),
            environment.get("PROOFMERGE_METRICS_ADDR") or "127.0.0.1:9464",
        )
    except SettingsError:
        raise
    except ValueError as error:
        raise SettingsError(f"Invalid worker setting: {error}") from None


class JsonFormatter(logging.Formatter):
    """One JSON object per line. Exception messages are omitted because they may quote data."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        for name in ("reason", "error_type", "step"):
            if hasattr(record, name):
                entry[name] = getattr(record, name)
        return json.dumps(entry)


def run_step(name: str, step: Callable[[], object]) -> bool:
    """Run one unit of work so that its failure cannot stop the other steps."""
    try:
        return bool(step())
    except Exception as error:
        _LOG.error("worker step failed", extra={"step": name, "error_type": type(error).__name__})
        return False


def run_loop(
    queues: Mapping[str, Callable[[], bool]],
    sweeps: tuple[Callable[[], object], ...],
    stop: threading.Event,
    heartbeat: Heartbeat,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    maintenance_due = clock()
    while not stop.is_set():
        busy = False
        if clock() >= maintenance_due:
            for sweep in sweeps:
                run_step("maintenance", sweep)
                heartbeat.beat()
            maintenance_due = clock() + MAINTENANCE_SECONDS
        for name, step in queues.items():
            for _ in range(DRAIN_LIMIT):
                if stop.is_set() or not run_step(name, step):
                    break
                busy = True
                heartbeat.beat()
        heartbeat.beat()
        if not busy:
            stop.wait(IDLE_SECONDS)


def main() -> int:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        settings = load_settings(os.environ)
        private_key = settings.private_key_file.read_text("utf-8") if settings.private_key_file else None
    except (SettingsError, OSError) as error:
        _LOG.error("worker is not configured", extra={"reason": str(error)})
        return 3
    engine = connect(settings.database_url)
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    heartbeat = Heartbeat()
    server = serve(settings.metrics_address, partial(render, engine, settings.org_id), heartbeat)
    maintenance = Maintenance(engine, settings.org_id, FilesystemStore(settings.evidence_dir))
    queues: dict[str, Callable[[], bool]] = {}
    with httpx.Client() as client:
        if settings.app_id is None or private_key is None:
            _LOG.warning("GitHub App is not configured: intake and check publication are disabled")
        else:
            github = GitHubApp(settings.app_id, private_key, client, settings.github_api_url)
            queues["intake"] = Intake(engine, settings.org_id, github).process_next
            queues["publisher"] = Publisher(engine, settings.org_id, github, settings.public_url).deliver_next
        _LOG.info("worker started")
        try:
            run_loop(queues, maintenance.sweeps(), stop, heartbeat)
        finally:
            server.shutdown()
            server.server_close()
            engine.dispose()
    _LOG.info("worker stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
