"""Pin Git metadata in a trusted local checkout without materializing source."""

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

_HASH_LENGTHS = {"sha1": 40, "sha256": 64}
_HEX = re.compile(r"[0-9a-f]+")
_METADATA_TIMEOUT = 30.0
_MAX_RESULT_BYTES = 4096


class RevisionError(ValueError):
    """The requested revisions cannot be pinned as a complete comparison."""


@dataclass(frozen=True, slots=True)
class Commit:
    sha: str
    tree: str


@dataclass(frozen=True, slots=True)
class PinnedRevisions:
    base: Commit
    head: Commit
    merge_base: Commit
    object_format: str


def repository_identity(root: Path, base: Commit, object_format: str) -> str:
    """Record a credential-free GitHub origin, or an immutable content ID for local/other repos.

    This is metadata of a trusted checkout, not a proof of publisher identity. Never record raw
    remote URLs, local directories, usernames, query strings, or arbitrary hosts.
    """
    root = root.resolve()
    git = GitMetadata(root, metadata_dir(root))
    if "origin" in git.read("remote", failure="Unable to read remotes"):
        source = git.output("config", "--local", "--get", "remote.origin.url", failure="Unable to read origin")
        match = re.fullmatch(
            rb"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
            rb"([A-Za-z0-9-]{1,39})/([A-Za-z0-9_.-]{1,100})/?", source.strip(), re.IGNORECASE,
        )
        if match:
            owner, repo = [part.decode("ascii").lower() for part in match.groups()]
            if repo.removesuffix(".git") not in {"", ".", ".."}:
                return f"github.com/{owner}/{repo.removesuffix('.git')}"
    return f"git-content:{object_format}:{base.tree}"


def _git_executable(root: Path) -> Path:
    executable_name = "git.exe" if os.name == "nt" else "git"
    for entry in os.get_exec_path():
        directory = Path(entry.strip('"'))
        if not directory.is_absolute():
            continue
        candidate = (directory / executable_name).resolve()
        if not candidate.is_relative_to(root) and candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    raise RevisionError(
        "Git must be available on an absolute PATH outside the project."
    )


def metadata_dir(root: Path) -> Path:
    git_dir = root / ".git"
    if git_dir.resolve() != git_dir or not git_dir.is_dir():
        raise RevisionError("Select a project root with its own .git directory.")
    for entry in ("config", "HEAD", "objects"):
        location = git_dir / entry
        if location.resolve() != location:
            raise RevisionError("Git metadata must reside within the project.")
    for entry in (
        "commondir",
        "info/grafts",
        "objects/info/alternates",
        "objects/info/http-alternates",
    ):
        location = git_dir / entry
        if location.exists() or location.is_symlink():
            raise RevisionError(
                "Shared object stores and grafted histories are unsupported."
            )
    return git_dir


class GitMetadata:
    def __init__(self, root: Path, git_dir: Path) -> None:
        executable = _git_executable(root)
        self.working_dir = executable.parent
        self.command = (
            str(executable),
            "--no-replace-objects",
            "--no-optional-locks",
            "--no-lazy-fetch",
            "--git-dir",
            str(git_dir),
            "--work-tree",
            str(root),
            "-c",
            "core.fsmonitor=false",
        )
        self.env = {
            name: os.environ[name]
            for name in ("SystemRoot", "WINDIR")
            if name in os.environ
        }
        self.env.update(
            PATH=str(executable.parent),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_TERMINAL_PROMPT="0",
            GIT_ALLOW_PROTOCOL="",
            LC_ALL="C",
        )
        self.deadline = monotonic() + _METADATA_TIMEOUT

    def output(
        self, *arguments: str, failure: str, limit: int = _MAX_RESULT_BYTES, data: bytes | None = None
    ) -> bytes:
        """Run one built-in Git command with a clean environment and a bounded result."""
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise RevisionError("Git metadata lookup timed out.")
        try:
            result = subprocess.run(
                [*self.command, *arguments],
                cwd=self.working_dir,
                env=self.env,
                shell=False,
                input=data if data is not None else b"",
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=remaining,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise RevisionError("Git metadata lookup timed out.") from None
        except OSError:
            raise RevisionError("The Git executable could not be started.") from None
        if result.returncode != 0:
            raise RevisionError(failure)
        if len(result.stdout) > limit:
            raise RevisionError("Git returned an oversized response.")
        return result.stdout

    def read(self, *arguments: str, failure: str) -> list[str]:
        result = self.output(*arguments, failure=failure)
        if not result.isascii():
            raise RevisionError("Git returned an invalid metadata response.")
        return result.decode("ascii").splitlines()

    def commit(self, sha: str, width: int) -> Commit:
        selected = self.read(
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{sha}^{{commit}}",
            failure="A selected object does not resolve to a commit.",
        )
        if selected != [sha]:
            raise RevisionError("Select a commit ID directly.")
        tree = self.read(
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{sha}^{{tree}}",
            failure="A selected commit has no available tree.",
        )
        if len(tree) != 1 or not _is_oid(tree[0], width):
            raise RevisionError("Git returned an invalid tree ID.")
        return Commit(sha, tree[0])


def _is_oid(value: str, width: int) -> bool:
    return len(value) == width and _HEX.fullmatch(value) is not None


def pin_revisions(root: Path, base: str, head: str) -> PinnedRevisions:
    """Pin full commit IDs using Git with support for its --no-lazy-fetch flag.

    The explicit root must identify a trusted local clone with its own .git
    directory and complete history. Only built-in metadata commands run.
    """
    root = root.resolve()
    git = GitMetadata(root, metadata_dir(root))
    formats = git.read(
        "rev-parse",
        "--show-object-format",
        failure="Git cannot read this repository. Use a Git version with --no-lazy-fetch.",
    )
    if len(formats) != 1 or formats[0] not in _HASH_LENGTHS:
        raise RevisionError("Git returned an unsupported object format.")
    object_format = formats[0]
    width = _HASH_LENGTHS[object_format]
    base, head = base.lower(), head.lower()
    if not _is_oid(base, width) or not _is_oid(head, width):
        raise RevisionError(
            "Base and head must be full commit IDs in the repository's format."
        )
    shallow = git.read(
        "rev-parse",
        "--is-shallow-repository",
        failure="Git could not establish a complete history.",
    )
    if shallow != ["false"]:
        raise RevisionError(
            "Shallow histories are unsupported. Use a complete local clone."
        )

    pinned_base = git.commit(base, width)
    pinned_head = git.commit(head, width)
    merge_bases = git.read(
        "merge-base",
        "--all",
        base,
        head,
        failure="No common ancestor could be established for the selected commits.",
    )
    if len(merge_bases) != 1:
        raise RevisionError("The selected commits do not have a unique merge base.")
    merge_base = merge_bases[0]
    if not _is_oid(merge_base, width):
        raise RevisionError("Git returned an invalid merge-base ID.")
    if merge_base == base:
        pinned_merge_base = pinned_base
    elif merge_base == head:
        pinned_merge_base = pinned_head
    else:
        pinned_merge_base = git.commit(merge_base, width)
    return PinnedRevisions(pinned_base, pinned_head, pinned_merge_base, object_format)
