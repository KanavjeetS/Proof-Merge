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

# Aggregated in the database: a 90 day window holds thousands of usage documents, and decoding
# them in the API process stalls every other request.
_TOTALS = text("""
    WITH recent AS (
        SELECT state, usage FROM proofmerge.runs
        WHERE org_id = :org_id AND repo_id = :repo_id AND finished_at > now() - make_interval(days => :days)
    ), runs AS (
        SELECT count(*) FILTER (WHERE state = 'complete') AS runs_counted,
               count(*) FILTER (WHERE state <> 'complete') AS runs_excluded,
               count(*) FILTER (WHERE state = 'complete' AND (usage IS NULL OR usage = '{}')) AS without_usage
        FROM recent
    ), arms AS MATERIALIZED (
        SELECT (arm.summary ->> 'attempts')::bigint AS attempts,
               (arm.summary ->> 'attempts_with_usage')::bigint AS with_usage,
               (arm.summary ->> 'successful_tasks')::bigint AS successes,
               (arm.summary ->> 'total_nano_usd')::numeric AS total,
               arm.summary ->> 'priced_as_of' AS priced_as_of,
               arm.summary -> 'models' AS models
        FROM recent
        CROSS JOIN LATERAL (VALUES (recent.usage -> 'base'), (recent.usage -> 'head')) AS arm(summary)
        WHERE recent.state = 'complete' AND (arm.summary ->> 'attempts')::bigint > 0
    ), models AS (
        -- Few distinct model maps exist, so count each once before expanding it.
        SELECT model.key AS name, sum(model.value::bigint * grouped.arms) AS attempts
        FROM (SELECT models, count(*) AS arms FROM arms GROUP BY models) AS grouped
        CROSS JOIN LATERAL jsonb_each_text(grouped.models) AS model
        GROUP BY model.key
    ), totals AS (
        SELECT count(*) AS arms,
               COALESCE(sum(attempts), 0) AS attempts,
               COALESCE(sum(with_usage), 0) AS with_usage,
               COALESCE(sum(successes), 0) AS successes,
               count(total) AS priced,
               sum(total) AS total,
               count(priced_as_of) AS dated,
               min(priced_as_of) AS first_date,
               max(priced_as_of) AS last_date
        FROM arms
    )
    SELECT now() AS window_end, runs.*, totals.*,
           (SELECT jsonb_object_agg(name, attempts) FROM models) AS models
    FROM runs CROSS JOIN totals
""")


@router.get("/repos/{repo_id}/cost", operation_id="getCost", response_model=Cost)
def get_cost(
    request: Request, session: SignedIn, repo_id: UUID, days: Annotated[int, Query(ge=1, le=90)] = 30
) -> Cost:
    context = context_of(request)
    with organization(context.engine, context.org_id) as connection:
        access = require_repository(connection, context.org_id, session.user_id, repo_id, ANY_MEMBER)
        row = connection.execute(
            _TOTALS, {"org_id": context.org_id, "repo_id": repo_id, "days": days}
        ).mappings().one()
    attempts, with_usage, successes = int(row["attempts"]), int(row["with_usage"]), int(row["successes"])
    complete = bool(row["arms"]) and not row["without_usage"] and row["priced"] == row["arms"]
    total = int(row["total"]) if complete else None
    one_date = row["dated"] == row["arms"] and row["first_date"] == row["last_date"]
    per_success = None
    if total is not None and successes:
        with localcontext(Context(prec=34, rounding=ROUND_HALF_EVEN)):
            per_success = str(Decimal(total) / Decimal(successes))
    return Cost(
        repository=access.full_name,
        window_start=row["window_end"] - timedelta(days=days),
        window_end=row["window_end"],
        runs_counted=row["runs_counted"],
        runs_excluded=row["runs_excluded"],
        attempts=attempts,
        attempts_with_usage=with_usage,
        known_usage_fraction=with_usage / attempts if attempts else None,
        successful_tasks=successes,
        total_nano_usd=None if total is None else str(total),
        cost_per_successful_task_nano_usd=per_success,
        models=dict(sorted((row["models"] or {}).items())),
        provenance="simulated",
        priced_as_of=row["last_date"] if one_date else None,
    )
