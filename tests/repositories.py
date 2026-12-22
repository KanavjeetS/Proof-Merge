"""Build real Git repositories from the reference API revisions."""

import os
import subprocess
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


def commit(repo: Path, files: dict[str, str | bytes], message: str = "revision") -> str:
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
