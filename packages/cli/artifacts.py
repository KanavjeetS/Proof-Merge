"""Serialization and local storage for the trusted lab."""

from pathlib import Path
from uuid import UUID

from packages.core.canonical import MAX_JSON_BYTES, SCHEMA, canonical_json, digest, parse_json_object


def read_json(path: Path) -> dict:
    with path.open("rb") as stream:
        return parse_json_object(stream.read(MAX_JSON_BYTES + 1))


def save_run(runs_dir: Path, artifact: dict) -> None:
    data = canonical_json({"artifact": artifact, "sha256": digest(artifact)}) + b"\n"
    if len(data) > MAX_JSON_BYTES:
        raise ValueError("Run exceeds the local evidence size limit")
    run_dir = runs_dir / artifact["id"]
    run_dir.mkdir(mode=0o700, parents=True)
    pending = run_dir / "report.tmp"
    with pending.open("xb") as stream:
        stream.write(data)
    pending.replace(run_dir / "report.json")


def load_run(runs_dir: Path, run_id: str) -> dict:
    if str(UUID(run_id)) != run_id:
        raise ValueError("Expected a canonical run UUID")
    path = runs_dir.resolve() / run_id / "report.json"
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("Run evidence may not use symbolic links")
    try:
        envelope = read_json(path)
    except FileNotFoundError:
        raise ValueError(f"Run evidence is inaccessible for {run_id}") from None
    artifact = envelope.get("artifact")
    if (
        not isinstance(artifact, dict)
        or artifact.get("schema") != SCHEMA
        or artifact.get("id") != run_id
        or envelope.get("sha256") != digest(artifact)
    ):
        raise ValueError("Run evidence has an invalid schema or digest")
    return artifact
