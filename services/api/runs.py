"""List runs and accept new work: comparisons, cancellations and replays."""

from datetime import datetime
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, Query, Request
from sqlalchemy import Connection, text

from packages.core.canonical import canonical_json, digest
from services.common.comparisons import comparison_manifest
from services.common.database import organization

from .access import MAINTAINERS, READERS, Access, require_repository, require_run
from .audit import record_event
from .auth import Mutating, SignedIn
from .context import context_of
from .pagination import DEFAULT_LIMIT, MAX_LIMIT, cursor_parameters, next_cursor
from .problems import Problem
from .schemas import CreateRun, Enforcement, RunAccepted, RunPage, RunState, RunSummary, Verdict

TERMINAL = frozenset({"complete", "failed", "cancelled", "superseded"})
router = APIRouter(prefix="/v1", tags=["runs"])
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[\x21-\x7e]{1,128}$")]
_Timestamp = Annotated[datetime | None, Query()]

# A run is current when it is the latest attempt of its comparison and, for a pull request, of the comparison the
# worker selected last, which is the one the GitHub check follows. Selections are read once for all the rows.
_WITH_CURRENT = """
    WITH listed AS MATERIALIZED ({rows}),
    selected AS (
        SELECT DISTINCT ON (o.pull_number) o.pull_number, k.comparison_id
        FROM proofmerge.check_runs AS k
        JOIN proofmerge.comparisons AS o ON (o.org_id, o.repo_id, o.id) = (k.org_id, k.repo_id, k.comparison_id)
        WHERE o.org_id = :org_id AND o.repo_id = :repo_id AND o.pull_number IN (SELECT pull_number FROM listed)
        ORDER BY o.pull_number, k.selected_at DESC)
    SELECT l.*, (
        NOT EXISTS (
            SELECT 1 FROM proofmerge.runs AS later
            WHERE (later.org_id, later.repo_id, later.comparison_id) = (l.org_id, l.repo_id, l.comparison_id)
              AND later.attempt > l.attempt)
        AND (l.pull_number IS NULL OR l.comparison_id IS NOT DISTINCT FROM s.comparison_id)) AS current
    FROM listed AS l LEFT JOIN selected AS s ON s.pull_number = l.pull_number
    ORDER BY l.created_at DESC, l.id DESC
"""


def with_current(rows: str) -> str:
    """Add `current` to a query of runs that returns their scope, comparison, pull number, attempt and age."""
    return _WITH_CURRENT.format(rows=rows)


