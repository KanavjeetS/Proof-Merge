"""Private storage for redacted evidence objects."""

import hashlib
import os
import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Protocol
from uuid import UUID, uuid4

MAX_OBJECT_BYTES = 1_048_576
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_OBJECT_KEY = re.compile(rf"{_UUID}/{_UUID}/{_UUID}/[a-z0-9][a-z0-9._-]{{0,127}}")


class EvidenceStore(Protocol):
    def put(self, object_key: str, data: bytes) -> str: ...
    def get(self, object_key: str, digest: str) -> bytes: ...
    def delete(self, object_key: str) -> None: ...
    def list_objects(self) -> Iterator[tuple[str, float]]: ...


class EvidenceUnavailable(LookupError):
    """The object is missing or no longer matches its recorded digest."""


class FilesystemStore:
    """Store objects under one private directory, keyed by organisation, repository and run."""

    def __init__(self, root: Path) -> None:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._root = root.resolve()

    def _path(self, object_key: str) -> Path:
        if not _OBJECT_KEY.fullmatch(object_key):
            raise ValueError("Invalid evidence object key")
        path = self._root.joinpath(*object_key.split("/"))
        if not path.resolve().is_relative_to(self._root):
            raise ValueError("Evidence objects must stay inside the store")
        return path

    def put(self, object_key: str, data: bytes) -> str:
        """Write atomically and return the SHA-256 digest to record with the run."""
        if len(data) > MAX_OBJECT_BYTES:
            raise ValueError("Evidence exceeds the object size limit")
        path = self._path(object_key)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        pending = path.with_name(f".{uuid4().hex}.tmp")
        try:
            with pending.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)
        return hashlib.sha256(data).hexdigest()

    def get(self, object_key: str, digest: str) -> bytes:
        try:
            with self._path(object_key).open("rb") as stream:
                data = stream.read(MAX_OBJECT_BYTES + 1)
        except FileNotFoundError:
            raise EvidenceUnavailable("Evidence object is missing") from None
        if hashlib.sha256(data).hexdigest() != digest:
            raise EvidenceUnavailable("Evidence object does not match its digest")
        return data

    def delete(self, object_key: str) -> None:
        self._path(object_key).unlink(missing_ok=True)

    def delete_repository(self, org_id: UUID, repo_id: UUID) -> None:
        """Remove every file of one repository, including partial writes that have no object key."""
        path = self._root / str(org_id) / str(repo_id)
        if path.exists():
            shutil.rmtree(path)

    def list_objects(self) -> Iterator[tuple[str, float]]:
        """Yield stored keys with their modification times so orphans can be collected."""
        for path in self._root.glob("*/*/*/*"):
            object_key = path.relative_to(self._root).as_posix()
            if path.is_file() and _OBJECT_KEY.fullmatch(object_key):
                yield object_key, path.stat().st_mtime
