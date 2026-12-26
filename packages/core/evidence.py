"""Validate runner evidence and derive every verdict from its raw observations.

Runners report counts, never decisions. The CLI and the control plane call
`evaluate` with the approved policy and workload, so a compromised or outdated
runner cannot declare its own result.
"""

import re
from dataclasses import dataclass

from .canonical import SCHEMA, is_digest
from .compare import REQUIRED_PAIRS, Observation, compare
from .fields import ContractError, choice, integer, items, key, record, string, unique
from .policy import MODEL_ATTEMPTS, ORACLE_FAILURES, SQL_READS, UNITS, parse_policy
from .usage import (
    BillingKey,
    ChargeState,
    ProviderUsage,
    RateCard,
    UsageAttempt,
    UsageMapping,
    UsageProvenance,
    estimate_cost,
    normalize_usage,
)
from .workload import INTERVENTION_KINDS, Descriptor, parse_usage

ORACLES = ("ok", "missing", "status", "schema", "invariants")
COMPLETENESS = ("authoritative", "supplemental", "missing")
OUTCOMES = ("success", "rate_limited", "server_error", "timeout", "fixture_missing", "unsupported")
REASONS = ("initial", "repeat", "retry")
_OPERATION = re.compile(r"[A-Z]{2,16}( [a-z0-9_.?*-]{1,128})?")
_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}")
_MAX_COUNT = 1_000_000


@dataclass(frozen=True, slots=True)
class Evidence:
    comparison_digest: str
    base: tuple[Observation, ...]
    head: tuple[Observation, ...]
    cases: dict[str, dict]
    interventions: tuple[dict, ...]
    limitations: tuple[dict, ...]
    terminal: str | None = None


def parse_evidence(document: object) -> Evidence:
    """Reject unknown fields, duplicate observations and implausible counts."""
    fields = record(
        document,
        "evidence",
        ("schema", "comparison_digest", "observations", "cases", "environment"),
        ("interventions", "timing", "limitations", "terminal"),
    )
    if type(fields["schema"]) is not int or fields["schema"] != SCHEMA:
        raise ContractError("Expected version 1 evidence")
    if not is_digest(fields["comparison_digest"]):
        raise ContractError("comparison_digest must be a SHA-256 digest")
    arms = record(fields["observations"], "observations", ("base", "head"))
    cases = fields["cases"]
    if not isinstance(cases, dict) or len(cases) > 200:
        raise ContractError("cases must be an object with at most 200 entries")
    for name, value in cases.items():
        _case(key(name, "case key"), value)
    _scalars(fields["environment"], "environment", text=True)
    _scalars(fields.get("timing", {}), "timing", text=False)
    interventions = items(fields.get("interventions", []), "interventions", 10)
    for value in interventions:
        entry = record(value, "intervention", ("key", "kind", "observations"))
        key(entry["key"], "intervention key")
        choice(entry["kind"], "intervention kind", INTERVENTION_KINDS)
        trials = record(entry["observations"], "intervention observations", ("intervened", "noop"))
        _observations(trials["intervened"], "intervened")
        _observations(trials["noop"], "noop")
    unique((entry["key"] for entry in interventions), "intervention keys")
    observed = {arm: _observations(arms[arm], arm) for arm in ("base", "head")}
    for arm, observations in observed.items():
        _reconcile(arm, observations, cases)
    limitations = items(fields.get("limitations", []), "limitations", 50)
    for value in limitations:
        entry = record(value, "limitation", ("code", "detail"))
        if not isinstance(entry["code"], str) or not _REASON.fullmatch(entry["code"]):
            raise ContractError("A limitation code must be a lowercase identifier")
        string(entry["detail"], "limitation detail")
    terminal = None
    if "terminal" in fields:
        terminal = choice(fields["terminal"], "terminal", ("cancelled", "failed_run"))
        if (
            tuple(value["code"] for value in limitations) != (terminal,)
            or interventions
            or any(case[side] for case in cases.values() for side in ("base", "head"))
            or any(o.samples for arm in observed.values() for o in arm)
        ):
            raise ContractError("A terminal receipt may report only its interruption and no completed measurements")
    return Evidence(
        fields["comparison_digest"],
        observed["base"],
        observed["head"],
        cases,
        tuple(interventions),
        tuple(limitations),
        terminal,
    )


def _scalars(value: object, where: str, *, text: bool) -> None:
    if not isinstance(value, dict) or len(value) > 40:
        raise ContractError(f"{where} must be an object with at most 40 entries")
    for name, entry in value.items():
        key(name, f"{where} name")
        if text:
            string(entry, f"{where} {name}")
        else:
            integer(entry, f"{where} {name}", 86_400_000)


