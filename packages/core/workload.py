"""Trusted workload bundles: what to request, what to expect and what to measure.

A bundle comes from the approved base or an external directory. The candidate
revision never supplies its own workload, oracle or budgets.
"""

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from .canonical import SCHEMA, canonical_json, digest
from .fields import ContractError, boolean, choice, integer, items, key, record, string, unique
from .policy import MODEL_ATTEMPTS, ORACLE_FAILURES, SQL_READS
from .usage import BillingKey, RateCard

DATABASES = ("none", "postgresql", "sqlite")
INTERVENTION_KINDS = ("prompt_template", "retrieval_count", "retry_limit")
_APP = re.compile(r"[A-Za-z_][\w]*(\.[A-Za-z_][\w]*)*:[A-Za-z_][\w]*")
_ENV_NAME = re.compile(r"APP_[A-Z0-9_]{1,59}")
_FIXTURE_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,99}\.sql")
_TOKENS = ("input_tokens", "cached_read_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens")
_RATES = ("uncached_input", "cached_read", "cache_write", "output")
_MAX_TOKENS = 100_000_000


@dataclass(frozen=True, slots=True)
class Reply:
    """One scripted provider reply. `status` is None for a timeout with unknown billing."""

    status: int | None
    content: str | None
    usage: dict[str, int | None] | None


@dataclass(frozen=True, slots=True)
class ModelFixture:
    key: str
    model: str
    fingerprint: str
    replies: tuple[Reply, ...]
    repeat_last: bool


@dataclass(frozen=True, slots=True)
class Case:
    key: str
    method: str
    path: str
    body: object
    status: int
    expected: object
    metrics: tuple[str, ...]
    input_size: int | None
    holdout: bool


@dataclass(frozen=True, slots=True)
class Intervention:
    key: str
    kind: str
    env: dict[str, str]


@dataclass(frozen=True, slots=True)
class Workload:
    key: str
    version: int
    app: str
    database: str
    fixture: str | None
    warmup: str | None
    env: dict[str, str]
    accept_in_process_telemetry: bool
    cases: tuple[Case, ...]
    model_fixtures: tuple[ModelFixture, ...]
    interventions: tuple[Intervention, ...]
    pricing: tuple[RateCard, ...]

    def required(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted((case.key, metric) for case in self.cases for metric in case.metrics))


def request_fingerprint(model: object, messages: object) -> str:
    """Identify a model request without storing its prompt."""
    return digest({"model": model, "messages": messages})


def parse_workload(document: object) -> Workload:
    fields = record(
        document,
        "workload",
        ("schema", "key", "version", "app", "database", "cases"),
        ("fixture", "warmup", "env", "accept_in_process_telemetry", "model_fixtures", "interventions", "pricing"),
    )
    if type(fields["schema"]) is not int or fields["schema"] != SCHEMA:
        raise ContractError("Expected a version 1 workload")
    app = string(fields["app"], "app")
    if not _APP.fullmatch(app):
        raise ContractError("app must look like package.module:attribute")
    database = choice(fields["database"], "database", DATABASES)
    fixture = fields.get("fixture")
    if fixture is not None and (not isinstance(fixture, str) or not _FIXTURE_NAME.fullmatch(fixture)):
        raise ContractError("fixture must name one .sql file in the bundle")
    if (database == "none") != (fixture is None):
        raise ContractError("A fixture is required exactly when the workload uses a database")

    cases = tuple(_case(value, database) for value in items(fields["cases"], "cases", 200, 1))
    unique((case.key for case in cases), "case keys")
    fixtures = tuple(_model_fixture(v) for v in items(fields.get("model_fixtures", []), "model_fixtures", 200))
    unique((item.key for item in fixtures), "model fixture keys")
    unique((item.fingerprint for item in fixtures), "model fixture requests")
    if any(MODEL_ATTEMPTS in case.metrics for case in cases) and not fixtures:
        raise ContractError("Cases that measure model attempts need model fixtures")
    interventions = tuple(_intervention(v) for v in items(fields.get("interventions", []), "interventions", 10))
    unique((item.key for item in interventions), "intervention keys")
    env = _environment(fields.get("env", {}), "env")
    warmup = fields.get("warmup")
    return Workload(
        key=key(fields["key"], "workload key"),
        version=integer(fields["version"], "workload version", 1_000_000, 1),
        app=app,
        database=database,
        fixture=fixture,
        warmup=None if warmup is None else _path(warmup, "warmup"),
        env=env,
        accept_in_process_telemetry=boolean(
            fields.get("accept_in_process_telemetry", False), "accept_in_process_telemetry"
        ),
        cases=cases,
        model_fixtures=fixtures,
        interventions=interventions,
        pricing=parse_pricing(fields.get("pricing", [])),
    )


