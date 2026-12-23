"""Persist projected GitHub deliveries without retaining their bodies."""

from typing import Literal

from sqlalchemy import Engine, text

from .webhooks import Delivery, InstallationRepositoriesEvent, PullRequestEvent

MAX_REPOSITORY_IDS = 1000

Disposition = Literal["recorded", "duplicate", "ignored"]

_ROUTE = text("""
    SELECT org_id, installation_id
    FROM proofmerge_ingress.installation_routes
    WHERE github_installation_id = :github_installation_id
""")
_TENANT = text("SELECT set_config('proofmerge.org_id', :org_id, true)")
_RECEIPT = text("""
    INSERT INTO proofmerge.webhook_receipts (
        delivery_id, org_id, installation_id, github_repository_id,
        pull_number, event_name, action, repository_ids
    )
    VALUES (
        :delivery_id, :org_id, :installation_id, :github_repository_id,
        :pull_number, :event_name, :action, :repository_ids
    )
    ON CONFLICT (delivery_id) DO NOTHING
    RETURNING delivery_id
""")


class ReceiptRecorder:
    def __init__(self, engine: Engine) -> None:
        if engine.dialect.name != "postgresql":
            raise ValueError("Webhook receipts require PostgreSQL")
        self._engine = engine

    def __call__(self, delivery: Delivery) -> Disposition:
        event = delivery.event
        if event is None:
            return "ignored"
        pull_request = event if isinstance(event, PullRequestEvent) else None
        with self._engine.begin() as connection:
            route = connection.execute(
                _ROUTE, {"github_installation_id": event.installation_id}
            ).mappings().one_or_none()
            if route is None:
                return "ignored"
            connection.execute(_TENANT, {"org_id": str(route["org_id"])})
            inserted = connection.execute(
                _RECEIPT,
                {
                    "delivery_id": delivery.delivery_id,
                    "org_id": route["org_id"],
                    "installation_id": route["installation_id"],
                    "github_repository_id": pull_request.repo_id if pull_request else None,
                    "pull_number": pull_request.number if pull_request else None,
                    "event_name": delivery.event_name,
                    "action": event.action,
                    "repository_ids": _changed_repositories(event),
                },
            ).scalar_one_or_none()
        return "recorded" if inserted is not None else "duplicate"


def _changed_repositories(event: object) -> list[int] | None:
    """Keep only the IDs the action is about, bounded by the receipt's column limit."""
    if not isinstance(event, InstallationRepositoriesEvent):
        return None
    changed = event.repositories_added if event.action == "added" else event.repositories_removed
    return list(changed[:MAX_REPOSITORY_IDS])