def _observations(value: object, where: str) -> tuple[Observation, ...]:
    observations = []
    for entry in items(value, where, 600):
        fields = record(entry, f"{where} observation", ("case", "metric", "samples"))
        samples = tuple(
            None if sample is None else integer(sample, f"{where} sample", _MAX_COUNT)
            for sample in items(fields["samples"], f"{where} samples", REQUIRED_PAIRS)
        )
        observations.append(
            Observation(key(fields["case"], "observation case"), choice(fields["metric"], "metric", UNITS), samples)
        )
    unique((f"{item.case}:{item.metric}" for item in observations), f"{where} observations")
    return tuple(observations)


def _reconcile(arm: str, observations: tuple[Observation, ...], cases: dict) -> None:
    """Reject a sample that its own recorded attempt contradicts or does not back up."""
    for item in observations:
        attempts = {attempt["pair"]: attempt for attempt in cases.get(item.case, {}).get(arm, [])}
        for pair, sample in enumerate(item.samples, 1):
            if sample is None:
                continue
            attempt = attempts.get(pair)
            if attempt is None or sample != _count(item.metric, attempt):
                raise ContractError(f"{arm} {item.case} {item.metric} does not match its attempts in pair {pair}")


def _count(metric: str, attempt: dict) -> int:
    if metric == ORACLE_FAILURES:
        return int(attempt["oracle"] != "ok")
    if metric == SQL_READS:
        return sum(statement["calls"] for statement in attempt["sql"])
    return len(attempt["model"])


def _case(name: str, value: object) -> None:
    fields = record(value, f"case {name}", ("sources", "base", "head"), ("input_size", "provenance_sha256"))
    if "provenance_sha256" in fields and not is_digest(fields["provenance_sha256"]):
        raise ContractError(f"case {name} has an invalid provenance digest")
    sources = fields["sources"]
    if not isinstance(sources, dict) or not sources.keys() <= UNITS.keys():
        raise ContractError(f"case {name} has unknown sources")
    for source in sources.values():
        origin = record(source, f"case {name} source", ("source", "version", "completeness"))
        string(origin["source"], "source", 64)
        string(origin["version"], "source version", 64)
        choice(origin["completeness"], "completeness", COMPLETENESS)
    if fields.get("input_size") is not None:
        integer(fields["input_size"], "input_size", 1_000_000_000)
    for arm in ("base", "head"):
        attempts = items(fields[arm], f"case {name} {arm}", REQUIRED_PAIRS)
        for attempt in attempts:
            _attempt(f"case {name} {arm}", attempt)
        unique((str(attempt["pair"]) for attempt in attempts), f"case {name} {arm} pairs")


def _attempt(where: str, value: object) -> None:
    fields = record(value, where, ("pair", "http_status", "oracle", "sql", "model"), ("duration_ms",))
    integer(fields["pair"], f"{where} pair", REQUIRED_PAIRS, 1)
    if fields["http_status"] is not None:
        integer(fields["http_status"], f"{where} status", 599, 100)
    choice(fields["oracle"], f"{where} oracle", ORACLES)
    if fields.get("duration_ms") is not None:
        integer(fields["duration_ms"], f"{where} duration_ms", 900_000)
    statements = items(fields["sql"], f"{where} sql", 500)
    for entry in statements:
        statement = record(entry, f"{where} statement", ("fingerprint", "operation", "calls"))
        if not is_digest(statement["fingerprint"]):
            raise ContractError(f"{where} fingerprint must be a SHA-256 digest")
        if not isinstance(statement["operation"], str) or not _OPERATION.fullmatch(statement["operation"]):
            raise ContractError(f"{where} operation must be a normalized label")
        integer(statement["calls"], f"{where} calls", _MAX_COUNT, 1)
    unique((entry["fingerprint"] for entry in statements), f"{where} fingerprints")
    for entry in items(fields["model"], f"{where} model", 500):
        attempt = record(
            entry, f"{where} model attempt", ("operation", "number", "outcome", "reason", "model", "usage", "billing")
        )
        string(attempt["operation"], f"{where} operation", 128)
        integer(attempt["number"], f"{where} number", _MAX_COUNT, 1)
        choice(attempt["outcome"], f"{where} outcome", OUTCOMES)
        choice(attempt["reason"], f"{where} reason", REASONS)
        string(attempt["model"], f"{where} model name")
        choice(attempt["billing"], f"{where} billing", [state.value for state in ChargeState])
        parse_usage(attempt["usage"], f"{where} usage")


