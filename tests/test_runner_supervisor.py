import copy
import json
import subprocess
import sys
import threading
import time
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from packages.core.evidence import evaluate, parse_evidence
from packages.core.policy import DEFAULT_POLICY, MODEL_ATTEMPTS, SQL_READS
from packages.core.workload import descriptor, parse_descriptor, parse_workload, request_fingerprint
from services.runner import docker_driver
from services.runner.image import verifier
from services.runner.image.verifier import ModelGateway, judge, summarize_statements
from services.runner.supervisor import NOOP_ENV, Plan, Supervisor, job_for
from tests.repositories import BUNDLE

DOCUMENT = json.loads((BUNDLE / "workload.json").read_text())
WORKLOAD = parse_workload(DOCUMENT)
SOURCE = {"source": "pg_stat_statements", "version": "1", "completeness": "authoritative"}


class FakeDriver:
    """Return scripted results and record how each arm was started."""

    isolation = "test"
    resources = "none"

    def __init__(self, behaviour=lambda source, env: {}):
        self.behaviour = behaviour
        self.started = []
        self.open = 0

    @contextmanager
    def arm(self, run, job, source, environment, seconds, stop):
        self.started.append((source.decode(), environment))
        self.open += 1
        try:
            yield self
        finally:
            self.open -= 1
        self.job = job

    def message(self, timeout, stop):
        source, environment = self.started[-1]
        change = self.behaviour(source, environment)
        if isinstance(change, Exception):
            raise change
        if "failure" in change:
            return {"event": "result", "failure": change["failure"], "cases": []}
        reads = change.get("reads", lambda case: 1)
        calls = change.get("calls", 1)
        cases = []
        for case in WORKLOAD.cases:
            sql = case.metrics and SQL_READS in case.metrics
            cases.append({
                "case": case.key, "http_status": 200, "oracle": change.get("oracle", "ok"), "duration_ms": 3,
                "sql": [{"fingerprint": "a" * 64, "operation": "SELECT items", "calls": reads(case)}] if sql else [],
                "model": [] if sql else [
                    {"operation": "classify-a", "number": n, "outcome": "success", "reason": "repeat" if n > 1 else "initial",
                     "model": "fixture-classifier-v1", "usage": None, "billing": "chargeable"} for n in range(1, calls + 1)
                ],
                "model_complete": change.get("model_complete", True),
            })
        return {"event": "result", "failure": None, "startup_ms": 5, "cases": cases, "sql_source": SOURCE}


def plan(**changes):
    values = {"run": "r", "comparison_digest": "a" * 64, "workload": WORKLOAD, "fixture": "", "base": b"base",
              "head": b"head", "cases": WORKLOAD.cases, **changes}
    return Plan(**values)


def report(evidence):
    return evaluate(parse_evidence(evidence), DEFAULT_POLICY, parse_descriptor(descriptor(WORKLOAD, DOCUMENT)))


def regressed(source, env):
    if source != "head":
        return {}
    return {"reads": lambda case: case.input_size + 1, "calls": int(env.get("APP_CLASSIFY_ATTEMPTS", "2"))}


class SupervisorTests(unittest.TestCase):
    def test_pairs_alternate_on_fresh_guests_and_reproduce_the_regression(self):
        driver = FakeDriver(regressed)
        evidence = Supervisor(driver).run(plan())
        self.assertEqual([name for name, _ in driver.started], ["base", "head", "head", "base", "base", "head"])
        self.assertEqual(driver.open, 0)
        result = report(evidence)
        self.assertEqual(result["verdict"], "fail")
        measured = {(item["case"], item["metric"]): (item["base"], item["head"]) for item in result["findings"]}
        self.assertEqual(measured["orders-20", SQL_READS], (1, 21))
        self.assertEqual(measured["support-ticket", MODEL_ATTEMPTS], (1, 2))

    def test_intervention_uses_a_noop_control_and_holdout(self):
        driver = FakeDriver(regressed)
        result = report(Supervisor(driver).run(plan(interventions=WORKLOAD.interventions)))
        environments = [env for _, env in driver.started[6:]]
        self.assertEqual(environments.count(NOOP_ENV), 3)
        self.assertEqual(environments.count({"APP_CLASSIFY_ATTEMPTS": "1"}), 3)
        causes = {item["case"]: item["cause_status"] for item in result["findings"]}
        self.assertEqual(causes["support-ticket"], "supported")
        self.assertEqual(causes["orders-20"], "rejected")

    def test_failures_are_visible_and_never_pass(self):
        for behaviour in (
            {"failure": "app_unavailable"}, {"oracle": "missing"}, {"oracle": "status"}, {"model_complete": False},
        ):
            with self.subTest(behaviour=behaviour):
                evidence = Supervisor(FakeDriver(lambda *_, change=behaviour: change)).run(plan())
                self.assertEqual(report(evidence)["verdict"], "inconclusive")

    def test_deadline_stops_new_guests_and_reports_missing_pairs(self):
        driver = FakeDriver()
        result = report(Supervisor(driver, seconds=-1).run(plan()))
        self.assertEqual((driver.started, result["verdict"]), ([], "inconclusive"))
        self.assertIn("deadline_exceeded", {gap["reason"] for gap in result["missingness"]})

    def test_guest_errors_propagate_after_cleanup(self):
        driver = FakeDriver(lambda *_: RuntimeError("guest lost"))
        with self.assertRaisesRegex(RuntimeError, "guest lost"):
            Supervisor(driver, threading.Event()).run(plan())
        self.assertEqual(driver.open, 0)

    def test_application_never_receives_the_oracle(self):
        driver = FakeDriver()
        Supervisor(driver).run(plan())
        self.assertEqual({tuple(env) for _, env in driver.started}, {()})
        self.assertIn("expected", job_for(plan())["cases"][0])


