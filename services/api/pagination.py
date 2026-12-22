"""Opaque keyset cursors over (created_at, id)."""

import base64
import json
from datetime import datetime
from uuid import UUID

from .problems import Problem

DEFAULT_LIMIT = 50
MAX_LIMIT = 100


def encode_cursor(created_at: datetime, row_id: UUID) -> str:
    raw = json.dumps([created_at.isoformat(), str(row_id)]).encode("ascii")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def cursor_parameters(cursor: str | None) -> dict:
    """Return the keyset bounds, or nothing for the first page."""
    if cursor is None:
        return {}
    try:
        if len(cursor) > 200:
            raise ValueError
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        created_at, row_id = json.loads(raw)
        moment = datetime.fromisoformat(created_at)
        if moment.tzinfo is None:
            raise ValueError
        return {"cursor_at": moment, "cursor_id": UUID(row_id)}
    except (ValueError, TypeError, AttributeError, RecursionError):
        raise Problem(422, "invalid_cursor", "The cursor is not valid. Start again from the first page.") from None


def next_cursor(rows: list, limit: int) -> str | None:
    """Callers fetch one row more than the limit to learn whether another page exists."""
    if len(rows) <= limit:
        return None
    last = rows[limit - 1]
    return encode_cursor(last["created_at"], last["id"])
