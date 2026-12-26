"""Strict schema-1 benchmark registry, split between runner-safe cases and scorer-only labels.

Expected outcomes, causes, fixes, strata and bug families all reveal the answer,
so they live in the labels file. A ledger of digests freezes both files and the
policy for each benchmark version.
"""

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from packages.cli.artifacts import read_json
from packages.core.admission import COMPATIBLE_LICENCES as COMPATIBLE_LICENCES
from packages.core.admission import AdmissionSpec, parse_admission, parse_source_licence
from packages.core.canonical import SCHEMA, digest, is_digest
from packages.core.fields import ContractError, boolean, choice, integer, items, key, record, string, unique
from packages.core.policy import UNITS

FAULT_STRATA = (
    "duplicate_calls",
    "context_inflation",
    "retry_amplification",
    "query_growth",
    "cache_changes",
    "latency",
    "quality_loss",
    "interacting_faults",
)
CLEAN_STRATUM = "clean_control"
FAILURE_STRATA = ("missing_data", "cancelled", "failed_run")
# The proposed 120-case holdout. Failure-mode cases are a separate set with no preregistered size.
PROPOSED_HOLDOUT = {**{name: 10 for name in FAULT_STRATA}, CLEAN_STRATUM: 40}
SPLITS = ("development", "holdout")
DIRECTIONS = ("increase", "decrease")
LABEL_FIELDS = ("expected_outcome", "relevant_component", "reference_fix", "bug_family", "stratum")
_CASE_FIELDS = (
    "id",
    "repository",
    "licence",
    "revisions",
    "seed",
    "fixture_sha256",
    "environment",
    "oracle",
    "required_telemetry",
    "thresholds",
    "split",
    "supported",
)


@dataclass(frozen=True, slots=True)
class Claim:
    """One asserted change: which metric moved and which way."""

    metric: str
    direction: str


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    repository: str
    licence: str
    base: str
    head: str
    seed: int
    fixture_sha256: str
    environment: dict[str, str]
    oracle: str
    required_telemetry: tuple[str, ...]
    thresholds: dict[str, tuple[int, int]]
    split: str
    supported: bool
    runtime_sha256: str | None = None
    source_licence: dict[str, str] | None = None


@dataclass(frozen=True, slots=True)
class Label:
    verdict: str
    findings: frozenset[Claim]
    relevant_component: str | None
    reference_fix: str | None
    bug_family: str
    stratum: str


@dataclass(frozen=True, slots=True)
class RunnerRegistry:
    id: str
    version: int
    description: str
    policy_sha256: str
    registry_sha256: str
    cases: dict[str, Case]


@dataclass(frozen=True, slots=True)
class Benchmark(RunnerRegistry):
    labels: dict[str, Label]


def load_benchmark(registry: Path, labels: Path, frozen: Path) -> Benchmark:
    """Parse both files and refuse to continue unless they match the frozen digests."""
    registry_document, labels_document = read_json(registry), read_json(labels)
    benchmark = parse_benchmark(registry_document, labels_document)
    check_frozen(benchmark, freeze_entry(registry_document, labels_document), read_json(frozen))
    return benchmark


def parse_runner_registry(registry_document: dict) -> RunnerRegistry:
    """Validate the public inputs without touching scorer-only labels."""
    _reject_leaks(registry_document)
    head = record(
        registry_document, "registry", ("schema", "benchmark_id", "version", "description", "policy_sha256", "cases")
    )
    if type(head["schema"]) is not int or head["schema"] != SCHEMA:
        raise ContractError("Expected a version 1 benchmark")
    if not is_digest(head["policy_sha256"]):
        raise ContractError("policy_sha256 must be a SHA-256 digest")
    cases = [_case(value) for value in items(head["cases"], "cases", 1000, 1)]
    unique((case.id for case in cases), "case ids")
    return RunnerRegistry(
        key(head["benchmark_id"], "benchmark_id"),
        integer(head["version"], "version", 1_000_000, 1),
        string(head["description"], "description", 512),
        head["policy_sha256"],
        digest(registry_document),
        {case.id: case for case in cases},
    )