# Filter values are always bound. Only these fixed fragments are ever joined into the statement.
_FILTERS = {
    "pull": "c.pull_number = :pull",
    "state": "r.state = :state",
    "verdict": "r.verdict = :verdict",
    "enforcement": "r.enforcement = :enforcement",
    "created_after": "r.created_at > :created_after",
    "created_before": "r.created_at < :created_before",
    "author": "c.pull_author = :author",
    "cursor_at": "(r.created_at, r.id) < (:cursor_at, :cursor_id)",
}
_LIST = """
    SELECT r.id, r.org_id, r.repo_id, r.comparison_id, r.state, r.verdict, c.pull_number, c.pull_author AS author,
           c.base_sha, c.head_sha,
           r.reason_code, r.coverage, r.enforcement, r.created_at, r.started_at, r.finished_at, r.attempt,
           (SELECT count(*) FROM proofmerge.findings AS f
            WHERE (f.org_id, f.repo_id, f.run_id) = (r.org_id, r.repo_id, r.id)) AS finding_count
    FROM proofmerge.runs AS r
    JOIN proofmerge.comparisons AS c ON (c.org_id, c.repo_id, c.id) = (r.org_id, r.repo_id, r.comparison_id)
    WHERE r.org_id = :org_id AND r.repo_id = :repo_id {filters}
    ORDER BY r.created_at DESC, r.id DESC LIMIT :limit
"""
_LOCK = text("SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(:scope, 0))")
_KEY = text("""
    SELECT payload_digest, run_id FROM proofmerge.idempotency_keys
    WHERE org_id = :org_id AND repo_id = :repo_id AND actor_github_user_id = :user_id
      AND operation = :operation AND key = :key
""")
_SAVE_KEY = text("""
    INSERT INTO proofmerge.idempotency_keys
        (org_id, repo_id, actor_github_user_id, operation, key, payload_digest, run_id)
    VALUES (:org_id, :repo_id, :user_id, :operation, :key, :payload_digest, :run_id)
""")
_APPROVED_POLICY = text("""
    SELECT p.id, p.version, p.digest, p.enforcement
    FROM proofmerge.repositories AS repo
    JOIN proofmerge.policy_versions AS p
      ON (p.org_id, p.repo_id, p.id) = (repo.org_id, repo.id, repo.approved_policy_version_id)
    WHERE repo.org_id = :org_id AND repo.id = :repo_id
""")
_WORKLOAD = text("""
    SELECT w.id, w.workload_key, w.version, w.bundle_digest
    FROM proofmerge.repositories AS repo
    JOIN proofmerge.workload_versions AS w ON (w.org_id, w.repo_id) = (repo.org_id, repo.id)
    WHERE repo.org_id = :org_id AND repo.id = :repo_id
      AND w.id = COALESCE(CAST(:workload_id AS uuid), repo.default_workload_version_id)
""")
_INSERT_COMPARISON = text("""
    INSERT INTO proofmerge.comparisons
        (org_id, repo_id, id, policy_version_id, workload_version_id, base_sha, head_sha, mode, digest, manifest)
    VALUES (:org_id, :repo_id, :id, :policy_id, :workload_id, :base, :head, 'explicit', :digest,
            CAST(:manifest AS jsonb))
    ON CONFLICT (org_id, repo_id, digest) DO NOTHING
""")
_COMPARISON = text("""
    SELECT c.id, p.enforcement FROM proofmerge.comparisons AS c
    JOIN proofmerge.policy_versions AS p ON (p.org_id, p.repo_id, p.id) = (c.org_id, c.repo_id, c.policy_version_id)
    WHERE c.org_id = :org_id AND c.repo_id = :repo_id AND c.digest = :digest
""")
_LATEST = text("""
    SELECT id, attempt FROM proofmerge.runs
    WHERE org_id = :org_id AND repo_id = :repo_id AND comparison_id = :comparison_id
    ORDER BY attempt DESC LIMIT 1
""")
_INSERT_RUN = text("""
    INSERT INTO proofmerge.runs (org_id, repo_id, id, comparison_id, attempt, parent_run_id, enforcement)
    VALUES (:org_id, :repo_id, :id, :comparison_id, :attempt, :parent_run_id, :enforcement)
""")
_RUN_FOR_CHANGE = text("""
    SELECT comparison_id, state, enforcement, cancel_requested_at FROM proofmerge.runs
    WHERE org_id = :org_id AND repo_id = :repo_id AND id = :run_id
    FOR UPDATE
""")
_REQUEST_CANCEL = text("""
    UPDATE proofmerge.runs SET cancel_requested_at = now()
    WHERE org_id = :org_id AND repo_id = :repo_id AND id = :run_id AND cancel_requested_at IS NULL
""")
_QUEUE_CHECK = text("""
    INSERT INTO proofmerge.publication_outbox (org_id, repo_id, comparison_id, run_id, event_kind)
    SELECT org_id, repo_id, comparison_id, :run_id, 'check_queued'
    FROM proofmerge.check_runs
    WHERE org_id = :org_id AND repo_id = :repo_id AND comparison_id = :comparison_id
""")


def _accepted(run_id: UUID) -> RunAccepted:
    return RunAccepted(run_id=run_id, status_url=f"/v1/runs/{run_id}")


