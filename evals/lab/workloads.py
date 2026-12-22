"""Run reproducible fresh HTTP fixture pairs and collect safe evidence."""

from packages.core.compare import Observation

from .orders import OrderCase, observe_orders
from .support import DUPLICATE, RETRY, TIMEOUT, VOTE, observe_support

LAB_VERSION = "1"
_PAIR_ORDERS = (("base", "head"), ("head", "base"), ("base", "head"))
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


def run_lab_with_evidence(
    case: str | None = None,
) -> tuple[tuple[Observation, ...], tuple[Observation, ...], dict[str, object]]:
    if case is not None and case not in CASES:
        raise ValueError(f"unknown lab case: {case}")

    base: list[Observation] = []
    head: list[Observation] = []
    evidence: dict[str, object] = {}
    for name in CASES if case is None else (case,):
        order_case = _ORDERS.get(name)
        metric = (
            "sql.select.count" if order_case is not None else "inference.attempt.count"
        )
        case_evidence: dict[str, object] = {
            "pair_order": [list(order) for order in _PAIR_ORDERS],
            "source": "sqlite.trace" if order_case is not None else "fixture.gateway",
        }
        if order_case is not None:
            case_evidence.update(
                input_size=order_case.input_size,
                limit=order_case.limit,
                offset=order_case.offset,
            )
        counts: dict[str, list[int | None]] = {"base": [], "head": []}
        failures: dict[str, list[int | None]] = {"base": [], "head": []}
        attempts: dict[str, list[dict[str, object]]] = {"base": [], "head": []}
        for pair in _PAIR_ORDERS:
            for arm in pair:
                if order_case is not None:
                    count, oracle, attempt = observe_orders(
                        order_case, head=arm == "head"
                    )
                else:
                    count, oracle, attempt = observe_support(
                        _SUPPORT[name], head=arm == "head"
                    )
                counts[arm].append(count)
                failures[arm].append(
                    None if oracle == "missing" else int(oracle != "ok")
                )
                attempts[arm].append({**attempt, "oracle": oracle})

        for arm, observations in (("base", base), ("head", head)):
            case_evidence[arm] = attempts[arm]
            observations.extend(
                (
                    Observation(name, metric, tuple(counts[arm])),
                    Observation(name, "http.oracle.failures", tuple(failures[arm])),
                )
            )
        evidence[name] = case_evidence

    return tuple(base), tuple(head), evidence
