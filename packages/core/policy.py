"""Versioned budget policy and the decision table shared by the CLI and GitHub checks."""

from dataclasses import dataclass

from .canonical import SCHEMA, digest
from .compare import Budget
from .fields import ContractError, integer, record

SQL_READS = "sql.select.count"
MODEL_ATTEMPTS = "inference.attempt.count"
ORACLE_FAILURES = "http.oracle.failures"
UNITS = {
    SQL_READS: "queries/request",
    MODEL_ATTEMPTS: "attempts/request",
    ORACLE_FAILURES: "assertion failures/request",
}
DEFAULT_POLICY = {
    "schema": SCHEMA,
    "budgets": {
        SQL_READS: {"maximum": 3, "minimum_increase": 2},
        MODEL_ATTEMPTS: {"maximum": 1, "minimum_increase": 1},
        ORACLE_FAILURES: {"maximum": 0, "minimum_increase": 1},
    },
}
_MAX_LIMIT = 1_000_000


def parse_policy(document: object) -> dict[str, Budget]:
    """Validate a policy document and return its budget for every supported metric."""
    fields = record(document, "policy", ("schema", "budgets"))
    if type(fields["schema"]) is not int or fields["schema"] != SCHEMA:
        raise ContractError("Expected a version 1 policy")
    budgets = record(fields["budgets"], "budgets", UNITS)
    parsed = {}
    for metric, unit in UNITS.items():
        limits = record(budgets[metric], f"budget {metric}", ("maximum", "minimum_increase"))
        parsed[metric] = Budget(
            metric,
            integer(limits["maximum"], f"{metric} maximum", _MAX_LIMIT),
            integer(limits["minimum_increase"], f"{metric} minimum_increase", _MAX_LIMIT, 1),
            unit,
        )
    if (parsed[ORACLE_FAILURES].maximum, parsed[ORACLE_FAILURES].minimum_increase) != (0, 1):
        # A sample is 0 or 1, so any looser budget would let a wrong answer pass.
        raise ContractError("A policy cannot allow wrong answers: keep the oracle budget at maximum 0, increase 1")
    return parsed


def policy_digest(document: dict) -> str:
    return digest(document)


@dataclass(frozen=True, slots=True)
class Decision:
    """One row of the result table in Architecture section 4."""

    outcome: str
    exit_code: int
    advisory: str
    enforced: str


DECISIONS = {
    "pass": Decision("pass", 0, "success", "success"),
    "fail": Decision("fail", 1, "neutral", "failure"),
    "inconclusive": Decision("inconclusive", 2, "neutral", "failure"),
    "error": Decision("error", 3, "neutral", "failure"),
    "cancelled": Decision("cancelled", 4, "cancelled", "cancelled"),
}


def decide(state: str, verdict: str | None) -> Decision:
    """Map a terminal run to its exit code and check conclusions."""
    if state in {"cancelled", "superseded"}:
        return DECISIONS["cancelled"]
    if state == "failed":
        return DECISIONS["error"]
    if state == "complete" and verdict in {"pass", "fail", "inconclusive"}:
        return DECISIONS[verdict]
    raise ValueError("Only terminal runs have a decision")
