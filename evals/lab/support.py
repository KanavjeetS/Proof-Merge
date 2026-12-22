"""Trusted support classification fixture backed by a synthetic model gateway."""

from collections.abc import Callable
from dataclasses import dataclass

from packages.adapters.http import observe_json
from packages.adapters.model import FixtureGateway, FixtureReply, MissingReply

_LABEL = "returns"
_SUCCESS = FixtureReply("success", _LABEL)


@dataclass(frozen=True)
class SupportCase:
    name: str
    base: tuple[str, ...]
    head: tuple[str, ...]
    fixture: dict[tuple[str, int], FixtureReply]
    expected_status: int = 200


DUPLICATE = SupportCase(
    "duplicate",
    ("classify",),
    ("classify", "classify"),
    {("classify", 1): _SUCCESS, ("classify", 2): _SUCCESS},
)
VOTE = SupportCase(
    "vote",
    ("sample-left", "sample-right"),
    ("sample-left", "sample-right"),
    {("sample-left", 1): _SUCCESS, ("sample-right", 1): _SUCCESS},
)
RETRY = SupportCase(
    "retry",
    ("classify", "classify"),
    ("classify", "classify"),
    {("classify", 1): FixtureReply("rate_limited"), ("classify", 2): _SUCCESS},
)
TIMEOUT = SupportCase(
    "timeout",
    ("classify",),
    ("classify",),
    {("classify", 1): FixtureReply("timeout")},
    503,
)


def _app_classify(
    gateway: FixtureGateway, purposes: tuple[str, ...]
) -> Callable[[], tuple[int, object]]:
    def serve() -> tuple[int, object]:
        try:
            replies = [gateway.call(purpose) for purpose in purposes]
        except MissingReply:
            return 502, {"code": "fixture_missing"}
        labels = {reply.label for reply in replies if reply.outcome == "success"}
        if len(labels) == 1:
            return 200, {"label": labels.pop()}
        if any(reply.outcome == "timeout" for reply in replies):
            return 503, {"code": "model_timeout"}
        return 503, {"code": "no_classification"}

    return serve


def _oracle(response: tuple[int, object] | None, expected_status: int) -> str:
    if response is None:
        return "missing"
    status, body = response
    if status != expected_status:
        return "status"
    expected = {"label": _LABEL} if status == 200 else {"code": "model_timeout"}
    if (
        not isinstance(body, dict)
        or body.keys() != expected.keys()
        or any(not isinstance(value, str) for value in body.values())
    ):
        return "schema"
    return "ok" if body == expected else "invariants"


def observe_support(
    case: SupportCase, *, head: bool
) -> tuple[int | None, str, dict[str, object]]:
    gateway = FixtureGateway(case.fixture)
    response = observe_json(
        _app_classify(gateway, case.head if head else case.base),
        f"/support/{case.name}",
    )
    oracle = _oracle(response, case.expected_status)
    attempts = gateway.evidence()
    return (
        len(attempts) if oracle == "ok" else None,
        oracle,
        {
            "attempts": attempts,
            "http_status": response[0] if response is not None else None,
            "model": "fixture-classifier-v1",
            "usage_source": "simulated",
            "billed_attempts": None,
            "estimated_cost": None,
        },
    )
