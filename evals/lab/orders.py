"""Trusted SQLite fixture with batched and per-row order reads."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass

from packages.adapters.http import observe_json
from packages.adapters.sql import SqlReadCounter

_JOINED_READ = """
    SELECT orders.id, items.amount_cents
    FROM orders JOIN items ON items.order_id = orders.id
    ORDER BY orders.id LIMIT ? OFFSET ?
"""
_PAGE_READ = "SELECT id FROM orders ORDER BY id LIMIT ? OFFSET ?"
_ITEM_READ = "SELECT amount_cents FROM items WHERE order_id = ?"


@dataclass(frozen=True)
class OrderCase:
    input_size: int
    limit: int
    offset: int = 0


def _amounts(size: int) -> tuple[int, ...]:
    return tuple(100 + (index % 4) * 25 for index in range(size))


def _app_read(
    case: OrderCase,
    amounts: tuple[int, ...],
    lazy_load: bool,
    counter: SqlReadCounter,
) -> Callable[[], tuple[int, object]]:
    def serve() -> tuple[int, object]:
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(
                """
                CREATE TABLE orders (id INTEGER PRIMARY KEY);
                CREATE TABLE items (
                    order_id INTEGER PRIMARY KEY REFERENCES orders(id),
                    amount_cents INTEGER NOT NULL
                );
                """
            )
            seeds = list(enumerate(amounts, 1))
            db.executemany(
                "INSERT INTO orders VALUES (?)", [(key,) for key, _ in seeds]
            )
            db.executemany("INSERT INTO items VALUES (?, ?)", seeds)
            db.commit()
            db.set_trace_callback(counter.record)

            if lazy_load:
                order_ids = db.execute(_PAGE_READ, (case.limit, case.offset)).fetchall()
                rows = [
                    (key, db.execute(_ITEM_READ, (key,)).fetchone()[0])
                    for (key,) in order_ids
                ]
            else:
                rows = db.execute(_JOINED_READ, (case.limit, case.offset)).fetchall()

        return 200, {
            "orders": [{"id": key, "amount_cents": amount} for key, amount in rows]
        }

    return serve


def _oracle(response: tuple[int, object] | None, expected: list[dict[str, int]]) -> str:
    if response is None:
        return "missing"
    status, body = response
    if status != 200:
        return "status"
    if not isinstance(body, dict) or body.keys() != {"orders"}:
        return "schema"
    rows = body["orders"]
    if not isinstance(rows, list) or any(
        not isinstance(row, dict)
        or row.keys() != {"id", "amount_cents"}
        or type(row["id"]) is not int
        or type(row["amount_cents"]) is not int
        for row in rows
    ):
        return "schema"
    return "ok" if rows == expected else "invariants"


def observe_orders(
    case: OrderCase, *, head: bool
) -> tuple[int | None, str, dict[str, object]]:
    amounts = _amounts(case.input_size)
    counter = SqlReadCounter()
    response = observe_json(
        _app_read(case, amounts, head, counter),
        f"/orders?limit={case.limit}&offset={case.offset}",
    )
    expected = [
        {"id": index + 1, "amount_cents": amount}
        for index, amount in enumerate(amounts)
        if case.offset <= index < case.offset + case.limit
    ]
    oracle = _oracle(response, expected)
    return (
        counter.counts.total() if oracle == "ok" else None,
        oracle,
        {
            "sql_fingerprints": dict(sorted(counter.counts.items())),
            "http_status": response[0] if response is not None else None,
        },
    )
