import hmac
import json
import unittest
from dataclasses import FrozenInstanceError
from uuid import UUID

from services.api.webhooks import (
    MAX_WEBHOOK_BYTES,
    InstallationEvent,
    InstallationRepositoriesEvent,
    PullRequestEvent,
    PullRequestRevision,
    WebhookError,
    decode_delivery,
)

_SECRET = b"fixture-only-secret"
_DELIVERY = "72d3162e-cc78-11e3-81ab-4c9367dc0958"
_BASE = "1" * 40
_HEAD = "2" * 40


def _pull_request(action="opened"):
    return {
        "action": action,
        "installation": {"id": 10},
        "repository": {"id": 20},
        "number": 30,
        "pull_request": {
            "number": 30,
            "base": {"repo": {"id": 20}, "ref": "main", "sha": _BASE},
            "head": {"repo": {"id": 21}, "ref": "branches/café", "sha": _HEAD},
            "body": "synthetic PR text omitted from the event",
        },
    }


def _sign(body):
    return "sha256=" + hmac.digest(_SECRET, body, "sha256").hex()


def _decode(body, **headers):
    arguments = {
        "secret": _SECRET,
        "signature": _sign(body),
        "delivery": _DELIVERY,
        "event": "pull_request",
    }
    return decode_delivery(body, **(arguments | headers))


def _json(payload, **headers):
    return _decode(json.dumps(payload, ensure_ascii=False).encode("utf-8"), **headers)


class WebhookTests(unittest.TestCase):
    def test_github_signature_example(self):
        result = decode_delivery(
            b"Hello, World!",
            secret=b"It's a Secret to Everybody",
            signature="sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17",
            delivery=_DELIVERY,
            event="ping",
        )
        self.assertTrue(result.ignored)
        self.assertEqual(result.delivery_id, UUID(_DELIVERY))

    def test_known_pull_request_actions_project_only_selected_fields(self):
        for action in ("opened", "reopened", "synchronize"):
            with self.subTest(action=action):
                result = _json(_pull_request(action))
                self.assertFalse(result.ignored)
                self.assertEqual(
                    result.event,
                    PullRequestEvent(
                        action,
                        10,
                        20,
                        30,
                        PullRequestRevision(20, "main", _BASE),
                        PullRequestRevision(21, "branches/café", _HEAD),
                    ),
                )
                self.assertNotIn("synthetic PR text", repr(result))
                with self.assertRaises(FrozenInstanceError):
                    result.event.head.sha = _BASE

    def test_rejects_reencoded_or_invalid_signatures(self):
        original = json.dumps(_pull_request(), ensure_ascii=False).encode("utf-8")
        for signature in (
            _sign(original + b"\n"),
            _sign(original).replace("sha256=", "sha1="),
            "sha256=" + "f" * 64,
            None,
        ):
            with (
                self.subTest(signature=signature),
                self.assertRaises(WebhookError) as caught,
            ):
                _decode(original, signature=signature)
            self.assertEqual(caught.exception.code, "invalid_webhook_signature")
            self.assertEqual(caught.exception.status_code, 401)

    def test_rejects_oversized_requests(self):
        with self.assertRaises(WebhookError) as caught:
            _decode(b" " * (MAX_WEBHOOK_BYTES + 1))
        self.assertEqual(caught.exception.code, "webhook_body_too_large")
        self.assertEqual(caught.exception.status_code, 413)

    def test_rejects_bad_headers_after_verification(self):
        for header in (
            {"delivery": "client-input"},
            {"delivery": "{72d3162e-cc78-11e3-81ab-4c9367dc0958}"},
            {"delivery": "00000000-0000-0000-0000-000000000000"},
            {"event": "client input"},
        ):
            with self.subTest(header=header), self.assertRaises(WebhookError) as caught:
                _json(_pull_request(), **header)
            self.assertNotIn("client", str(caught.exception))

    def test_ignores_unsupported_signed_actions_and_events(self):
        self.assertTrue(_json({"action": "closed"}).ignored)
        self.assertTrue(_json({"action": "pushed"}, event="push").ignored)
        with self.assertRaises(WebhookError) as caught:
            _decode(b"{}", event="ping", signature=None)
        self.assertEqual(caught.exception.status_code, 401)

    def test_rejects_invalid_json_and_depth_without_payload_text(self):
        for body in (
            b'{"action":"private value"',
            b'{"action":"opened","action":"closed"}',
            b'{"action":NaN}',
            b'{"action":"\xff"}',
            b"[" * 5000 + b"]" * 5000,
        ):
            with (
                self.subTest(size=len(body)),
                self.assertRaises(WebhookError) as caught,
            ):
                _decode(body)
            self.assertEqual(caught.exception.code, "invalid_webhook_payload")
            self.assertNotIn("private value", str(caught.exception))

    def test_rejects_inconsistent_and_invalid_pull_request_identifiers(self):
        changes = (
            ("installation", {"id": True}),
            ("repository", {"id": 99}),
            ("number", 38),
            ("number", 1 << 63),
        )
        for key, value in changes:
            payload = _pull_request()
            payload[key] = value
            with self.subTest(key=key), self.assertRaises(WebhookError):
                _json(payload)

    def test_preserves_large_valid_pull_request_number(self):
        payload = _pull_request()
        payload["number"] = payload["pull_request"]["number"] = (1 << 63) - 1
        self.assertEqual(_json(payload).event.number, (1 << 63) - 1)

    def test_rejects_unusable_sha_and_branch_refs(self):
        for field, value in (
            ("sha", "HEAD"),
            ("sha", "0" * 40),
            ("ref", "../main"),
            ("ref", "next//main"),
            ("ref", "main@{1}"),
            ("ref", "-next"),
            ("ref", "branches/main.lock"),
            ("ref", "next\x00main"),
            ("ref", "next\\main"),
            ("ref", "next[main"),
        ):
            payload = _pull_request()
            payload["pull_request"]["head"][field] = value
            with (
                self.subTest(field=field, value=value),
                self.assertRaises(WebhookError),
            ):
                _json(payload)

    def test_installation_lifecycle_without_retaining_names(self):
        created = _json(
            {
                "action": "created",
                "installation": {"id": 10},
                "repositories": [{"id": 20, "full_name": "example/repo"}],
            },
            event="installation",
        )
        self.assertEqual(created.event, InstallationEvent("created", 10, (20,)))
        for action in ("suspend", "unsuspend", "deleted", "new_permissions_accepted"):
            event = _json(
                {"action": action, "installation": {"id": 10}}, event="installation"
            )
            self.assertEqual(event.event, InstallationEvent(action, 10, None))

    def test_repository_membership_changes_allow_empty_lists(self):
        result = _json(
            {
                "action": "removed",
                "installation": {"id": 10},
                "repository_selection": "selected",
                "repositories_added": [],
                "repositories_removed": [{"id": 20}],
            },
            event="installation_repositories",
        )
        self.assertEqual(
            result.event,
            InstallationRepositoriesEvent("removed", 10, "selected", (), (20,)),
        )
        with self.assertRaises(WebhookError):
            _json(
                {
                    "action": "added",
                    "installation": {"id": 10},
                    "repository_selection": "selected",
                    "repositories_added": [{"id": 20}],
                    "repositories_removed": [{"id": 20}],
                },
                event="installation_repositories",
            )
