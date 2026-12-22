"""Delete run summaries 90 days after they finished.

The unit is one comparison: a replay keeps a link to its parent attempt, so all
attempts are kept until the newest one is old enough. Nothing is deleted while
an evidence object of the comparison may still be stored. The comparison a pull
request selected last goes after its others, so that none of them becomes current.
"""

from uuid import UUID

from sqlalchemy import Engine, text

from services.common.database import organization

from .leases import lock_organization

RUN_DAYS = 90

_EXPIRED = """
    SELECT DISTINCT r.repo_id, r.comparison_id FROM proofmerge.runs AS r
    WHERE r.org_id = :org_id AND r.finished_at < now() - make_interval(days => :days) {only}
      AND NOT EXISTS (
          SELECT 1 FROM proofmerge.runs AS n
          WHERE (n.org_id, n.repo_id, n.comparison_id) = (r.org_id, r.repo_id, r.comparison_id)
            AND (n.finished_at IS NULL OR n.finished_at >= now() - make_interval(days => :days)))
      AND NOT EXISTS (
          SELECT 1 FROM proofmerge.runs AS n
          JOIN proofmerge.artifacts AS a ON (a.org_id, a.repo_id, a.run_id) = (n.org_id, n.repo_id, n.id)
          WHERE (n.org_id, n.repo_id, n.comparison_id) = (r.org_id, r.repo_id, r.comparison_id)
            AND a.deleted_at IS NULL)
      AND NOT EXISTS (
          SELECT 1 FROM proofmerge.comparisons AS c
          JOIN proofmerge.comparisons AS o
            ON (o.org_id, o.repo_id, o.pull_number) = (c.org_id, c.repo_id, c.pull_number)
          JOIN proofmerge.check_runs AS k ON (k.org_id, k.repo_id, k.comparison_id) = (o.org_id, o.repo_id, o.id)
          WHERE (c.org_id, c.repo_id, c.id) = (r.org_id, r.repo_id, r.comparison_id)
          HAVING count(*) > 1 AND max(k.selected_at) = max(k.selected_at) FILTER (WHERE o.id = c.id))
    LIMIT :batch
"""
_CANDIDATES = text(_EXPIRED.format(only=""))
_CONFIRMED = text(_EXPIRED.format(only="AND r.comparison_id = ANY(:comparisons)"))
# The same key the API holds while it creates, cancels or replays a run.
_REPOSITORY_LOCK = text("SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(:scope, 0))")
_RUNS = text("""
    SELECT id FROM proofmerge.runs
    WHERE org_id = :org_id AND repo_id = ANY(:repos) AND comparison_id = ANY(:comparisons)
""")
_SCOPE = "org_id = :org_id AND repo_id = ANY(:repos)"
_BEFORE_RUNS = tuple(text(statement) for statement in (
    f"DELETE FROM proofmerge.idempotency_keys WHERE {_SCOPE} AND run_id = ANY(:runs)",
    f"DELETE FROM proofmerge.publication_outbox WHERE {_SCOPE} AND comparison_id = ANY(:comparisons)",
    f"DELETE FROM proofmerge.findings WHERE {_SCOPE} AND run_id = ANY(:runs)",
    f"DELETE FROM proofmerge.artifacts WHERE {_SCOPE} AND run_id = ANY(:runs)",
    # A superseded run of a comparison that is kept may point at a successor that is not.
    f"UPDATE proofmerge.runs SET superseded_by_run_id = NULL WHERE {_SCOPE} "
    "AND superseded_by_run_id = ANY(:runs) AND comparison_id <> ALL(:comparisons)",
))
_DELETE_RUNS = text(f"DELETE FROM proofmerge.runs WHERE {_SCOPE} AND id = ANY(:runs)")
_AFTER_RUNS = tuple(text(statement) for statement in (
    f"DELETE FROM proofmerge.check_runs WHERE {_SCOPE} AND comparison_id = ANY(:comparisons)",
    f"DELETE FROM proofmerge.comparisons WHERE {_SCOPE} AND id = ANY(:comparisons)",
))


def prune_runs(engine: Engine, org_id: UUID, batch: int) -> int:
    """Delete up to `batch` expired comparisons and return the number of runs removed."""
    values: dict = {"org_id": org_id, "days": RUN_DAYS, "batch": batch}
    with organization(engine, org_id) as connection:
        lock_organization(connection, org_id)
        found = connection.execute(_CANDIDATES, values).all()
        if not found:
            return 0
        for repo_id in sorted({row.repo_id for row in found}):
            connection.execute(_REPOSITORY_LOCK, {"scope": f"runs:{repo_id}"})
        # Ask again under the locks: a replay may have committed in the meantime.
        confirmed = connection.execute(
            _CONFIRMED, {**values, "comparisons": [row.comparison_id for row in found]}
        ).all()
        if not confirmed:
            return 0
        values["repos"] = list({row.repo_id for row in confirmed})
        values["comparisons"] = [row.comparison_id for row in confirmed]
        values["runs"] = list(connection.execute(_RUNS, values).scalars())
        for statement in _BEFORE_RUNS:
            connection.execute(statement, values)
        removed = connection.execute(_DELETE_RUNS, values).rowcount
        for statement in _AFTER_RUNS:
            connection.execute(statement, values)
    return removed
