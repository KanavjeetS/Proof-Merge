"""Serialization and local storage for the trusted lab."""

from pathlib import Path
from uuid import UUID, uuid4

from packages.core.canonical import MAX_JSON_BYTES, SCHEMA, canonical_json, digest, parse_json_object
from packages.core.replay import ParentKind, lineage_kind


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


def save_comparison(runs_dir: Path, policy: dict, result: dict, parent_id: str | None = None,
                    parent_kind: ParentKind | None = None) -> str:
    """Write the same exportable receipt for CLI, lab and benchmark runner results."""
    run_id = str(uuid4())
    prefix = "" if runs_dir.resolve() == Path(".proofmerge/runs").resolve() else "--runs-dir <RUNS_DIR> "
    suffix = " --repo <REPO> --workload <WORKLOAD>" if result["manifest"]["mode"] == "revisions" else ""
    for finding in result["report"]["findings"]:
        finding["replay_command"] = f"proofmerge {prefix}replay {run_id} --case {finding['case']}{suffix}"
    artifact = {**result, "schema": SCHEMA, "id": run_id, "parent_id": parent_id, "parent_kind": parent_kind,
                "comparison_sha256": digest(result["manifest"]), "policy": policy}
    lineage_kind(artifact)
    save_run(runs_dir, artifact)
    return run_id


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
