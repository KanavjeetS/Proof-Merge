import json
import logging
import re
import threading
import unittest
import urllib.error
import urllib.request
from uuid import uuid4

try:
    import httpx  # noqa: F401
    import jwt  # noqa: F401
    import sqlalchemy  # noqa: F401
except ModuleNotFoundError:
    raise unittest.SkipTest("The worker dependencies are not installed") from None

from services.worker.__main__ import JsonFormatter, SettingsError, load_settings, run_loop
from services.worker.metrics import Heartbeat, render, serve
from tests.support import DatabaseTestCase, requires_database

ENVIRONMENT = {
    "PROOFMERGE_WORKER_DATABASE_URL": "postgresql://unused", "PROOFMERGE_ORG_ID": str(uuid4()),
    "PROOFMERGE_PUBLIC_URL": "https://proofmerge.test/", "PROOFMERGE_EVIDENCE_DIR": "evidence",
}


class RuntimeTests(unittest.TestCase):
    def test_settings(self):
        settings = load_settings(ENVIRONMENT)
        self.assertEqual((settings.public_url, settings.app_id, settings.metrics_address),
                         ("https://proofmerge.test", None, "127.0.0.1:9464"))
        for change in (
            {"PROOFMERGE_ORG_ID": "nope"}, {"PROOFMERGE_PUBLIC_URL": "javascript:x"},
            {"PROOFMERGE_EVIDENCE_DIR": ""}, {"PROOFMERGE_GITHUB_APP_ID": "1"},
            {"PROOFMERGE_GITHUB_API_URL": "http://github.example"},
        ):
            with self.subTest(change=change), self.assertRaises(SettingsError):
                load_settings({**ENVIRONMENT, **change})

    def test_one_failing_step_does_not_stop_the_others(self):
        stop, ran = threading.Event(), []

        def broken():
            raise RuntimeError("secret-value")

        def working():
            ran.append(True)
            stop.set()
            return True

        with self.assertLogs("services.worker", "ERROR") as logs:
            run_loop({"intake": broken, "publisher": working}, (broken,), stop, Heartbeat())
        self.assertEqual(ran, [True])
        lines = [json.loads(JsonFormatter().format(record)) for record in logs.records]
        self.assertEqual([line["step"] for line in lines], ["maintenance", "intake"])
        self.assertNotIn("secret-value", json.dumps(lines))
        logging.getLogger("services.worker").handlers.clear()

    def test_health_turns_unhealthy_when_the_loop_stalls(self):
        now = [0.0]
        heartbeat = Heartbeat(60, lambda: now[0])
        server = serve("127.0.0.1:0", lambda: "up 1\n", heartbeat)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def get(path):
            try:
                with urllib.request.urlopen(base + path, timeout=5) as response:  # noqa: S310
                    return response.status, response.read().decode()
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, error.read().decode()

        self.assertEqual(get("/healthz"), (200, "ok\n"))
        self.assertEqual(get("/metrics"), (200, "up 1\n"))
        self.assertEqual(get("/other")[0], 404)
        now[0] = 61
        self.assertEqual(get("/healthz")[0], 503)
        heartbeat.beat()
        self.assertEqual(get("/healthz")[0], 200)


@requires_database
class MetricsTests(DatabaseTestCase):
    def test_metrics_report_the_queue_without_identifiers(self):
        repo = self.seed_repository()
        self.seed_run(repo, check=True)
        run_id, comparison_id, _ = self.seed_run(repo, check=True)
        with self.tx() as sql:
            sql("UPDATE proofmerge.runs SET state = 'failed', verdict = 'inconclusive', reason_code = 'x', "
                "finished_at = now() WHERE id = :id", id=run_id)
            sql("INSERT INTO proofmerge.publication_outbox (org_id, repo_id, comparison_id, run_id, event_kind, "
                "last_error_code) VALUES (:org, :repo, :comparison, :run, 'check_finalized', 'github_transient')",
                org=repo.org_id, repo=repo.repo_id, comparison=comparison_id, run=run_id)
        text = render(self.engine("proofmerge_worker"), repo.org_id)
        for line in ('proofmerge_runs{state="queued"} 1', 'proofmerge_runs{state="failed"} 1',
                     "proofmerge_incomplete_fraction 1.0", "proofmerge_outbox_pending 1.0",
                     "proofmerge_outbox_failed 1.0", "proofmerge_expired_leases 0.0",
                     "proofmerge_receipts_pending 0.0", "proofmerge_evidence_bytes 0.0"):
            self.assertIn(line, text.splitlines())
        self.assertEqual(set(re.findall(r'(\w+)="', text)), {"state", "quantile"})
        for identifier in (str(repo.org_id), str(repo.repo_id), str(run_id)):
            self.assertNotIn(identifier, text)
