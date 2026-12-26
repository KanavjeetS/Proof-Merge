"""Run matched pairs of pinned revisions and assemble contract evidence."""

import threading
import time
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Protocol

from packages.core.canonical import SCHEMA
from packages.core.compare import REQUIRED_PAIRS
from packages.core.fields import ContractError
from packages.core.policy import MODEL_ATTEMPTS, ORACLE_FAILURES, SQL_READS
from packages.core.workload import Case, Intervention, Workload

PAIR_ORDERS = (("base", "head"), ("head", "base"), ("base", "head"))
RUN_SECONDS = 15 * 60
ARM_SECONDS = 240
STARTUP_SECONDS = 90
REQUEST_SECONDS = 30
NOOP_ENV = {"APP_PROOFMERGE_NOOP": "1"}
_HTTP_SOURCE = {"source": "verifier.http", "version": "1", "completeness": "authoritative"}
_MODEL_SOURCE = {"source": "verifier.model_gateway", "version": "1", "completeness": "authoritative"}
_MISSING_SOURCE = {"source": "none", "version": "1", "completeness": "missing"}


class Results(Protocol):
    def message(self, timeout: float, stop: threading.Event) -> dict: ...


class GuestDriver(Protocol):
    isolation: str
    resources: str

    def arm(
        self, run: str, job: dict, source: bytes, environment: dict[str, str], seconds: float, stop: threading.Event
    ) -> AbstractContextManager[Results]: ...


@dataclass(frozen=True, slots=True)
class Plan:
    run: str
    comparison_digest: str
    workload: Workload
    fixture: str
    base: bytes
    head: bytes
    cases: tuple[Case, ...]
    interventions: tuple[Intervention, ...] = ()
    environment: dict[str, str] = field(default_factory=dict)
    provenance: dict[str, str] = field(default_factory=dict)


class _Arm:
    """Samples collected for one revision and configuration."""

    def __init__(self, cases: tuple[Case, ...]) -> None:
        self._cases = cases
        self.attempts: dict[str, list[dict]] = {case.key: [] for case in cases}
        self.samples: dict[tuple[str, str], list[int | None]] = {
            (case.key, metric): [] for case in cases for metric in case.metrics
        }

    def add(self, pair: int, results: dict[str, dict]) -> None:
        for case in self._cases:
            result = results.get(case.key)
            oracle = result["oracle"] if result else "missing"
            statements = result["sql"] if result else None
            model = result["model"] if result else []
            complete = {
                ORACLE_FAILURES: oracle != "missing",
                SQL_READS: oracle == "ok" and statements is not None,
                MODEL_ATTEMPTS: oracle == "ok" and result is not None and result["model_complete"],
            }
            counts = {
                ORACLE_FAILURES: int(oracle != "ok"),
                SQL_READS: sum(row["calls"] for row in statements or []),
                MODEL_ATTEMPTS: len(model),
            }
            for metric in case.metrics:
                self.samples[case.key, metric].append(counts[metric] if complete[metric] else None)
            self.attempts[case.key].append({
                "pair": pair, "http_status": result["http_status"] if result else None, "oracle": oracle,
                "sql": statements or [], "model": model, "duration_ms": result["duration_ms"] if result else None,
            })

    def observations(self) -> list[dict]:
        return [
            {"case": case, "metric": metric, "samples": samples} for (case, metric), samples in self.samples.items()
        ]