def load_runner_registry(registry: Path, frozen: Path) -> RunnerRegistry:
    """Read frozen runner inputs only. The label digest is checked by the scorer separately."""
    document = read_json(registry)
    parsed = parse_runner_registry(document)
    ledger = read_json(frozen)
    try:
        entry = ledger["benchmarks"][parsed.id][str(parsed.version)]
    except (KeyError, TypeError):
        raise ContractError("Runner registry has not been frozen") from None
    record(entry, "frozen runner entry", ("registry_sha256", "labels_sha256", "policy_sha256"))
    if not is_digest(entry["labels_sha256"]):
        raise ContractError("Frozen entry lacks a labels digest")
    check_frozen(parsed, {"registry_sha256": digest(document), "policy_sha256": parsed.policy_sha256,
                          "labels_sha256": entry["labels_sha256"]}, ledger)
    return parsed


def parse_benchmark(registry_document: dict, labels_document: dict) -> Benchmark:
    registry = parse_runner_registry(registry_document)
    answers = record(labels_document, "labels", ("schema", "benchmark_id", "version", "cases"))
    if type(answers["schema"]) is not int or answers["schema"] != SCHEMA:
        raise ContractError("Expected a version 1 benchmark")
    if (registry.id, registry.version) != (key(answers["benchmark_id"], "labels benchmark_id"),
                                            integer(answers["version"], "labels version", 1_000_000, 1)):
        raise ContractError("Registry and labels name different benchmarks")
    labels = [_label(value) for value in items(answers["cases"], "label cases", 1000, 1)]
    unique((name for name, _ in labels), "label case ids")
    by_id = registry.cases
    answers_by_id = dict(labels)
    if by_id.keys() != answers_by_id.keys():
        raise ContractError("Every case needs exactly one label")

    splits: dict[str, str] = {}
    for name, label in labels:
        if splits.setdefault(label.bug_family, by_id[name].split) != by_id[name].split:
            raise ContractError(f"bug family {label.bug_family} appears in two splits")
        if not {claim.metric for claim in label.findings} <= set(by_id[name].required_telemetry):
            raise ContractError(f"{name} expects a finding without requiring its telemetry")
    _reject_copied_fixes(registry_document, [label.reference_fix for _, label in labels if label.reference_fix])
    return Benchmark(
        registry.id, registry.version, registry.description, registry.policy_sha256,
        registry.registry_sha256, by_id, answers_by_id,
    )



def admission_spec(registry: RunnerRegistry, case: Case) -> AdmissionSpec:
    """Construct the runner/scorer commitment without including any hidden labels."""
    return parse_admission({"benchmark_id": registry.id, "version": registry.version,
                            "registry_sha256": registry.registry_sha256, "case_id": case.id,
                            "case_sha256": digest(asdict(case)), "licence": case.licence,
                            "source_licence": case.source_licence})

def runner_view(registry_document: dict, labels_document: dict) -> dict:
    """Return what a runner may see, after proving the registry carries no labels."""
    parse_benchmark(registry_document, labels_document)
    return json.loads(json.dumps(registry_document))


def freeze_entry(registry_document: dict, labels_document: dict) -> dict[str, str]:
    return {
        "policy_sha256": registry_document["policy_sha256"],
        "registry_sha256": digest(registry_document),
        "labels_sha256": digest(labels_document),
    }


def check_frozen(benchmark: RunnerRegistry, entry: dict[str, str], ledger: dict) -> None:
    fields = record(ledger, "frozen ledger", ("schema", "benchmarks"))
    if type(fields["schema"]) is not int or fields["schema"] != SCHEMA:
        raise ContractError("Expected a version 1 frozen ledger")
    name = f"{benchmark.id} version {benchmark.version}"
    try:
        frozen = fields["benchmarks"][benchmark.id][str(benchmark.version)]
    except (KeyError, TypeError):
        raise ContractError(f"{name} has not been frozen") from None
    record(frozen, f"frozen {name}", entry)
    if frozen["policy_sha256"] != entry["policy_sha256"]:
        raise ContractError(f"the policy changed, so {name} needs a new benchmark version")
    if frozen != entry:
        raise ContractError(f"cases or labels changed, so {name} needs a new benchmark version")


def _reject_leaks(value: object) -> None:
    if isinstance(value, dict):
        leaked = sorted(value.keys() & set(LABEL_FIELDS))
        if leaked:
            raise ContractError(f"labels leaked into the registry: {', '.join(leaked)}")
        for item in value.values():
            _reject_leaks(item)
    elif isinstance(value, list):
        for item in value:
            _reject_leaks(item)


