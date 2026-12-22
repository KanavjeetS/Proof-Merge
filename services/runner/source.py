"""Export a pinned tree from Git objects without checking it out.

Reading objects directly avoids checkout filters, hooks and archive attributes,
all of which the candidate revision controls.
"""

import hashlib
import io
import tarfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .revisions import GitMetadata, RevisionError, metadata_dir

MAX_FILES = 20_000
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_FILE_BYTES = 16 * 1024 * 1024
_FILE_MODES = {b"100644": 0o644, b"100755": 0o755}


class UnsupportedSource(ValueError):
    """The revision uses content that the runner does not execute."""


@dataclass(frozen=True, slots=True)
class SourceArchive:
    data: bytes
    sha256: str
    files: dict[str, bytes]


@dataclass(frozen=True, slots=True)
class _Entry:
    path: str
    mode: int
    oid: bytes
    size: int


def _safe_path(raw: bytes) -> str:
    try:
        path = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise UnsupportedSource("Source paths must be UTF-8") from None
    parts = PurePosixPath(path).parts
    if (
        path.startswith("/")
        or "\\" in path
        or not path.isprintable()
        or len(path) > 512
        or any(part in {"..", ".", ".git"} for part in parts)
    ):
        raise UnsupportedSource("The source contains an unsafe path")
    return path


def _entries(listing: bytes) -> list[_Entry]:
    entries = []
    for line in listing.split(b"\0"):
        if not line:
            continue
        header, _, raw_path = line.partition(b"\t")
        mode, kind, oid, size = header.split()
        if mode not in _FILE_MODES or kind != b"blob":
            raise UnsupportedSource("Symbolic links and submodules are unsupported")
        entries.append(_Entry(_safe_path(raw_path), _FILE_MODES[mode], oid, int(size)))
    if len(entries) > MAX_FILES:
        raise UnsupportedSource(f"The source has more than {MAX_FILES} files")
    if sum(entry.size for entry in entries) > MAX_SOURCE_BYTES or any(e.size > MAX_FILE_BYTES for e in entries):
        raise UnsupportedSource("The source exceeds the size limit")
    return sorted(entries, key=lambda entry: entry.path)


def _split_blobs(stream: bytes, entries: list[_Entry]) -> list[bytes]:
    blobs = []
    position = 0
    for entry in entries:
        end = stream.index(b"\n", position)
        if stream[position:end] != b"%s blob %d" % (entry.oid, entry.size):
            raise RevisionError("Git returned an unexpected object")
        start = end + 1
        blobs.append(stream[start:start + entry.size])
        position = start + entry.size + 1
    return blobs


def export_tree(root: Path, tree: str) -> SourceArchive:
    """Return a deterministic tar of regular files, plus the files for lockfile inspection."""
    root = root.resolve()
    git = GitMetadata(root, metadata_dir(root))
    listing = git.output(
        "ls-tree", "-r", "-z", "--long", "--full-tree", tree,
        failure="The pinned tree is unavailable.", limit=16 * 1024 * 1024,
    )
    entries = _entries(listing)
    stream = git.output(
        "cat-file", "--batch",
        failure="Pinned source objects are unavailable.",
        limit=MAX_SOURCE_BYTES + MAX_FILES * 128,
        data=b"".join(entry.oid + b"\n" for entry in entries),
    )
    blobs = _split_blobs(stream, entries)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for entry, blob in zip(entries, blobs, strict=True):
            member = tarfile.TarInfo(entry.path)
            member.size, member.mode, member.mtime = entry.size, entry.mode, 0
            archive.addfile(member, io.BytesIO(blob))
    data = buffer.getvalue()
    files = {entry.path: blob for entry, blob in zip(entries, blobs, strict=True)}
    return SourceArchive(data, hashlib.sha256(data).hexdigest(), files)
