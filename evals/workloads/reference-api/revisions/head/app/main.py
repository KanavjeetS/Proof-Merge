"""Reference API used to exercise the revision runner. All data is synthetic."""

import os

from fastapi import FastAPI
from openai import OpenAI
from pydantic import BaseModel
from sqlalchemy import create_engine, text

app = FastAPI()
engine = create_engine(os.environ["DATABASE_URL"])
model = OpenAI(max_retries=0, timeout=10)
CLASSIFY_ATTEMPTS = int(os.environ.get("APP_CLASSIFY_ATTEMPTS", "2"))


class Ticket(BaseModel):
    text: str


@app.get("/healthz")
def health() -> dict[str, str]:
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    return {"status": "ok"}


@app.get("/orders")
def orders(limit: int = 20, offset: int = 0) -> dict[str, list[dict[str, int]]]:
    page = text("SELECT id FROM orders ORDER BY id LIMIT :limit OFFSET :offset")
    item = text("SELECT amount_cents FROM items WHERE order_id = :id")
    with engine.connect() as connection:
        ids = connection.execute(page, {"limit": limit, "offset": offset}).scalars().all()
        return {
            "orders": [
                {"id": key, "amount_cents": connection.execute(item, {"id": key}).scalar_one()} for key in ids
            ]
        }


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