def evaluate(evidence: Evidence, policy: dict, workload: Descriptor) -> dict:
    """Compute the report for one run. Missing or untrusted telemetry never passes."""
    budgets = parse_policy(policy)
    required = workload.required
    known = set(required)
    supplied = {(item.case, item.metric) for item in (*evidence.base, *evidence.head)}
    if supplied - known or evidence.cases.keys() - {case for case, _ in known}:
        raise ContractError("Evidence contains measurements outside the approved workload")

    base = _trusted(evidence.base, evidence, workload)
    head = _trusted(evidence.head, evidence, workload)
    metrics = {metric for _, metric in required}
    report = compare(base, head, tuple(budgets[metric] for metric in UNITS if metric in metrics))
    failing = {item.case for item in base if item.metric == ORACLE_FAILURES and _rejects(item)} & {
        item.case for item in head if item.metric == ORACLE_FAILURES and _rejects(item)
    }
    for measurement in report["measurements"]:
        # An oracle that rejects both revisions says nothing about the change.
        if measurement["metric"] == ORACLE_FAILURES and measurement["case"] in failing:
            measurement.update(decision="inconclusive", reason="baseline_failing", confidence="inconclusive")
            report["missingness"].append(
                {"case": measurement["case"], "metric": ORACLE_FAILURES, "reason": "baseline_failing"}
            )
            if report["verdict"] == "pass":
                report["verdict"] = "inconclusive"
    for limitation in evidence.limitations:
        report["missingness"].append(
            {"case": None, "metric": None, "reason": limitation["code"], "detail": limitation["detail"]}
        )
        if report["verdict"] == "pass":
            report["verdict"] = "inconclusive"
    for measurement in (*report["measurements"], *report["findings"]):
        case = evidence.cases.get(measurement["case"], {})
        source = case.get("sources", {}).get(measurement["metric"])
        measurement["source"] = source
        measurement["input_size"] = case.get("input_size")
    for finding in report["findings"]:
        finding["first_divergence"] = first_divergence(
            evidence.cases.get(finding["case"], {}), finding["metric"]
        )
        finding["interventions"] = [
            assess_intervention(finding, base, entry, policy, workload.holdout) for entry in evidence.interventions
        ]
        if any(result["status"] == "supported" for result in finding["interventions"]):
            finding["cause_status"] = "supported"
        elif finding["interventions"] and all(r["status"] == "rejected" for r in finding["interventions"]):
            finding["cause_status"] = "rejected"
    report["schema"] = SCHEMA
    report["usage"] = {
        arm: summarize_usage(evidence.cases, arm, workload.pricing, workload.required) for arm in ("base", "head")
    }
    return report


def _rejects(observation: Observation) -> bool:
    return any(sample is not None and sample > 0 for sample in observation.samples)


def _trusted(
    observations: tuple[Observation, ...], evidence: Evidence, workload: Descriptor
) -> tuple[Observation, ...]:
    """Return one observation per required key, blanking samples without adequate telemetry."""
    supplied = {(item.case, item.metric): item.samples for item in observations}
    accepted = {"authoritative", "supplemental"} if workload.accept_in_process_telemetry else {"authoritative"}
    trusted = []
    for case, metric in workload.required:
        samples = supplied.get((case, metric), (None,) * REQUIRED_PAIRS)
        source = evidence.cases.get(case, {}).get("sources", {}).get(metric)
        if source is None or source["completeness"] not in accepted:
            samples = (None,) * REQUIRED_PAIRS
        trusted.append(Observation(case, metric, samples))
    return tuple(trusted)


def first_divergence(case: dict, metric: str) -> dict | None:
    """Locate the first operation whose count changed. This is evidence, not a proven cause."""
    pairs = {arm: {attempt["pair"]: attempt for attempt in case.get(arm, [])} for arm in ("base", "head")}
    for pair in sorted(pairs["base"].keys() & pairs["head"].keys()):
        before, after = pairs["base"][pair], pairs["head"][pair]
        if metric == SQL_READS:
            counts = {arm: {row["fingerprint"]: row for row in arm_attempt["sql"]}
                      for arm, arm_attempt in (("base", before), ("head", after))}
            changes = []
            for fingerprint in counts["base"].keys() | counts["head"].keys():
                old, new = counts["base"].get(fingerprint), counts["head"].get(fingerprint)
                delta = (new["calls"] if new else 0) - (old["calls"] if old else 0)
                if delta:
                    row = new or old or {}
                    changes.append((-delta, fingerprint, {
                        "pair": pair, "operation": row["operation"], "fingerprint": fingerprint,
                        "base": old["calls"] if old else 0, "head": new["calls"] if new else 0,
                    }))
            if changes:
                return min(changes)[2]
        elif metric == MODEL_ATTEMPTS:
            old_calls, new_calls = before["model"], after["model"]
            for index in range(max(len(old_calls), len(new_calls))):
                old = old_calls[index] if index < len(old_calls) else None
                new = new_calls[index] if index < len(new_calls) else None
                if old is None or new is None or old["operation"] != new["operation"]:
                    row = new or old or {}
                    return {
                        "pair": pair, "operation": row["operation"], "position": index + 1,
                        "reason": row["reason"], "base": len(old_calls), "head": len(new_calls),
                    }
        elif before["oracle"] != after["oracle"]:
            return {"pair": pair, "operation": "http.response", "base": before["oracle"], "head": after["oracle"]}
    return None


