"""Replay pinned, synthetic model attempts without credentials or spend."""

from collections import Counter
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class FixtureReply:
    outcome: str
    label: str | None = None


@dataclass(frozen=True)
class Attempt:
    purpose: str
    number: int
    outcome: str
    reason: str


class MissingReply(LookupError):
    """The observed workload requested an attempt outside its replay fixture."""


class FixtureGateway:
    def __init__(self, responses: dict[tuple[str, int], FixtureReply]) -> None:
        self._responses = responses
        self._ordinals: Counter[str] = Counter()
        self._last_outcomes: dict[str, str] = {}
        self._attempts: list[Attempt] = []

    def call(self, purpose: str) -> FixtureReply:
        self._ordinals[purpose] += 1
        number = self._ordinals[purpose]
        reply = self._responses.get((purpose, number))
        if reply is None:
            raise MissingReply(purpose, number)

        last = self._last_outcomes.get(purpose)
        if last in {"rate_limited", "timeout"}:
            reason = "retry"
        elif number > 1:
            reason = "repeat"
        else:
            reason = "initial"

        self._attempts.append(Attempt(purpose, number, reply.outcome, reason))
        self._last_outcomes[purpose] = reply.outcome
        return reply

    def evidence(self) -> list[dict[str, str | int]]:
        return [asdict(attempt) for attempt in self._attempts]
