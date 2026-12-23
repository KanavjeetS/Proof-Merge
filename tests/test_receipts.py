import os
import unittest
from uuid import uuid4

DATABASE_URL = os.environ.get("PROOFMERGE_TEST_DATABASE_URL")


@unittest.skipUnless(DATABASE_URL, "Requires a migrated disposable PostgreSQL database")
class ReceiptRecorderTests(unittest.TestCase):
    def setUp(self):
        from sqlalchemy import create_engine, text

        self.text = text
        self.admin = create_engine(DATABASE_URL)
        self.webhook = create_engine(
            DATABASE_URL, connect_args={"options": "-c role=proofmerge_webhook"}
        )
        self.addCleanup(self.admin.dispose)
        self.addCleanup(self.webhook.dispose)
        self.org = uuid4()
        self.installation = uuid4()
        self.github_installation = 1 + (self.installation.int % (2**63 - 2))
        with self.admin.begin() as connection:
            connection.execute(
                text("INSERT INTO proofmerge.organizations (id, slug) VALUES (:id, :slug)"),
                {"id": self.org, "slug": "receipt-test-" + self.org.hex},
            )
            parameters = {"org": self.org, "id": self.installation, "github": self.github_installation}
            connection.execute(
                text("""
                    INSERT INTO proofmerge.installations (org_id, id, github_installation_id)
                    VALUES (:org, :id, :github)
                """),
                parameters,
            )
            connection.execute(
                text("""
                    INSERT INTO proofmerge_ingress.installation_routes
                        (github_installation_id, org_id, installation_id)
                    VALUES (:github, :org, :id)
                """),
                parameters,
            )

    def test_receipts_are_retrievable_and_duplicate_deliveries_do_not_insert(self):
        from services.api.receipts import ReceiptRecorder
        from services.api.webhooks import Delivery, PullRequestEvent, PullRequestRevision

        event = PullRequestEvent(
            "synchronize", self.github_installation, 99, 4,
            PullRequestRevision(99, "main", "0" * 40),
            PullRequestRevision(99, "change", "1" * 40),
        )
        delivery = Delivery(uuid4(), "pull_request", event)
        record = ReceiptRecorder(self.webhook)
        self.assertEqual(record(delivery), "recorded")
        self.assertEqual(record(delivery), "duplicate")
        with self.admin.begin() as connection:
            rows = connection.execute(
                self.text("""
                    SELECT org_id, event_name, pull_number, github_repository_id
                    FROM proofmerge.webhook_receipts WHERE delivery_id = :delivery
                """),
                {"delivery": delivery.delivery_id},
            ).all()
        self.assertEqual(rows, [(self.org, "pull_request", 4, 99)])

    def test_unknown_installation_and_unsupported_event_are_ignored(self):
        from services.api.receipts import ReceiptRecorder
        from services.api.webhooks import Delivery, InstallationEvent

        record = ReceiptRecorder(self.webhook)
        self.assertEqual(record(Delivery(uuid4(), "ping")), "ignored")
        self.assertEqual(
            record(Delivery(uuid4(), "installation", InstallationEvent("created", 1, None))),
            "ignored",
        )

    def test_repository_changes_keep_the_bounded_ids_for_their_action(self):
        from services.api.receipts import ReceiptRecorder
        from services.api.webhooks import Delivery, InstallationRepositoriesEvent

        record = ReceiptRecorder(self.webhook)
        for action, added, removed, expected in (
            ("added", (5, 6), (), [5, 6]),
            ("removed", (), tuple(range(1, 1202)), list(range(1, 1001))),
        ):
            event = InstallationRepositoriesEvent(action, self.github_installation, "selected", added, removed)
            delivery = Delivery(uuid4(), "installation_repositories", event)
            self.assertEqual(record(delivery), "recorded")
            with self.admin.begin() as connection:
                stored = connection.execute(
                    self.text("SELECT repository_ids FROM proofmerge.webhook_receipts WHERE delivery_id = :id"),
                    {"id": delivery.delivery_id},
                ).scalar_one()
            self.assertEqual(stored, expected)
