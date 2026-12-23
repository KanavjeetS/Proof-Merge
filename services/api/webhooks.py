"""Verify and project GitHub App webhooks into immutable ingress records."""

import hmac
import json
import re
from dataclasses import dataclass
from typing import NoReturn
from uuid import UUID

MAX_WEBHOOK_BYTES = 1024 * 1024
_MAX_GITHUB_ID = (1 << 63) - 1
_EVENT_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SIGNATURE = re.compile(r"sha256=[0-9a-f]{64}")
_SHA = re.compile(r"[0-9a-f]{40}")
_BRANCH_FORBIDDEN = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")
_ACTIONS = {
    "pull_request": frozenset({"opened", "reopened", "synchronize", "edited"}),
    "installation": frozenset(
        {"created", "deleted", "suspend", "unsuspend", "new_permissions_accepted"}
    ),
    "installation_repositories": frozenset({"added", "removed"}),
}


class WebhookError(ValueError):
    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class PullRequestRevision:
    repo_id: int
    ref: str
    sha: str


@dataclass(frozen=True, slots=True)
class PullRequestEvent:
    action: str
    installation_id: int
    repo_id: int
    number: int
    base: PullRequestRevision
    head: PullRequestRevision


@dataclass(frozen=True, slots=True)
class InstallationEvent:
    action: str
    installation_id: int
    repository_ids: tuple[int, ...] | None


@dataclass(frozen=True, slots=True)
class InstallationRepositoriesEvent:
    action: str
    installation_id: int
    repository_selection: str
    repositories_added: tuple[int, ...]
    repositories_removed: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Delivery:
    delivery_id: UUID
    event_name: str
    event: (
        PullRequestEvent | InstallationEvent | InstallationRepositoriesEvent | None
    ) = None

    @property
    def ignored(self) -> bool:
        return self.event is None


def _invalid_payload() -> WebhookError:
    return WebhookError("invalid_webhook_payload", "Invalid GitHub webhook payload.")


def _deduplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _invalid_payload()
        result[key] = value
    return result


def _invalid_number(_: str) -> NoReturn:
    raise _invalid_payload()


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise _invalid_payload()
    return value


def _identifier(value: object) -> int:
    if type(value) is not int or not 0 < value <= _MAX_GITHUB_ID:
        raise _invalid_payload()
    return value


def _object_id(value: object) -> int:
    return _identifier(_object(value).get("id"))


def _repository_ids(value: object) -> tuple[int, ...]:
    if not isinstance(value, list):
        raise _invalid_payload()
    ids = tuple(_object_id(repository) for repository in value)
    if len(set(ids)) != len(ids):
        raise _invalid_payload()
    return ids


def _branch_ref(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise _invalid_payload()
    if (
        value == "@"
        or value.startswith("-")
        or value.endswith(".")
        or ".." in value
        or "@{" in value
        or _BRANCH_FORBIDDEN.search(value)
        or any(
            not part or part.startswith(".") or part.endswith(".lock")
            for part in value.split("/")
        )
    ):
        raise _invalid_payload()
    try:
        if len(value.encode("utf-8")) > 1024:
            raise _invalid_payload()
    except UnicodeEncodeError:
        raise _invalid_payload() from None
    return value


def _revision(value: object) -> PullRequestRevision:
    fields = _object(value)
    sha = fields.get("sha")
    if not isinstance(sha, str) or not _SHA.fullmatch(sha) or sha == "0" * 40:
        raise _invalid_payload()
    return PullRequestRevision(
        _object_id(fields.get("repo")), _branch_ref(fields.get("ref")), sha
    )


def _pull_request(
    action: str, installation_id: int, payload: dict[str, object]
) -> PullRequestEvent:
    repo_id = _object_id(payload.get("repository"))
    number = _identifier(payload.get("number"))
    pull_request = _object(payload.get("pull_request"))
    base = _revision(pull_request.get("base"))
    head = _revision(pull_request.get("head"))
    if _identifier(pull_request.get("number")) != number or base.repo_id != repo_id:
        raise _invalid_payload()
    return PullRequestEvent(action, installation_id, repo_id, number, base, head)


def _repository_change(
    action: str, installation_id: int, payload: dict[str, object]
) -> InstallationRepositoriesEvent:
    selection = payload.get("repository_selection")
    if not isinstance(selection, str) or selection not in {"all", "selected"}:
        raise _invalid_payload()
    added = _repository_ids(payload.get("repositories_added"))
    removed = _repository_ids(payload.get("repositories_removed"))
    if set(added).intersection(removed):
        raise _invalid_payload()
    return InstallationRepositoriesEvent(
        action, installation_id, selection, added, removed
    )


def decode_delivery(
    body: bytes,
    *,
    secret: bytes,
    signature: str | None,
    delivery: str | None,
    event: str | None,
) -> Delivery:
    """Decode original JSON bytes from a GitHub App delivery.

    The caller applies its transport limits and resolves installation and
    repository membership before recording or scheduling work.
    """
    if not isinstance(secret, bytes) or not secret:
        raise WebhookError(
            "webhook_unavailable", "Webhook verification is unavailable.", 503
        )
    if not isinstance(body, bytes):
        raise _invalid_payload()
    if len(body) > MAX_WEBHOOK_BYTES:
        raise WebhookError(
            "webhook_body_too_large", "GitHub webhook body is too large.", 413
        )
    if not isinstance(signature, str) or not _SIGNATURE.fullmatch(signature):
        raise WebhookError(
            "invalid_webhook_signature", "Invalid GitHub webhook signature.", 401
        )
    expected = "sha256=" + hmac.digest(secret, body, "sha256").hex()
    if not hmac.compare_digest(signature, expected):
        raise WebhookError(
            "invalid_webhook_signature", "Invalid GitHub webhook signature.", 401
        )

    try:
        if not isinstance(delivery, str) or len(delivery) != 36:
            raise ValueError()
        delivery_id = UUID(delivery)
        if str(delivery_id) != delivery.lower() or delivery_id.int == 0:
            raise ValueError()
    except ValueError:
        raise WebhookError(
            "invalid_delivery_id", "Invalid GitHub delivery ID."
        ) from None
    if not isinstance(event, str) or not _EVENT_NAME.fullmatch(event):
        raise WebhookError("invalid_event_name", "Invalid GitHub event name.")
    if event not in _ACTIONS:
        return Delivery(delivery_id, event)

    try:
        payload = _object(
            json.loads(
                body.decode("utf-8"),
                object_pairs_hook=_deduplicate_keys,
                parse_constant=_invalid_number,
            )
        )
    except WebhookError:
        raise
    except (ValueError, RecursionError):
        raise _invalid_payload() from None
    action = payload.get("action")
    if not isinstance(action, str) or not _EVENT_NAME.fullmatch(action):
        raise _invalid_payload()
    if action not in _ACTIONS[event]:
        return Delivery(delivery_id, event)
    # An edit matters only when it retargets the pull request; titles and descriptions change nothing.
    changes = payload.get("changes")
    if action == "edited" and not (isinstance(changes, dict) and changes.get("base")):
        return Delivery(delivery_id, event)

    installation_id = _object_id(payload.get("installation"))
    if event == "pull_request":
        return Delivery(
            delivery_id, event, _pull_request(action, installation_id, payload)
        )
    if event == "installation_repositories":
        return Delivery(
            delivery_id, event, _repository_change(action, installation_id, payload)
        )

    repositories = (
        _repository_ids(payload["repositories"]) if "repositories" in payload else None
    )
    return Delivery(
        delivery_id, event, InstallationEvent(action, installation_id, repositories)
    )
