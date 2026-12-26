"""Run and replay the bundled offline lab."""

import hashlib
import platform
import sqlite3
from pathlib import Path

from evals.lab.workloads import CASES, LAB_VERSION, lab_descriptor, lab_evidence, lab_provenance
from packages.core.canonical import SCHEMA, digest
from packages.core.evidence import evaluate, parse_evidence
from packages.core.policy import parse_policy, policy_digest
from packages.core.replay import check_replay_identity
from packages.core.workload import parse_descriptor

MODE = "bundled-lab"
_COMPONENTS = ("packages/core", "packages/cli", "packages/adapters", "evals/lab")


def runtime() -> dict:
    """Pin the lab sources and interpreter so a replay can detect drift."""
    root = Path(__file__).resolve().parents[2]
    sources = {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        for component in _COMPONENTS
        for path in (root / component).rglob("*.py")
    }
    return {
        "lab_version": LAB_VERSION,
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "system": platform.system(),
        "machine": platform.machine(),
        "sqlite": sqlite3.sqlite_version,
        "source_sha256": digest(sources),
    }


def compare_lab(policy: dict, case: str | None) -> dict:
    """Run the lab and return the manifest, report and evidence for one new run."""
    parse_policy(policy)
    cases = (case,) if case else CASES
    descriptor = lab_descriptor(cases)
    manifest = {
        "schema": SCHEMA,
        "mode": MODE,
        "repository": "ProofMerge bundled lab (synthetic)",
        "base": "bundled-reference",
        "head": "bundled-regression",
        "cases": list(cases),
        "pairs": 3,
        "policy_sha256": policy_digest(policy),
        "workload": descriptor,
        "runtime": runtime(),
        "case_provenance": {name: lab_provenance(name) for name in cases},
    }
    evidence = lab_evidence(digest(manifest), case)
    report = evaluate(parse_evidence(evidence), policy, parse_descriptor(descriptor))
    return {"manifest": manifest, "report": report, "evidence": evidence}


def replay_lab(original: dict, case: str, _: object = None) -> dict:
    if original["manifest"]["runtime"] != runtime():
        raise ValueError("The original lab sources or runtime are unavailable")
    result = compare_lab(original["policy"], case)
    check_replay_identity(original["manifest"], result["manifest"])
    return result
