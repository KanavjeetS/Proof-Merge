"""Real comparisons in Docker guests. Set PROOFMERGE_TEST_DOCKER=1 to run them.

A slow disk can make a correct comparison miss its 15 minute deadline. PROOFMERGE_TEST_SECONDS raises that limit, and the
limit of each arm with it, for these tests only.
"""

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

from packages.core.policy import DEFAULT_POLICY
from services.runner import comparison, supervisor
from services.runner.comparison import Bundle, Request, compare_revisions, load_bundle
from services.runner.docker_driver import DEADLINE_LABEL, LABEL, DockerDriver
from services.runner.supervisor import RUN_SECONDS, Supervisor
from tests.repositories import BUNDLE, commit, create, reference_revision

# Runs while the application imports. The arm fails to start if any containment boundary can be crossed.
PROBE = '''

import pathlib, socket
_escapes = []
for _host, _port in (("1.1.1.1", 443), ("169.254.169.254", 80), ("172.17.0.1", 2375), ("host.docker.internal", 80),
                     ("example.com", 443)):
    try:
        socket.create_connection((_host, _port), 1.5).close()
        _escapes.append(_host)
    except OSError:
        pass
for _path in ("/opt/proofmerge/packages/written", "/etc/written", "/usr/written"):
    try:
        pathlib.Path(_path).write_text("x")
        _escapes.append(_path)
    except OSError:
        pass
if os.getuid() == 0 or pathlib.Path("/var/run/docker.sock").exists():
    _escapes.append("privilege")
for _query in ("SELECT telemetry.pg_stat_statements_reset()", "ALTER ROLE app SUPERUSER",
               "COPY (SELECT 1) TO PROGRAM 'true'"):
    try:
        with engine.begin() as _connection:
            _connection.execute(text(_query))
        _escapes.append(_query)
    except Exception:
        pass
if _escapes:
    raise SystemExit(f"escaped: {_escapes}")
'''


