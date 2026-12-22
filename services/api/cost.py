"""Aggregate simulated inference usage over completed runs without summing partial data."""

from datetime import timedelta
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from sqlalchemy import text

from services.common.database import organization

from .access import ANY_MEMBER, require_repository
from .auth import SignedIn
from .context import context_of
from .schemas import Cost

router = APIRouter(prefix="/v1", tags=["cost"])

_RUNS = text("""
    SELECT state, usage, now() AS window_end FROM proofmerge.runs
    WHERE org_id = :org_id AND repo_id = :repo_id AND finished_at > now() - make_interval(days => :days)
""")


@router.get("/repos/{repo_id}/cost", operation_id="getCost", response_model=Cost)
def get_cost(
    request: Request, session: SignedIn, repo_id: UUID, days: Annotated[int, Query(ge=1, le=90)] = 30
) -> Cost:
    context = context_of(request)
    with organization(context.engine, context.org_id) as connection:
        access = require_repository(connection, context.org_id, session.user_id, repo_id, ANY_MEMBER)
        window_end = connection.execute(text("SELECT now()")).scalar_one()
        rows = connection.execute(
            _RUNS, {"org_id": context.org_id, "repo_id": repo_id, "days": days}
        ).mappings().all()
    completed = [row["usage"] for row in rows if row["state"] == "complete"]
    arms = [summary for usage in completed if usage for summary in usage.values()]
    used = [summary for summary in arms if summary["attempts"]]
    attempts = sum(summary["attempts"] for summary in used)
    with_usage = sum(summary["attempts_with_usage"] for summary in used)
    successes = sum(summary["successful_tasks"] for summary in used)
    complete = bool(used) and all(completed) and all(summary["total_nano_usd"] is not None for summary in used)
    total = sum(int(summary["total_nano_usd"]) for summary in used) if complete else None
    per_success = None
    if total is not None and successes:
        with localcontext(Context(prec=34, rounding=ROUND_HALF_EVEN)):
            per_success = str(Decimal(total) / Decimal(successes))
    models: dict[str, int] = {}
    for summary in used:
        for name, count in summary["models"].items():
            models[name] = models.get(name, 0) + count
    dates = {summary["priced_as_of"] for summary in used}
    return Cost(
        repository=access.full_name,
        window_start=window_end - timedelta(days=days),
        window_end=window_end,
        runs_counted=len(completed),
        runs_excluded=len(rows) - len(completed),
        attempts=attempts,
        attempts_with_usage=with_usage,
        known_usage_fraction=with_usage / attempts if attempts else None,
        successful_tasks=successes,
        total_nano_usd=None if total is None else str(total),
        cost_per_successful_task_nano_usd=per_success,
        models=dict(sorted(models.items())),
        provenance="simulated",
        priced_as_of=dates.pop() if len(dates) == 1 else None,
    )