class _Intent:
    """One idempotent mutation. The repository lock makes concurrent duplicates take turns."""

    def __init__(
        self, connection: Connection, org_id: UUID, repo_id: UUID, user_id: int, operation: str, key: str,
        payload: dict,
    ) -> None:
        self._connection = connection
        self.values = {
            "org_id": org_id, "repo_id": repo_id, "user_id": user_id, "operation": operation, "key": key,
            "payload_digest": digest(payload),
        }
        connection.execute(_LOCK, {"scope": f"runs:{repo_id}"})

    def previous_run(self) -> UUID | None:
        row = self._connection.execute(_KEY, self.values).mappings().one_or_none()
        if row is None:
            return None
        if row["payload_digest"] != self.values["payload_digest"]:
            raise Problem(409, "idempotency_key_reused", "This Idempotency-Key was used for a different request.")
        return row["run_id"]

    def remember(self, run_id: UUID) -> RunAccepted:
        self._connection.execute(_SAVE_KEY, {**self.values, "run_id": run_id})
        return _accepted(run_id)


@router.get("/repos/{repo_id}/runs", operation_id="listRuns", response_model=RunPage)
def list_runs(
    request: Request,
    session: SignedIn,
    repo_id: UUID,
    pull: Annotated[int | None, Query(ge=1, le=9_223_372_036_854_775_807)] = None,
    state: RunState | None = None,
    verdict: Verdict | None = None,
    enforcement: Enforcement | None = None,
    created_after: _Timestamp = None,
    created_before: _Timestamp = None,
    author: Annotated[str | None, Query(pattern=r"^[A-Za-z0-9][A-Za-z0-9_\[\]-]{0,99}$")] = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
) -> RunPage:
    context = context_of(request)
    supplied = {
        "pull": pull, "state": state, "verdict": verdict, "enforcement": enforcement,
        "created_after": created_after, "created_before": created_before, "author": author,
    }
    values = {name: value for name, value in supplied.items() if value is not None}
    values.update(cursor_parameters(cursor))
    filters = "".join(f" AND {_FILTERS[name]}" for name in values if name in _FILTERS)
    with organization(context.engine, context.org_id) as connection:
        require_repository(connection, context.org_id, session.user_id, repo_id, READERS)
        rows = connection.execute(
            text(with_current(_LIST.format(filters=filters))),
            {**values, "org_id": context.org_id, "repo_id": repo_id, "limit": limit + 1},
        ).mappings().all()
    return RunPage(
        items=[RunSummary.model_validate(dict(row)) for row in rows[:limit]],
        next_cursor=next_cursor(list(rows), limit),
    )


@router.post("/repos/{repo_id}/runs", operation_id="createRun", status_code=202, response_model=RunAccepted)
def create_run(
    request: Request, session: Mutating, repo_id: UUID, body: CreateRun, idempotency_key: IdempotencyKey
) -> RunAccepted:
    context = context_of(request)
    with organization(context.engine, context.org_id) as connection:
        access = require_repository(connection, context.org_id, session.user_id, repo_id, MAINTAINERS)
        intent = _Intent(
            connection, context.org_id, repo_id, session.user_id, "create_run", idempotency_key,
            body.model_dump(mode="json"),
        )
        previous = intent.previous_run()
        if previous is not None:
            return _accepted(previous)
        run_id = _find_or_queue(connection, context.org_id, access, body, session.user_id)
        return intent.remember(run_id)