def descriptor(workload: Workload, document: dict) -> dict:
    """Return the bounded summary the control plane stores for an approved workload."""
    return {
        "schema": SCHEMA,
        "kind": "guest",
        "accept_in_process_telemetry": workload.accept_in_process_telemetry,
        "cases": [
            {"key": case.key, "metrics": list(case.metrics), "input_size": case.input_size, "holdout": case.holdout}
            for case in workload.cases
        ],
        "pricing": document.get("pricing", []),
    }


@dataclass(frozen=True, slots=True)
class Descriptor:
    kind: str
    accept_in_process_telemetry: bool
    required: tuple[tuple[str, str], ...]
    holdout: frozenset[str]
    pricing: tuple[RateCard, ...]


def parse_descriptor(document: object) -> Descriptor:
    fields = record(document, "descriptor", ("schema", "kind", "accept_in_process_telemetry", "cases", "pricing"))
    if type(fields["schema"]) is not int or fields["schema"] != SCHEMA:
        raise ContractError("Expected a version 1 workload descriptor")
    required: list[tuple[str, str]] = []
    holdout = set()
    names = []
    for value in items(fields["cases"], "cases", 200, 1):
        case = record(value, "case", ("key", "metrics", "input_size", "holdout"))
        name = key(case["key"], "case key")
        names.append(name)
        required.extend((name, metric) for metric in _metrics(case["metrics"]))
        if case["input_size"] is not None:
            integer(case["input_size"], "input_size", 1_000_000_000)
        if boolean(case["holdout"], "holdout"):
            holdout.add(name)
    unique(names, "case keys")
    return Descriptor(
        kind=choice(fields["kind"], "kind", ("bundled-lab", "guest")),
        accept_in_process_telemetry=boolean(fields["accept_in_process_telemetry"], "accept_in_process_telemetry"),
        required=tuple(sorted(required)),
        holdout=frozenset(holdout),
        pricing=parse_pricing(fields["pricing"]),
    )


def parse_pricing(value: object) -> tuple[RateCard, ...]:
    cards = []
    for entry in items(value, "pricing", 50):
        fields = record(entry, "rate card", ("model", "region", "billing_tier", "as_of", "usd_per_million"))
        rates = record(fields["usd_per_million"], "usd_per_million", _RATES)
        cards.append(
            RateCard(
                BillingKey(
                    string(fields["model"], "model"),
                    string(fields["region"], "region"),
                    string(fields["billing_tier"], "billing_tier"),
                ),
                string(fields["as_of"], "as_of", 32),
                *(_rate(rates[name], name) for name in _RATES),
            )
        )
    unique((card.billing_key.model_snapshot for card in cards), "rate card models")
    return tuple(cards)


def _rate(value: object, where: str) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 32:
        raise ContractError(f"{where} rate must be a decimal string or null")
    try:
        rate = Decimal(value)
    except InvalidOperation:
        raise ContractError(f"{where} rate must be a decimal string or null") from None
    if not rate.is_finite() or rate < 0:
        raise ContractError(f"{where} rate must be finite and nonnegative")
    return rate


def _metrics(value: object) -> tuple[str, ...]:
    metrics = [
        choice(metric, "metric", (SQL_READS, MODEL_ATTEMPTS, ORACLE_FAILURES)) for metric in items(value, "metrics", 3)
    ]
    unique(metrics, "metrics")
    return tuple(sorted({*metrics, ORACLE_FAILURES}))