class VerifierTests(unittest.TestCase):
    MESSAGES = [{"role": "user", "content": "x"}]
    REPLY = {"status": 200, "content": "ok", "usage": None}

    def gateway(self, *replies, repeat_last=False):
        identity = request_fingerprint("m", self.MESSAGES)
        return ModelGateway([{"key": "f", "fingerprint": identity, "replies": list(replies), "repeat_last": repeat_last}])

    def ask(self, gateway, **changes):
        return gateway.reply({"model": "m", "messages": self.MESSAGES, **changes})

    def test_gateway_separates_retries_from_repeats(self):
        limited = {"status": 429, "content": None, "usage": None}
        gateway = self.gateway(limited, self.REPLY, repeat_last=True)
        self.assertEqual([self.ask(gateway)[0] for _ in range(3)], [429, 200, 200])
        attempts, complete = gateway.finish()
        self.assertEqual([item["reason"] for item in attempts], ["initial", "retry", "repeat"])
        self.assertEqual([item["billing"] for item in attempts], ["nonchargeable", "chargeable", "chargeable"])
        self.assertTrue(complete)

    def test_unmatched_exhausted_and_streaming_calls_make_the_record_incomplete(self):
        for change in ({"messages": []}, {"model": "other"}, {"stream": True}):
            with self.subTest(change=change):
                gateway = self.gateway(self.REPLY)
                self.assertGreaterEqual(self.ask(gateway, **change)[0], 400)
                self.assertFalse(gateway.finish()[1])
        gateway = self.gateway(self.REPLY)
        self.ask(gateway)
        self.assertEqual(self.ask(gateway)[0], 424)
        attempts, complete = gateway.finish()
        self.assertEqual((len(attempts), complete), (2, False))

    def test_calls_outside_a_measured_request_are_noticed(self):
        gateway = self.gateway(self.REPLY)
        self.assertTrue(gateway.finish()[1])
        self.assertEqual(self.ask(gateway)[0], 409)
        self.assertTrue(gateway.saw_late_attempt())
        gateway.start()
        self.assertFalse(gateway.saw_late_attempt())

    def test_oracle_is_exact_about_status_types_and_values(self):
        case = {"status": 200, "expected": {"orders": [{"id": 1, "amount": 100}]}}
        for body, expected in (
            ({"orders": [{"id": 1, "amount": 100}]}, "ok"),
            ({"orders": [{"id": 1, "amount": 101}]}, "invariants"),
            ({"orders": []}, "invariants"),
            ({"orders": [{"id": 1, "amount": 100.0}]}, "schema"),
            ({"orders": [{"id": True, "amount": 100}]}, "schema"),
            ({"orders": [{"id": 1}]}, "schema"),
        ):
            with self.subTest(body=body):
                self.assertEqual(judge(case, (200, json.dumps(body).encode())), expected)
        self.assertEqual(judge(case, None), "missing")
        self.assertEqual(judge(case, (500, b"{}")), "status")
        self.assertEqual(judge(case, (200, b"<html>")), "schema")

    def test_statements_are_reduced_before_leaving_the_guest_network(self):
        rows = [("SELECT a FROM t WHERE b = 'customer@example.com'", 2, True), ("SELECT a FROM t WHERE b = $1", 1, True),
                ("select pg_catalog.version()", 1, True), ("INSERT INTO t VALUES ($1)", 4, True)]
        summary = summarize_statements(copy.deepcopy(rows))
        self.assertEqual([(row["operation"], row["calls"]) for row in summary], [("SELECT t", 3)])
        self.assertNotIn("customer", json.dumps(summary))
        self.assertIsNone(summarize_statements(None))

    def test_every_way_of_reading_is_counted_or_refused(self):
        def reads(*rows):
            summary = summarize_statements([(statement, 1, toplevel) for statement, toplevel in rows])
            return None if summary is None else [(row["operation"], row["calls"]) for row in summary]

        cursors = [(f'DECLARE "c_{n}" NO SCROLL CURSOR WITHOUT HOLD FOR SELECT a FROM t WHERE id = $1', True) for n in range(3)]
        self.assertEqual(reads(*cursors, ('FETCH FORWARD 50 FROM "c_1"', True), ("CLOSE c_1", True)), [("SELECT t", 3)])
        self.assertEqual(reads(*[("COPY (SELECT a FROM t) TO STDOUT", top) for top in (True, False)]), [("COPY t", 1)])
        self.assertEqual(reads(("COPY t (a, b) FROM STDIN", True), ("BEGIN", True), ("DO $$ x $$", True)), [])
        check = 'SELECT $2 FROM ONLY "public"."orders" x WHERE "id" OPERATOR(pg_catalog.=) $1 FOR KEY SHARE OF x'
        self.assertEqual(reads((check, False)), [])
        self.assertEqual(reads((check, True)), [("SELECT public.orders", 1)])
        self.assertEqual(reads(("SELECT a FROM t", False)), [("SELECT t", 1)])
        for statement in ("CREATE TABLE x AS SELECT * FROM t", "EXPLAIN ANALYZE SELECT * FROM t", "REFRESH MATERIALIZED VIEW v"):
            with self.subTest(statement=statement):
                self.assertIsNone(reads(("SELECT a FROM t", True), (statement, True)))


