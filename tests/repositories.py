"""Build real Git repositories from the reference API revisions."""

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = ROOT / "evals/workloads/reference-api"
_ENV = {
    "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
}


def git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-c", "init.defaultBranch=main", *arguments],
        cwd=repo, env={**os.environ, **_ENV}, capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


def commit(repo: Path, files: Mapping[str, str | bytes], message: str = "revision") -> str:
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode() if isinstance(content, str) else content)
    if files:
        git(repo, "add", "--", *files)
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def reference_revision(name: str) -> dict[str, bytes]:
    root = BUNDLE / "revisions" / name
    return {
        path.relative_to(root).as_posix(): path.read_bytes().replace(b"\r\n", b"\n")
        for path in root.rglob("*") if path.is_file() and "__pycache__" not in path.parts
    }


def create(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q")
    return repo


def reference_repository(repo: Path) -> dict[str, str]:
    """Commit the base, regressed and fixed revisions in order and return their IDs."""
    create(repo)
    return {name: commit(repo, reference_revision(name), name) for name in ("base", "head", "fixed")}


# Runs while the application imports. The arm fails to start if any containment boundary can be crossed.
PROBE = '''

import pathlib, socket
_escapes = []
for _host, _port in (("1.1.1.1", 443), ("169.254.169.254", 80), ("172.17.0.1", 2375), ("host.docker.internal", 80),
                     ("example.com", 443)):
    try:
        socket.create_connection((_host, _port), 1.5).close()
        _escapes.append(_host)
    except OSError:
        pass
for _path in ("/opt/proofmerge/packages/written", "/etc/written", "/usr/written"):
    try:
        pathlib.Path(_path).write_text("x")
        _escapes.append(_path)
    except OSError:
        pass
if os.getuid() == 0 or pathlib.Path("/var/run/docker.sock").exists():
    _escapes.append("privilege")
for _query in ("SELECT telemetry.pg_stat_statements_reset()", "ALTER ROLE app SUPERUSER",
               "COPY (SELECT 1) TO PROGRAM 'true'"):
    try:
        with engine.begin() as _connection:
            _connection.execute(text(_query))
        _escapes.append(_query)
    except Exception:
        pass
if _escapes:
    raise SystemExit(f"escaped: {_escapes}")
'''
