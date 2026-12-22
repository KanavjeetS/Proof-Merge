"""Replay pinned, synthetic model attempts without credentials or spend."""

from collections import Counter
from dataclasses import dataclass

SOURCE = {"source": "fixture.gateway", "version": "1", "completeness": "authoritative"}
BILLING = {"success": "chargeable", "rate_limited": "nonchargeable", "server_error": "unknown", "timeout": "unknown"}


def classify_attempt(number: int, previous_outcome: str | None) -> str:
    """Separate a retry after a failed attempt from a repeat after a successful one."""
    if previous_outcome in {"rate_limited", "server_error", "timeout"}:
        return "retry"
    return "repeat" if number > 1 else "initial"


@dataclass(frozen=True)
class FixtureReply:
    outcome: str
    label: str | None = None
    usage: dict[str, int] | None = None


@dataclass(frozen=True)
class Attempt:
    purpose: str
    number: int
    outcome: str
    reason: str
    usage: dict[str, int] | None


class MissingReply(LookupError):
    """The observed workload requested an attempt outside its replay fixture."""


class FixtureGateway:
    def __init__(self, responses: dict[tuple[str, int], FixtureReply], model: str = "fixture-classifier-v1") -> None:
        self._responses = responses
        self._model = model
        self._ordinals: Counter[str] = Counter()
        self._last_outcomes: dict[str, str] = {}
        self._attempts: list[Attempt] = []

    def call(self, purpose: str) -> FixtureReply:
        self._ordinals[purpose] += 1
        number = self._ordinals[purpose]
        reply = self._responses.get((purpose, number))
        if reply is None:
            raise MissingReply(purpose, number)
        reason = classify_attempt(number, self._last_outcomes.get(purpose))
        self._attempts.append(Attempt(purpose, number, reply.outcome, reason, reply.usage))
        self._last_outcomes[purpose] = reply.outcome
        return reply

    def evidence(self) -> list[dict]:
        return [
            {
                "operation": attempt.purpose,
                "number": attempt.number,
                "outcome": attempt.outcome,
                "reason": attempt.reason,
                "model": self._model,
                "usage": attempt.usage,
                "billing": BILLING[attempt.outcome],
            }
            for attempt in self._attempts
        ]