class ChannelTests(unittest.TestCase):
    def test_closing_a_silent_guest_does_not_wait_for_it(self):
        start = subprocess.Popen

        def silent(_command, **options):
            return start([sys.executable, "-c", "import time; time.sleep(60)"], **options)

        with patch.object(docker_driver.subprocess, "Popen", silent):
            channel = docker_driver.Channel([], {})
        started = time.monotonic()
        closing = threading.Thread(target=channel.close, daemon=True)
        closing.start()
        closing.join(20)
        self.assertFalse(closing.is_alive())
        self.assertLess(time.monotonic() - started, 15)


class InstalledTests(unittest.TestCase):
    def test_a_stalled_start_leaves_no_container(self):
        calls = []

        def docker(*arguments, **_options):
            calls.append(arguments)
            if arguments[0] == "run":
                raise docker_driver.GuestError("docker_timeout", "docker run timed out")
            return ""

        driver = docker_driver.DockerDriver()
        with patch.object(driver, "docker", docker), patch.object(driver, "image", lambda: "image"):
            with self.assertRaisesRegex(docker_driver.GuestError, "timed out"):
                driver.installed()
        started = calls[0][calls[0].index("--name") + 1]
        self.assertEqual(calls[1:], [("rm", "-f", started)])


class FakeFixture:
    """A database whose application keeps reading for a while after each response."""

    def __init__(self, delays=()):
        self.delays = delays
        self.started = None

    def reset(self):
        self.started = time.monotonic()
        return True

    def read(self):
        elapsed = time.monotonic() - self.started
        return [("SELECT a FROM t", 1 + sum(elapsed > delay for delay in self.delays), True)]


class LockedFixture(FakeFixture):
    """A database whose previous request still holds a lock, so it cannot be reset."""

    def reset(self):
        return False


class MeasurementTests(unittest.TestCase):
    CASE = {"key": "a", "method": "GET", "path": "/", "body": None, "status": 200, "expected": {}, "timeout": 5}

    def measure(self, fixture=None, gateway=None, cases=1, respond=lambda: (200, b"{}")):
        gateway = gateway or ModelGateway([])
        with patch.object(verifier, "QUIET_SECONDS", 0.2), patch.object(verifier, "SETTLE_SECONDS", 1.0), \
                patch.object(verifier, "exchange", lambda *_: respond()):
            return verifier.measure_all([self.CASE] * cases, fixture, gateway)

    def test_a_fixture_that_cannot_be_reset_leaves_the_case_unmeasured(self):
        result = self.measure(LockedFixture())[0]
        self.assertEqual((result["oracle"], result["sql"]), ("missing", None))

    def test_reads_after_the_response_belong_to_the_request(self):
        self.assertEqual(self.measure(FakeFixture((0.1, 0.2)))[0]["sql"][0]["calls"], 3)

    def test_reads_after_the_request_has_settled_make_it_incomplete(self):
        self.assertIsNone(self.measure(FakeFixture((0.35,)))[0]["sql"])

    def test_an_application_that_never_goes_quiet_is_incomplete(self):
        result = self.measure(FakeFixture([n / 10 for n in range(1, 30)]))[0]
        self.assertEqual((result["sql"], result["model_complete"]), (None, False))

    def test_model_calls_after_the_response_belong_to_the_request(self):
        messages = [{"role": "user", "content": "x"}]
        gateway = ModelGateway([{
            "key": "f", "fingerprint": request_fingerprint("m", messages), "repeat_last": True,
            "replies": [{"status": 200, "content": "ok", "usage": None}],
        }])

        def respond():
            threading.Timer(0.1, gateway.reply, [{"model": "m", "messages": messages}]).start()
            return 200, b"{}"

        result = self.measure(gateway=gateway, respond=respond)[0]
        self.assertEqual((len(result["model"]), result["model_complete"]), (1, True))

    def test_a_silent_application_does_not_use_up_the_comparison(self):
        calls = []
        results = self.measure(cases=5, respond=lambda: calls.append(1))
        self.assertEqual(len(calls), 2)
        self.assertEqual([item["oracle"] for item in results], ["missing"] * 5)
