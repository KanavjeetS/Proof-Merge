"""Run reproducible fresh HTTP fixture pairs and collect contract evidence."""

import hashlib
import platform
import sqlite3
from dataclasses import asdict
from pathlib import Path

from packages.adapters import model, sql
from packages.core.canonical import SCHEMA, digest
from packages.core.compare import Observation
from packages.core.policy import MODEL_ATTEMPTS, ORACLE_FAILURES, SQL_READS

from .orders import OrderCase, observe_orders
from .support import DUPLICATE, RETRY, TIMEOUT, VOTE, observe_support

LAB_KEY = "bundled-lab"
LAB_VERSION = "2"
PAIR_ORDERS = (("base", "head"), ("head", "base"), ("base", "head"))
_ORACLE_SOURCE = {"source": "lab.http", "version": "1", "completeness": "authoritative"}
_ORDERS = {
    "orders-1": OrderCase(1, 1),
    "orders-5": OrderCase(5, 5),
    "orders-20": OrderCase(20, 20),
    "orders-100": OrderCase(100, 100),
    "orders-empty": OrderCase(0, 5),
    "orders-page": OrderCase(10, 5, 3),
}
_SUPPORT = {
    "support-duplicate": DUPLICATE,
    "support-vote": VOTE,
    "support-retry": RETRY,
    "support-timeout": TIMEOUT,
}
CASES = (*_ORDERS, *_SUPPORT)


def lab_metrics(case: str) -> tuple[str, str]:
    return (ORACLE_FAILURES, SQL_READS if case in _ORDERS else MODEL_ATTEMPTS)


def lab_provenance(case: str) -> dict:
    """Fingerprint the actual deterministic scenario, not just a shared Python source file."""
    if case in _ORDERS:
        recipe: dict = asdict(_ORDERS[case])
        module = "orders.py"
    else:
        script = _SUPPORT[case]
        recipe = {
            "name": script.name, "base": script.base, "head": script.head, "status": script.expected_status,
            "replies": [[*key, asdict(reply)] for key, reply in sorted(script.fixture.items())],
        }
        module = "support.py"
    root = Path(__file__).resolve().parent
    sources = {
        name: hashlib.sha256((root / name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        for name in ("workloads.py", module)
    }
    return {
        "fixture_sha256": digest({"case": case, "recipe": recipe, "sources": sources}),
        "seed": 0,  # fixed scripted inputs; no RNG participates
        "environment": {
            "runner": LAB_KEY, "lab_version": LAB_VERSION, "database": "sqlite" if case in _ORDERS else "none",
        },
        "oracle": "lab.http version 1",
    }


def lab_descriptor(cases: tuple[str, ...] = CASES) -> dict:
    """Describe the bundled workload in the control plane's approved form."""
    return {
        "schema": SCHEMA,
        "kind": "bundled-lab",
        "accept_in_process_telemetry": False,
        "cases": [
            {
                "key": case,
                "metrics": sorted(lab_metrics(case)),
                "input_size": _ORDERS[case].input_size if case in _ORDERS else None,
                "holdout": False,
            }
            for case in cases
        ],
        "pricing": [],
    }


def run_lab_with_evidence(
    case: str | None = None,
) -> tuple[tuple[Observation, ...], tuple[Observation, ...], dict[str, dict]]:
    if case is not None and case not in CASES:
        raise ValueError(f"unknown lab case: {case}")

    observations: dict[str, list[Observation]] = {"base": [], "head": []}
    evidence: dict[str, dict] = {}
    for name in CASES if case is None else (case,):
        order_case = _ORDERS.get(name)
        _, metric = lab_metrics(name)
        counts: dict[str, list[int | None]] = {"base": [], "head": []}
        failures: dict[str, list[int | None]] = {"base": [], "head": []}
        attempts: dict[str, list[dict]] = {"base": [], "head": []}
        for pair, order in enumerate(PAIR_ORDERS, 1):
            for arm in order:
                if order_case is not None:
                    count, oracle, attempt = observe_orders(order_case, head=arm == "head")
                else:
                    count, oracle, attempt = observe_support(_SUPPORT[name], head=arm == "head")
                counts[arm].append(count)
                failures[arm].append(None if oracle == "missing" else int(oracle != "ok"))
                attempts[arm].append({"pair": pair, "oracle": oracle, **attempt})
        for arm in ("base", "head"):
            observations[arm] += [
                Observation(name, metric, tuple(counts[arm])),
                Observation(name, ORACLE_FAILURES, tuple(failures[arm])),
            ]
        evidence[name] = {
            "provenance_sha256": digest(lab_provenance(name)),
            "sources": {ORACLE_FAILURES: _ORACLE_SOURCE, metric: sql.SOURCE if order_case else model.SOURCE},
            "input_size": order_case.input_size if order_case else None,
            **attempts,
        }
    return tuple(observations["base"]), tuple(observations["head"]), evidence


def serialize(observations: tuple[Observation, ...]) -> list[dict]:
    return [{"case": item.case, "metric": item.metric, "samples": list(item.samples)} for item in observations]


def lab_evidence(comparison_digest: str, case: str | None = None) -> dict:
    """Run the lab and return a complete evidence document."""
    base, head, cases = run_lab_with_evidence(case)
    return {
        "schema": SCHEMA,
        "comparison_digest": comparison_digest,
        "observations": {"base": serialize(base), "head": serialize(head)},
        "cases": cases,
        "environment": {
            "lab": LAB_VERSION,
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "system": platform.system(),
        },
    }