def _reject_copied_fixes(registry_document: dict, fixes: list[str]) -> None:
    text = json.dumps(registry_document, ensure_ascii=False)
    if any(json.dumps(fix, ensure_ascii=False)[1:-1] in text for fix in fixes):
        raise ContractError("labels leaked into the registry: a reference fix appears in it")


def _case(value: object) -> Case:
    fields = record(value, "case", _CASE_FIELDS, ("runtime_sha256", "source_licence"))
    if "runtime_sha256" in fields and not is_digest(fields["runtime_sha256"]):
        raise ContractError("runtime_sha256 must be a SHA-256 digest")
    licence = parse_source_licence(fields["source_licence"]) if "source_licence" in fields else None
    name = key(fields["id"], "case id")
    revisions = record(fields["revisions"], f"{name} revisions", ("base", "head"))
    if not is_digest(fields["fixture_sha256"]):
        raise ContractError(f"{name} fixture_sha256 must be a SHA-256 digest")
    environment = fields["environment"]
    if not isinstance(environment, dict) or not 1 <= len(environment) <= 40:
        raise ContractError(f"{name} environment must be an object of 1 to 40 entries")
    for setting, text in environment.items():
        key(setting, f"{name} environment name")
        string(text, f"{name} environment {setting}")
    telemetry = tuple(
        choice(metric, f"{name} telemetry", UNITS)
        for metric in items(fields["required_telemetry"], f"{name} required_telemetry", len(UNITS), 1)
    )
    unique(telemetry, f"{name} required_telemetry")
    budgets = record(fields["thresholds"], f"{name} thresholds", telemetry)
    thresholds = {}
    for metric, value_ in budgets.items():
        limits = record(value_, f"{name} threshold {metric}", ("maximum", "minimum_increase"))
        thresholds[metric] = (
            integer(limits["maximum"], f"{name} maximum", 1_000_000),
            integer(limits["minimum_increase"], f"{name} minimum_increase", 1_000_000, 1),
        )
    return Case(
        id=name,
        repository=string(fields["repository"], f"{name} repository"),
        licence=string(fields["licence"], f"{name} licence"),
        base=string(revisions["base"], f"{name} base"),
        head=string(revisions["head"], f"{name} head"),
        seed=integer(fields["seed"], f"{name} seed", 2**63 - 1),
        fixture_sha256=fields["fixture_sha256"],
        environment=dict(environment),
        oracle=string(fields["oracle"], f"{name} oracle"),
        required_telemetry=telemetry,
        thresholds=thresholds,
        split=choice(fields["split"], f"{name} split", SPLITS),
        supported=boolean(fields["supported"], f"{name} supported"),
        runtime_sha256=fields.get("runtime_sha256"),
        source_licence=licence,
    )


def _label(value: object) -> tuple[str, Label]:
    fields = record(value, "label", ("id", *LABEL_FIELDS))
    name = key(fields["id"], "label case id")
    stratum = choice(fields["stratum"], f"{name} stratum", (*FAULT_STRATA, CLEAN_STRATUM, *FAILURE_STRATA))
    outcome = record(fields["expected_outcome"], f"{name} expected_outcome", ("verdict", "findings"))
    expected = "pass" if stratum == CLEAN_STRATUM else "inconclusive" if stratum in FAILURE_STRATA else "fail"
    verdict = choice(outcome["verdict"], f"{name} verdict", (expected,))
    findings = []
    for entry in items(outcome["findings"], f"{name} findings", 6, int(verdict == "fail")):
        finding = record(entry, f"{name} finding", ("metric", "direction"))
        findings.append(
            Claim(
                choice(finding["metric"], f"{name} metric", UNITS),
                choice(finding["direction"], f"{name} direction", DIRECTIONS),
            )
        )
    unique((f"{claim.metric} {claim.direction}" for claim in findings), f"{name} findings")
    if verdict != "fail":
        if findings or fields["relevant_component"] is not None or fields["reference_fix"] is not None:
            raise ContractError(f"{name} has no fault, so it takes no findings, component or fix")
        component = fix = None
    else:
        component = string(fields["relevant_component"], f"{name} relevant_component")
        fix = string(fields["reference_fix"], f"{name} reference_fix", 512)
    family = key(fields["bug_family"], f"{name} bug_family")
    return name, Label(verdict, frozenset(findings), component, fix, family, stratum)