def assess_intervention(
    finding: dict, base: tuple[Observation, ...], trial: dict, policy: dict, holdout: frozenset[str]
) -> dict:
    """Judge one registered change against its no-op control on fresh fixtures.

    Support needs all of: the no-op keeps the violation, the change restores the
    budget, response quality holds, and held-out cases for the metric also pass.
    """
    budgets = parse_policy(policy)
    metric = finding["metric"]
    selected = (budgets[metric],) if metric == ORACLE_FAILURES else (budgets[metric], budgets[ORACLE_FAILURES])
    observations = {
        name: _observations(trial["observations"][name], name) for name in ("intervened", "noop")
    }

    def decisions(arm: str, case: str) -> dict[str, dict]:
        reference = tuple(item for item in base if item.case == case)
        measured = tuple(item for item in observations[arm] if item.case == case)
        result = compare(reference, measured, selected)
        return {item["metric"]: item for item in result["measurements"]}

    changed = decisions("intervened", finding["case"])
    control = decisions("noop", finding["case"])
    held_out = sorted(
        {item.case for item in base if item.metric == metric and item.case in holdout and item.case != finding["case"]}
    )
    outcomes = [changed, *(decisions("intervened", case) for case in held_out)]
    measured = [item for outcome in outcomes for item in outcome.values()]
    complete = (
        all(len(outcome) == len(selected) for outcome in outcomes)
        and all(item["decision"] != "inconclusive" for item in measured)
        and control.get(metric, {}).get("decision") in {"pass", "fail"}
    )
    if not complete:
        status = "inconclusive"
    elif control[metric]["decision"] != "fail" or any(item["decision"] != "pass" for item in measured):
        status = "rejected"
    else:
        status = "supported" if held_out else "inconclusive"
    return {
        "key": trial["key"],
        "kind": trial["kind"],
        "status": status,
        "held_out_cases": held_out,
        "intervened": changed.get(metric, {}).get("head"),
        "noop": control.get(metric, {}).get("head"),
        "quality": changed.get(ORACLE_FAILURES, {}).get("decision"),
    }


def summarize_usage(
    cases: dict[str, dict], arm: str, pricing: tuple[RateCard, ...], required: tuple[tuple[str, str], ...]
) -> dict:
    """Aggregate simulated model usage. Any unknown charge keeps the total unknown."""
    cards = {card.billing_key.model_snapshot: card for card in pricing}
    measured = {case for case, metric in required if metric == MODEL_ATTEMPTS}
    attempts = []
    models: dict[str, int] = {}
    with_usage = 0
    successes = 0
    for name in sorted(measured & cases.keys()):
        for attempt in cases[name][arm]:
            successes += attempt["oracle"] == "ok"
            for call in attempt["model"]:
                models[call["model"]] = models.get(call["model"], 0) + 1
                usage = parse_usage(call["usage"])
                with_usage += usage is not None
                card = cards.get(call["model"])
                billing_key = card.billing_key if card else BillingKey(call["model"], "unknown", "unknown")
                normalized = None
                if usage is not None:
                    normalized = normalize_usage(
                        ProviderUsage(billing_key, UsageProvenance.SIMULATED, **usage),
                        UsageMapping.INPUT_INCLUDES_CACHE_READS,
                    )
                attempts.append(UsageAttempt(ChargeState(call["billing"]), normalized))
    estimate = estimate_cost(tuple(attempts), pricing, successes, provenance=UsageProvenance.SIMULATED)
    dates = sorted({card.as_of for card in pricing})
    known = bool(attempts) and estimate.total_nano_usd is not None
    return {
        "provenance": UsageProvenance.SIMULATED.value,
        "attempts": len(attempts),
        "attempts_with_usage": with_usage,
        "unknown_attempts": estimate.unknown_attempts,
        "successful_tasks": successes,
        "models": dict(sorted(models.items())),
        "total_nano_usd": estimate.total_nano_usd if known else None,
        "per_success_nano_usd": (
            str(estimate.per_success_nano_usd) if known and estimate.per_success_nano_usd is not None else None
        ),
        "priced_as_of": dates[0] if len(dates) == 1 else None,
    }