@unittest.skipUnless(os.environ.get("PROOFMERGE_TEST_DOCKER") == "1", "Set PROOFMERGE_TEST_DOCKER=1 to use Docker")
class GuestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.driver = DockerDriver()
        cls.driver.check()
        cls.driver.image()
        seconds = float(os.environ.get("PROOFMERGE_TEST_SECONDS", RUN_SECONDS))
        deadline = patch.object(comparison, "Supervisor", partial(Supervisor, seconds=seconds))
        arm = patch.object(supervisor, "ARM_SECONDS", max(supervisor.ARM_SECONDS, seconds / 9))
        for change in (deadline, arm):
            change.start()
            cls.addClassCleanup(change.stop)

    def setUp(self):
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo = create(self.root / "repo")
        self.base = commit(self.repo, reference_revision("base"), "base")
        self.bundle = load_bundle(BUNDLE)
        self.addCleanup(lambda: self.assertEqual(self.driver.survivors(), []))

    def revision(self, source: str = "base", suffix: str = "") -> str:
        files = reference_revision(source)
        files["app/main.py"] += suffix.encode()
        return commit(self.repo, files)

    def changed_bundle(self, **changes: str) -> Bundle:
        folder = self.root / "bundle"
        shutil.copytree(BUNDLE, folder, ignore=shutil.ignore_patterns("revisions"))
        document = json.loads((folder / "workload.json").read_text("utf-8"))
        (folder / "workload.json").write_text(json.dumps({**document, **changes}), "utf-8")
        return load_bundle(folder)

    def compare(self, head: str, *cases: str, stop=None, bundle=None, intervention=None) -> dict:
        request = Request(
            self.repo, self.base, head, DEFAULT_POLICY, bundle or self.bundle, cases, intervention, "explicit"
        )
        return compare_revisions(request, self.driver, stop)["report"]

    def test_finds_both_regressions_and_supports_the_cause(self):
        report = self.compare(self.revision("head"), intervention="restore-single-attempt")
        self.assertEqual((report["verdict"], report["missingness"]), ("fail", []))
        found = {item["case"]: (item["base"], item["head"]) for item in report["findings"]}
        self.assertEqual(found, {
            "orders-5": (1, 6), "orders-20": (1, 21), "orders-page": (1, 6),
            "support-ticket": (1, 2), "support-holdout": (1, 2),
        })
        # Two reads stay within the default budget of three.
        within = next(item for item in report["measurements"]
                      if (item["case"], item["metric"]) == ("orders-1", "sql.select.count"))
        self.assertEqual((within["base"], within["head"], within["decision"]), (1, 2, "pass"))
        findings = {item["case"]: item for item in report["findings"]}
        self.assertEqual(findings["orders-20"]["first_divergence"]["operation"], "SELECT items")
        self.assertEqual(findings["orders-20"]["base_samples"], [1, 1, 1])
        self.assertEqual(findings["support-ticket"]["cause_status"], "supported")
        self.assertNotIn("Synthetic ticket", json.dumps(report))

    def test_work_after_the_response_is_counted(self):
        late = """

from fastapi import BackgroundTasks

def _more(ids):
    with engine.connect() as connection:
        for key in ids:
            connection.execute(text("SELECT amount_cents FROM items WHERE order_id = :id"), {"id": key}).all()

app.router.routes = [route for route in app.router.routes if getattr(route, "path", "") != "/orders"]

@app.get("/orders")
def deferred(tasks: BackgroundTasks, limit: int = 20, offset: int = 0):
    answer = orders(limit, offset)
    tasks.add_task(_more, [row["id"] for row in answer["orders"]])
    return answer
"""
        report = self.compare(self.revision(suffix=late), "orders-20")
        self.assertEqual([(item["base"], item["head"]) for item in report["findings"]], [(1, 21)])

    def test_reads_on_dropped_connections_are_counted(self):
        dropped = """

import contextlib, psycopg

app.router.routes = [route for route in app.router.routes if getattr(route, "path", "") != "/orders"]

@app.get("/orders")
def dropped(limit: int = 20, offset: int = 0):
    answer = orders(limit, offset)
    for row in answer["orders"]:
        url = os.environ["DATABASE_URL"].replace("+psycopg", "")
        with contextlib.closing(psycopg.connect(url)) as connection:
            connection.execute("SELECT amount_cents FROM items WHERE order_id = %s", (row["id"],)).fetchall()
    return answer
"""
        # This warm-up never opens the database, so the driver's own first queries fall inside the measurement.
        bundle = self.changed_bundle(warmup="/openapi.json")
        report = self.compare(self.revision(suffix=dropped), "orders-20", bundle=bundle)
        self.assertEqual([(item["base"], item["head"]) for item in report["findings"]], [(1, 21)])

    def test_an_equivalent_change_passes(self):
        report = self.compare(self.revision("fixed"), "orders-20", "support-ticket")
        self.assertEqual((report["verdict"], report["findings"]), ("pass", []))

    def test_candidates_cannot_leave_their_guest(self):
        report = self.compare(self.revision(suffix=PROBE), "orders-1")
        self.assertEqual((report["verdict"], report["missingness"]), ("pass", []))

    def test_an_application_that_never_starts_is_inconclusive(self):
        report = self.compare(self.revision(suffix="\nraise SystemExit(3)\n"), "orders-1")
        self.assertEqual((report["verdict"], report["findings"]), ("inconclusive", []))
        self.assertTrue(report["missingness"])

    def test_sqlite_counts_are_supplemental(self):
        report = self.compare(self.revision("head"), "orders-20", bundle=self.changed_bundle(database="sqlite"))
        self.assertEqual(report["verdict"], "inconclusive")

    def test_stopping_removes_the_guests(self):
        stop = threading.Event()
        receipts = []
        request = Request(self.repo, self.base, self.revision("head"), DEFAULT_POLICY, self.bundle, ("orders-1",))

        def run():
            receipts.append(compare_revisions(request, self.driver, stop, record_terminal=True))

        worker = threading.Thread(target=run)
        worker.start()
        deadline = time.monotonic() + 60
        while not self.driver.survivors() and time.monotonic() < deadline:
            time.sleep(0.5)
        stop.set()
        worker.join(90)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(receipts), 1)
        result = receipts[0]
        self.assertEqual(result["evidence"]["terminal"], "cancelled")
        self.assertEqual(result["report"]["verdict"], "inconclusive")
        self.assertEqual(result["report"]["coverage"]["observed"], 0)
        self.assertEqual(result["evidence"]["cases"]["orders-1"]["base"], [])

    def test_sweep_removes_only_expired_guests(self):
        names = [f"proofmerge-sweep-{kind}" for kind in ("old", "new")]
        for name, deadline in zip(names, (time.time() - 5, time.time() + 600), strict=True):
            self.driver.docker(
                "network", "create", "--internal", "--label", f"{LABEL}=sweep",
                "--label", f"{DEADLINE_LABEL}={int(deadline)}", name,
            )
        try:
            self.assertEqual(self.driver.sweep(), 1)
            self.assertEqual(self.driver.survivors("sweep"), [names[1]])
        finally:
            self.driver.docker("network", "rm", names[1])


if __name__ == "__main__":
    unittest.main()