def _find_or_queue(connection: Connection, org_id: UUID, access: Access, body: CreateRun, user_id: int) -> UUID:
    """Return the latest attempt of an identical comparison, or queue its first one."""
    scope = {"org_id": org_id, "repo_id": access.repo_id}
    policy = connection.execute(_APPROVED_POLICY, scope).mappings().one_or_none()
    if policy is None:
        raise Problem(409, "policy_not_approved", "An owner must approve a policy before runs can start.")
    if body.policy_version is not None and body.policy_version != policy["version"]:
        raise Problem(
            409, "policy_version_stale", "That is not the approved policy version.",
            current_version=policy["version"],
        )
    workload = connection.execute(_WORKLOAD, {**scope, "workload_id": body.workload_id}).mappings().one_or_none()
    if workload is None:
        if body.workload_id is None:
            raise Problem(409, "workload_missing", "The repository has no default workload.")
        raise Problem(422, "unknown_workload", "That workload does not belong to this repository.")
    manifest = comparison_manifest(
        mode="explicit", github_repository_id=access.github_repository_id, base=body.base, head=body.head,
        target=None, workload=dict(workload), policy=dict(policy),
    )
    comparison_digest = digest(manifest)
    connection.execute(_INSERT_COMPARISON, {
        **scope, "id": uuid4(), "policy_id": policy["id"], "workload_id": workload["id"], "base": body.base,
        "head": body.head, "digest": comparison_digest, "manifest": canonical_json(manifest).decode("ascii"),
    })
    comparison = connection.execute(_COMPARISON, {**scope, "digest": comparison_digest}).mappings().one()
    latest = connection.execute(_LATEST, {**scope, "comparison_id": comparison["id"]}).mappings().one_or_none()
    if latest is not None:
        return latest["id"]
    run_id = uuid4()
    connection.execute(_INSERT_RUN, {
        **scope, "id": run_id, "comparison_id": comparison["id"], "attempt": 1, "parent_run_id": None,
        "enforcement": comparison["enforcement"],
    })
    record_event(connection, org_id, access.repo_id, user_id, "run.created", run_id, "user_requested")
    return run_id


@router.post("/runs/{run_id}/cancel", operation_id="cancelRun", status_code=202, response_model=RunAccepted)
def cancel(request: Request, session: Mutating, run_id: UUID, idempotency_key: IdempotencyKey) -> RunAccepted:
    context = context_of(request)
    with organization(context.engine, context.org_id) as connection:
        access = require_run(connection, context.org_id, session.user_id, run_id, MAINTAINERS)
        intent = _Intent(
            connection, context.org_id, access.repo_id, session.user_id, "cancel", idempotency_key,
            {"run_id": str(run_id)},
        )
        previous = intent.previous_run()
        if previous is not None:
            return _accepted(previous)
        scope = {"org_id": context.org_id, "repo_id": access.repo_id, "run_id": run_id}
        run = connection.execute(_RUN_FOR_CHANGE, scope).mappings().one_or_none()
        if run is None:
            raise Problem(404, "run_not_found", "The run was not found.")
        if run["state"] in TERMINAL:
            raise Problem(409, "run_finished", "The run has already finished.")
        if connection.execute(_REQUEST_CANCEL, scope).rowcount:
            record_event(
                connection, context.org_id, access.repo_id, session.user_id, "run.cancel_requested", run_id,
                "user_requested",
            )
        return intent.remember(run_id)


@router.post("/runs/{run_id}/replay", operation_id="replayRun", status_code=202, response_model=RunAccepted)
def replay(request: Request, session: Mutating, run_id: UUID, idempotency_key: IdempotencyKey) -> RunAccepted:
    context = context_of(request)
    with organization(context.engine, context.org_id) as connection:
        access = require_run(connection, context.org_id, session.user_id, run_id, MAINTAINERS)
        intent = _Intent(
            connection, context.org_id, access.repo_id, session.user_id, "replay", idempotency_key,
            {"run_id": str(run_id)},
        )
        previous = intent.previous_run()
        if previous is not None:
            return _accepted(previous)
        scope = {"org_id": context.org_id, "repo_id": access.repo_id}
        parent = connection.execute(_RUN_FOR_CHANGE, {**scope, "run_id": run_id}).mappings().one_or_none()
        if parent is None:  # Retention removed it while this request waited for the repository lock.
            raise Problem(404, "run_not_found", "The run was not found.")
        if parent["state"] not in TERMINAL:
            raise Problem(409, "run_not_finished", "Wait for the run to finish, or cancel it first.")
        comparison = {**scope, "comparison_id": parent["comparison_id"]}
        child = uuid4()
        connection.execute(_INSERT_RUN, {
            **comparison, "id": child, "parent_run_id": run_id, "enforcement": parent["enforcement"],
            "attempt": connection.execute(_LATEST, comparison).mappings().one()["attempt"] + 1,
        })
        connection.execute(_QUEUE_CHECK, {**comparison, "run_id": child})
        record_event(connection, context.org_id, access.repo_id, session.user_id, "run.replayed", child,
                     "user_requested")
        return intent.remember(child)
