"""Reference API used to exercise the revision runner. All data is synthetic."""

import os

from fastapi import FastAPI
from openai import OpenAI
from pydantic import BaseModel
from sqlalchemy import create_engine, text

app = FastAPI()
engine = create_engine(os.environ["DATABASE_URL"])
model = OpenAI(max_retries=0, timeout=10)
CLASSIFY_ATTEMPTS = int(os.environ.get("APP_CLASSIFY_ATTEMPTS", "1"))


class Ticket(BaseModel):
    text: str


@app.get("/healthz")
def health() -> dict[str, str]:
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    return {"status": "ok"}


@app.get("/orders")
def orders(limit: int = 20, offset: int = 0) -> dict[str, list[dict[str, int]]]:
    # One joined read at every page size.
    query = text(
        "SELECT orders.id, items.amount_cents FROM orders JOIN items ON items.order_id = orders.id "
        "ORDER BY orders.id LIMIT :limit OFFSET :offset"
    )
    with engine.connect() as connection:
        rows = connection.execute(query, {"limit": limit, "offset": offset}).all()
    return {"orders": [{"id": row.id, "amount_cents": row.amount_cents} for row in rows]}


@app.post("/support/classify")
def classify(ticket: Ticket) -> dict[str, str | None]:
    messages = [
        {"role": "system", "content": "Reply with one label: billing, returns or shipping."},
        {"role": "user", "content": ticket.text},
    ]
    label = None
    for _ in range(CLASSIFY_ATTEMPTS):
        reply = model.chat.completions.create(model="fixture-classifier-v1", messages=messages)
        label = reply.choices[0].message.content
    return {"label": label}
