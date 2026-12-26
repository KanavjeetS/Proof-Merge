"""Compare exact replay measurement inputs without any I/O."""

from typing import Literal

from .canonical import digest
from .evidence import evaluate, parse_evidence
from .workload import parse_descriptor

ParentKind = Literal["replay", "patch"]


def check_replay_identity(parent: dict, child: dict) -> None:
    """Require the same measurement inputs for each selected case, not just a matching UUID.

    A replay may select fewer cases and uses explicit pinned commits. Parent linkage
    records provenance; it does not authenticate an untrusted writer.
    """
    keys: tuple[str, ...] = ("schema", "mode", "repository", "base", "head", "pairs", "policy_sha256")
    if parent.get("mode") == "revisions":
        keys += ("workload", "runner", "source_sha256", "lockfile_sha256", "object_format", "interventions")
        descriptor_key = "descriptor"
    elif parent.get("mode") == "bundled-lab":
        keys += ("runtime",)
        descriptor_key = "workload"
    else:
        raise ValueError("Unknown replay mode")
    if any(key not in parent or key not in child or digest(parent[key]) != digest(child[key]) for key in keys):
        raise ValueError("Replay uses different pinned measurement inputs")
    if digest(parent.get("admission")) != digest(child.get("admission")):
        raise ValueError("Replay uses different benchmark admission")
    names = child["cases"]
    if not names or len(names) != len(set(names)) or not set(names) <= set(parent["cases"]):
        raise ValueError("Replay contains cases absent from the parent")
    for name in names:
        if digest(parent["case_provenance"].get(name)) != digest(child["case_provenance"].get(name)):
            raise ValueError("Replay uses different case provenance")
    descriptor = parent[descriptor_key]
    selected = {**descriptor, "cases": [case for case in descriptor["cases"] if case["key"] in names]}
    if digest(selected) != digest(child[descriptor_key]):
        raise ValueError("Replay uses a different selected workload descriptor")


def lineage_kind(artifact: dict) -> ParentKind | None:
    """Read explicit lineage, or infer old schema-1 patch links from their verification record."""
    parent = artifact.get("parent_id")
    patch = "verifies" in artifact["manifest"]
    kind = artifact.get("parent_kind", "patch" if patch else "replay" if parent is not None else None)
    if parent is None:
        if kind is not None or patch:
            raise ValueError("Run has lineage metadata without a parent")
        return None
    if kind == "patch" and patch:
        return "patch"
    if kind == "replay" and not patch:
        return "replay"
    raise ValueError("Run lineage kind does not match its verification metadata")


def check_patch_manifest(parent: dict, child: dict) -> None:
    """Verify a patched head, distinct from the exact-replay contract."""
    manifest = parent["manifest"]
    if manifest.get("mode") != "revisions" or child.get("mode") != "revisions":
        raise ValueError("Patch verification requires pinned Git revisions")
    keys = ("schema", "repository", "base", "object_format", "pairs", "policy_sha256", "workload", "runner")
    if any(key not in manifest or key not in child or digest(manifest[key]) != digest(child[key]) for key in keys):
        raise ValueError("Patch verification changed the original pinned base, workload or environment")
    for key in ("source_sha256", "lockfile_sha256"):
        if child[key]["base"] != manifest[key]["base"]:
            raise ValueError("Patch verification changed the original source base")
    if child["head"] == manifest["head"] or child.get("comparison") != "explicit" or "admission" in child:
        raise ValueError("Patch verification requires a new explicit head without benchmark admission")
    evidence = parse_evidence(parent["evidence"])
    if not digest(manifest) == parent["comparison_sha256"] == evidence.comparison_digest:
        raise ValueError("Original patch comparison has inconsistent evidence identity")
    if digest(parent["policy"]) != manifest["policy_sha256"]:
        raise ValueError("Original patch comparison has inconsistent policy identity")
    report = evaluate(evidence, parent["policy"], parse_descriptor(manifest["descriptor"]))
    expected = {"run": parent["id"], "head": manifest["head"],
                "comparison_sha256": parent["comparison_sha256"],
                "findings": [item["key"] for item in report["findings"]]}
    if not expected["findings"] or digest(child.get("verifies")) != digest(expected):
        raise ValueError("Patch verification does not reference the original pinned findings")