def _path(value: object, where: str) -> str:
    path = string(value, where, 2048)
    if not path.startswith("/") or path.startswith("//") or not path.isascii() or " " in path:
        raise ContractError(f"{where} must be an absolute ASCII request path")
    return path


def _case(value: object, database: str) -> Case:
    fields = record(value, "case", ("key", "request", "expect"), ("metrics", "input_size", "holdout"))
    name = key(fields["key"], "case key")
    request = record(fields["request"], f"{name} request", ("method", "path"), ("json",))
    expect = record(fields["expect"], f"{name} expect", ("status", "json"))
    metrics = _metrics(fields.get("metrics", []))
    if SQL_READS in metrics and database == "none":
        raise ContractError(f"{name} measures SQL without a database")
    for part in (request.get("json"), expect["json"]):
        if len(canonical_json(part)) > 262_144:
            raise ContractError(f"{name} has an oversized JSON body")
    size = fields.get("input_size")
    return Case(
        key=name,
        method=choice(request["method"], f"{name} method", ("DELETE", "GET", "PATCH", "POST", "PUT")),
        path=_path(request["path"], f"{name} path"),
        body=request.get("json"),
        status=integer(expect["status"], f"{name} status", 599, 100),
        expected=expect["json"],
        metrics=metrics,
        input_size=None if size is None else integer(size, f"{name} input_size", 1_000_000_000),
        holdout=boolean(fields.get("holdout", False), f"{name} holdout"),
    )


def parse_usage(value: object, where: str = "usage") -> dict[str, int | None] | None:
    if value is None:
        return None
    fields = record(value, where, (), _TOKENS)
    return {
        name: None if fields.get(name) is None else integer(fields[name], f"{where} {name}", _MAX_TOKENS)
        for name in _TOKENS
    }


def _model_fixture(value: object) -> ModelFixture:
    fields = record(value, "model fixture", ("key", "request", "replies"), ("repeat_last",))
    name = key(fields["key"], "model fixture key")
    request = record(fields["request"], f"{name} request", ("model", "messages"))
    items(request["messages"], f"{name} messages", 100, 1)
    model = string(request["model"], f"{name} model")
    replies = []
    for entry in items(fields["replies"], f"{name} replies", 20, 1):
        reply = record(entry, f"{name} reply", ("outcome",), ("content", "usage"))
        outcome = choice(reply["outcome"], f"{name} outcome", ("success", "rate_limited", "server_error", "timeout"))
        if (outcome == "success") != ("content" in reply):
            raise ContractError(f"{name} needs content exactly for successful replies")
        content = string(reply["content"], f"{name} content", 65_536) if "content" in reply else None
        status = {"success": 200, "rate_limited": 429, "server_error": 500, "timeout": None}[outcome]
        replies.append(Reply(status, content, parse_usage(reply.get("usage"))))
    # Without repeat_last, an attempt beyond the script fails closed as missing evidence.
    repeat_last = boolean(fields.get("repeat_last", False), f"{name} repeat_last")
    return ModelFixture(name, model, request_fingerprint(model, request["messages"]), tuple(replies), repeat_last)


def _environment(value: object, where: str) -> dict[str, str]:
    if not isinstance(value, dict) or len(value) > 50:
        raise ContractError(f"{where} must be an object with at most 50 names")
    for name, setting in value.items():
        if not isinstance(name, str) or not _ENV_NAME.fullmatch(name):
            raise ContractError(f"{where} names must start with APP_")
        string(setting, f"{where} {name}", 4096)
    return dict(value)


def _intervention(value: object) -> Intervention:
    fields = record(value, "intervention", ("key", "kind", "env"))
    env = _environment(fields["env"], "intervention env")
    if len(env) != 1:
        raise ContractError("An intervention changes exactly one registered setting")
    return Intervention(
        key(fields["key"], "intervention key"), choice(fields["kind"], "intervention kind", INTERVENTION_KINDS), env
    )