class Supervisor:
    """Alternate the arms of three pairs, each on fresh guests, within one hard deadline."""

    def __init__(self, driver: GuestDriver, stop: threading.Event | None = None, seconds: float = RUN_SECONDS) -> None:
        self._driver = driver
        self._stop = stop or threading.Event()
        self._deadline = time.monotonic() + seconds
        self._limitations: dict[str, str] = {}
        self._timing = {"startup-ms": 0, "arms": 0}
        self._sql_source: dict[str, str] | None = None

    def run(self, plan: Plan) -> dict:
        if not plan.cases:
            raise ContractError("No case is selected")
        arms = {"base": _Arm(plan.cases), "head": _Arm(plan.cases)}
        sources = {"base": plan.base, "head": plan.head}
        for pair, order in enumerate(PAIR_ORDERS, 1):
            for name in order:
                arms[name].add(pair, self._measure(plan, sources[name], {}, name))
        interventions = [self._intervene(plan, item) for item in plan.interventions]
        return {
            "schema": SCHEMA,
            "comparison_digest": plan.comparison_digest,
            "observations": {name: arm.observations() for name, arm in arms.items()},
            "cases": {
                case.key: {
                    **({"provenance_sha256": plan.provenance[case.key]} if plan.provenance else {}),
                    "sources": self._sources(case), "input_size": case.input_size,
                    "base": arms["base"].attempts[case.key], "head": arms["head"].attempts[case.key],
                }
                for case in plan.cases
            },
            "interventions": interventions,
            "limitations": [{"code": code, "detail": text} for code, text in sorted(self._limitations.items())],
            "timing": self._timing,
            "environment": {
                **plan.environment, "isolation": self._driver.isolation, "resources": self._driver.resources,
            },
        }

    def one_arm(self, plan: Plan, name: str, pair: int) -> dict:
        """Measure one arm for a separate-job owned-fixture verification.

        This is raw evidence only; no verdict is emitted until all six independent
        job receipts have been checked and assembled by the caller.
        """
        if name not in ("base", "head") or type(pair) is not int or not 1 <= pair <= REQUIRED_PAIRS:
            raise ContractError("Expected a named comparison arm and pair 1–3")
        if not plan.cases or plan.interventions or self._timing["arms"]:
            raise ContractError("One-arm verification requires a fresh supervisor and no intervention")
        arm = _Arm(plan.cases)
        arm.add(pair, self._measure(plan, plan.base if name == "base" else plan.head, {}, name))
        return {"observations": arm.observations(),
                "cases": {case.key: {"sources": self._sources(case), "input_size": case.input_size,
                                     "provenance_sha256": plan.provenance[case.key],
                                     "attempt": arm.attempts[case.key][0]} for case in plan.cases},
                "limitations": [{"code": code, "detail": text} for code, text in sorted(self._limitations.items())],
                "timing": self._timing}

    def _intervene(self, plan: Plan, intervention: Intervention) -> dict:
        """Run the head with one registered change, and with a no-op control, on fresh guests."""
        trials = {"intervened": (_Arm(plan.cases), intervention.env), "noop": (_Arm(plan.cases), NOOP_ENV)}
        for pair in range(1, REQUIRED_PAIRS + 1):
            for name in ("intervened", "noop") if pair % 2 else ("noop", "intervened"):
                arm, environment = trials[name]
                arm.add(pair, self._measure(plan, plan.head, environment, name))
        return {
            "key": intervention.key, "kind": intervention.kind,
            "observations": {name: arm.observations() for name, (arm, _) in trials.items()},
        }

    def _sources(self, case: Case) -> dict[str, dict[str, str]]:
        origins = {
            ORACLE_FAILURES: _HTTP_SOURCE,
            MODEL_ATTEMPTS: _MODEL_SOURCE,
            SQL_READS: self._sql_source or _MISSING_SOURCE,
        }
        return {metric: origins[metric] for metric in case.metrics}

    def _measure(self, plan: Plan, source: bytes, change: dict[str, str], name: str) -> dict[str, dict]:
        """Measure every case once on one fresh set of guests, keyed by case."""
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            self._limitations["deadline_exceeded"] = "The comparison reached its time limit before every pair ran"
            return {}
        seconds = min(ARM_SECONDS, remaining)
        environment = {**plan.workload.env, **change}
        with self._driver.arm(plan.run, job_for(plan), source, environment, seconds, self._stop) as channel:
            result = channel.message(seconds, self._stop)
        if result.get("failure"):
            self._limitations[result["failure"]] = f"The {name} application did not start"
            return {}
        self._timing["arms"] += 1
        self._timing["startup-ms"] += int(result["startup_ms"])
        self._sql_source = result["sql_source"] or self._sql_source
        return {item["case"]: item for item in result["cases"]}


def job_for(plan: Plan) -> dict:
    """Build the verifier's job. The oracle and the scripted replies never reach the application."""
    workload = plan.workload
    return {
        "app": workload.app,
        "database": workload.database,
        "fixture": plan.fixture,
        "warmup": workload.warmup or "/",
        "startup_timeout": STARTUP_SECONDS,
        "model_fixtures": [
            {
                "key": item.key, "fingerprint": item.fingerprint, "repeat_last": item.repeat_last,
                "replies": [{"status": r.status, "content": r.content, "usage": r.usage} for r in item.replies],
            }
            for item in workload.model_fixtures
        ],
        "cases": [
            {
                "key": case.key, "method": case.method, "path": case.path, "body": case.body, "status": case.status,
                "expected": case.expected, "timeout": REQUEST_SECONDS,
            }
            for case in plan.cases
        ],
    }

