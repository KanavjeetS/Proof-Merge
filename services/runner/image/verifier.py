"""Trusted in-network verifier for one arm of one pair.

Reads a job from stdin, prepares the fixture database, serves scripted model
replies, sends each request, checks the response and reports what it observed.
It prints one JSON line when ready and one JSON line with the results.
"""

import http.client
import json
import socket
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar, Protocol

from packages.adapters.model import BILLING, classify_attempt
from packages.adapters.sql import UnknownStatement, fingerprint, normalize, operation_label, read_query
from packages.core.canonical import canonical_json
from packages.core.workload import request_fingerprint

MAX_BODY = 1_048_576
APP = ("app", 8080)
GATEWAY_PORT = 8081
CONTROL_PATH = "/__proofmerge__/sqlite"
TIMEOUT_REPLY_SECONDS = 1.0
MAX_ATTEMPTS = 400
MAX_STATEMENTS = 400
# Work can continue after the response, for example in a background task. A request is over when nothing new has
# happened for the quiet period.
QUIET_SECONDS = 1.0
SETTLE_SECONDS = 10.0
MAX_UNANSWERED = 2
CONTAINER_SECONDS = 90.0
Statements = list[tuple[str, int, bool]]
# SQLAlchemy sends these once per new connection. They describe the driver, not the workload.
DRIVER_PROBES = {
    "select pg_catalog.version()", "select current_schema()",
    "select typname as name, oid, typarray as array_oid, oid::regtype::text as regtype, typdelim as delimiter "
    "from pg_type t where t.oid = to_regtype(?) order by t.oid",
}


class ModelGateway:
    """Serve scripted chat completions and record every attempt, matched or not."""

    def __init__(self, fixtures: list[dict]) -> None:
        self._fixtures = {item["fingerprint"]: item for item in fixtures}
        self._lock = threading.Lock()
        self._active = False
        self._late = False
        self._replying = 0
        self.start()

    def start(self) -> None:
        with self._lock:
            self._ordinals: dict[str, int] = {}
            self._outcomes: dict[str, str] = {}
            self._attempts: list[dict] = []
            self._active = True
            self._late = False

    def activity(self) -> tuple[int, int]:
        """Return the attempts so far and the replies still being written."""
        with self._lock:
            return len(self._attempts), self._replying

    def replying(self, change: int) -> None:
        with self._lock:
            self._replying += change

    def finish(self) -> tuple[list[dict], bool]:
        """Return the attempts and whether the record is complete."""
        with self._lock:
            self._active = False
            broken = len(self._attempts) > MAX_ATTEMPTS or any(
                item["outcome"] in {"fixture_missing", "unsupported"} for item in self._attempts
            )
            return self._attempts[:MAX_ATTEMPTS], not broken

    def saw_late_attempt(self) -> bool:
        with self._lock:
            return self._late

    def reply(self, request: object) -> tuple[int | None, dict]:
        with self._lock:
            if not self._active:
                self._late = True
                return 409, {"error": {"message": "No measured request is active"}}
            fields = request if isinstance(request, dict) else {}
            model = fields.get("model")
            if not isinstance(model, str) or not model.isprintable() or not model.strip() or len(model) > 256:
                model = "unknown"
            if fields.get("stream") or "messages" not in fields:
                return self._record("unmatched", model, "unsupported", None, 400)
            identity = request_fingerprint(fields.get("model"), fields["messages"])
            fixture = self._fixtures.get(identity)
            if fixture is None:
                return self._record("unmatched", model, "fixture_missing", None, 424)
            number = self._ordinals.get(fixture["key"], 0) + 1
            replies = fixture["replies"]
            if number > len(replies) and not fixture["repeat_last"]:
                return self._record(fixture["key"], model, "fixture_missing", None, 424)
            reply = replies[min(number, len(replies)) - 1]
            outcome = {200: "success", 429: "rate_limited", 500: "server_error", None: "timeout"}[reply["status"]]
            return self._record(fixture["key"], model, outcome, reply, reply["status"])

    def _record(
        self, operation: str, model: str, outcome: str, reply: dict | None, status: int | None
    ) -> tuple[int | None, dict]:
        number = self._ordinals.get(operation, 0) + 1
        self._ordinals[operation] = number
        self._attempts.append({
            "operation": operation, "number": number, "outcome": outcome,
            "reason": classify_attempt(number, self._outcomes.get(operation)), "model": model,
            "usage": reply["usage"] if reply else None, "billing": BILLING.get(outcome, "unknown"),
        })
        self._outcomes[operation] = outcome
        if outcome != "success" or reply is None:
            return status, {"error": {"message": f"Fixture reply: {outcome}", "type": outcome, "code": outcome}}
        return 200, completion(model, number, reply)


def completion(model: str, number: int, reply: dict) -> dict:
    """Shape a scripted reply as an OpenAI chat completion with inclusive input tokens."""
    body: dict = {
        "id": f"chatcmpl-fixture-{number}", "object": "chat.completion", "created": 0, "model": model,
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": reply["content"]}}],
    }
    usage = reply["usage"]
    if usage and usage["input_tokens"] is not None and usage["output_tokens"] is not None:
        body["usage"] = {
            "prompt_tokens": usage["input_tokens"], "completion_tokens": usage["output_tokens"],
            "total_tokens": usage["input_tokens"] + usage["output_tokens"],
            "prompt_tokens_details": {"cached_tokens": usage["cached_read_tokens"] or 0},
            "completion_tokens_details": {"reasoning_tokens": usage["reasoning_tokens"] or 0},
        }
    return body


def serve_gateway(gateway: ModelGateway) -> None:
    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            length = self.headers.get("Content-Length", "")
            if self.path != "/v1/chat/completions" or not length.isdigit() or int(length) > MAX_BODY:
                gateway.reply({"model": "unknown"})
                self.send_error(404)
                return
            try:
                request = json.loads(self.rfile.read(int(length)))
            except (ValueError, RecursionError):
                request = None
            gateway.replying(1)
            try:
                self.answer(*gateway.reply(request))
            finally:
                gateway.replying(-1)

        def answer(self, status: int | None, body: dict) -> None:
            if status is None:
                # A timeout leaves billing unknown: the client never learns what the provider did.
                time.sleep(TIMEOUT_REPLY_SECONDS)
                self.close_connection = True
                return
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("0.0.0.0", GATEWAY_PORT), Handler)  # noqa: S104 - isolated network
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()


class Fixture(Protocol):
    source: ClassVar[dict[str, str]]

    def reset(self) -> bool: ...
    def read(self) -> Statements | None: ...


class PostgresFixture:
    """Reset the application's schema and read statement counts from the server itself."""

    source: ClassVar = {"source": "pg_stat_statements", "version": "1", "completeness": "authoritative"}

    def __init__(self, job: dict) -> None:
        import psycopg

        self._sql = job["fixture"]
        self._app_password = job["app_password"]
        deadline = time.monotonic() + 120
        while True:
            try:
                self._admin = psycopg.connect(
                    host="db", dbname="app", user="postgres", password=job["admin_password"],
                    connect_timeout=2, autocommit=True,
                    # The candidate owns `public`, so nothing there may resolve in an administrator's query.
                    options="-c search_path=pg_catalog -c statement_timeout=30000 -c lock_timeout=5000",
                )
                break
            except psycopg.OperationalError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.2)
        role = psycopg.sql.SQL("CREATE ROLE app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}")
        self._admin.execute(role.format(psycopg.sql.Literal(job["app_password"])))
        # The application role gets no access to this schema, so it can neither read nor reset the counters.
        self._admin.execute("CREATE SCHEMA telemetry; CREATE EXTENSION pg_stat_statements SCHEMA telemetry")
        self._admin.execute("REVOKE ALL ON DATABASE app FROM PUBLIC; GRANT CONNECT ON DATABASE app TO app")

    def reset(self) -> bool:
        """Load a fresh fixture. Return False when the application still holds a lock on the old one."""
        import psycopg

        try:
            self._admin.execute("DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public AUTHORIZATION app")
        except psycopg.errors.LockNotAvailable:
            return False
        # A separate login keeps code that the candidate planted in its own schema away from administrator rights.
        with psycopg.connect(
            host="db", dbname="app", user="app", password=self._app_password, connect_timeout=5, autocommit=True,
            options="-c statement_timeout=30000 -c lock_timeout=5000",
        ) as application:
            application.execute(self._sql)
        self._admin.execute("ANALYZE")
        self._admin.execute("SELECT telemetry.pg_stat_statements_reset()")
        return True

    def read(self) -> Statements | None:
        """Return the statements since the last reset, or None when they cannot all be known.

        A call is recorded when its execution ends, which never happens if the connection closes first. The plan is
        recorded at the start, so the larger number is right. Only a statement without parameters can reuse a plan, so
        a connection that stays inside a transaction leaves the count unknown.
        """
        deadline = time.monotonic() + 2
        while self._admin.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE usename = 'app' AND state IS DISTINCT FROM 'idle'"
        ).fetchone()[0]:
            if time.monotonic() > deadline:
                return None
            time.sleep(0.02)
        if self._admin.execute("SELECT dealloc FROM telemetry.pg_stat_statements_info").fetchone()[0]:
            return None
        return self._admin.execute(
            "SELECT s.query, GREATEST(s.calls, s.plans), s.toplevel FROM telemetry.pg_stat_statements AS s "
            "JOIN pg_roles AS r ON r.oid = s.userid WHERE r.rolname = 'app' "
            # Expressions inside functions are planned but never executed as statements.
            "AND (s.toplevel OR s.calls > 0 OR s.query ~* '\\m(select|table|values|from)\\M') "
            "ORDER BY s.toplevel, s.queryid"
        ).fetchall()


class SqliteFixture:
    """Drive the in-process counter. The application could tamper with it, so it is supplemental."""

    source: ClassVar = {"source": "sqlite.in_process", "version": "1", "completeness": "supplemental"}

    def __init__(self, job: dict) -> None:
        self._sql = job["fixture"]
        self._headers = {"X-ProofMerge-Token": job["control_token"]}

    def reset(self) -> bool:
        response = exchange("POST", CONTROL_PATH, self._sql.encode(), self._headers, 30)
        if response is None or response[0] != 200:
            raise RuntimeError("The SQLite fixture could not be loaded")
        return True

    def read(self) -> Statements | None:
        response = exchange("GET", CONTROL_PATH, None, self._headers, 10)
        if response is None or response[0] != 200:
            return None
        try:
            return [(str(statement), int(calls), True) for statement, calls in json.loads(response[1])]
        except (TypeError, ValueError):
            return None


def exchange(
    method: str, path: str, body: bytes | None, headers: dict[str, str], timeout: float
) -> tuple[int, bytes] | None:
    """Send one bounded request. None means no complete response was observed."""
    client = http.client.HTTPConnection(*APP, timeout=timeout)
    try:
        client.request(method, path, body=body, headers=headers)
        response = client.getresponse()
        data = response.read(MAX_BODY + 1)
        return (response.status, data) if len(data) <= MAX_BODY else None
    except (OSError, http.client.HTTPException):
        return None
    finally:
        client.close()


def wait_for_container(seconds: float) -> None:
    """Wait until the application's container exists, so that a slow host does not use up its startup time."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            socket.getaddrinfo(*APP)
            return
        except socket.gaierror:
            time.sleep(0.2)


def wait_for_app(path: str, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if exchange("GET", path, None, {}, 5) is not None:
            return True
        time.sleep(0.1)
    return False


def same_shape(expected: object, actual: object) -> bool:
    if type(expected) is not type(actual):
        return False
    if isinstance(expected, dict) and isinstance(actual, dict):
        return expected.keys() == actual.keys() and all(same_shape(expected[k], actual[k]) for k in expected)
    if isinstance(expected, list) and isinstance(actual, list) and expected:
        return all(same_shape(expected[0], item) for item in actual)
    return True


def judge(case: dict, response: tuple[int, bytes] | None) -> str:
    if response is None:
        return "missing"
    status, data = response
    if status != case["status"]:
        return "status"
    try:
        body = json.loads(data) if data else None
        if canonical_json(body) == canonical_json(case["expected"]):
            return "ok"
    except (ValueError, RecursionError):
        return "schema"
    return "invariants" if same_shape(case["expected"], body) else "schema"


def summarize_statements(rows: Statements | None) -> list[dict] | None:
    """Reduce statements to fingerprints and labels before anything leaves the guest network.

    None means that the reads cannot be counted, which makes the measurement incomplete.
    """
    if rows is None:
        return None
    grouped: dict[str, dict] = {}
    for statement, calls, toplevel in rows:
        try:
            text = read_query(normalize(statement), nested=not toplevel)
        except UnknownStatement:
            return None
        if text is None or text in DRIVER_PROBES:
            continue
        key = fingerprint(text)
        row = grouped.setdefault(key, {"fingerprint": key, "operation": operation_label(text), "calls": 0})
        row["calls"] += calls
    return [grouped[key] for key in sorted(grouped)] if len(grouped) <= MAX_STATEMENTS else None


def settle(fixture: Fixture | None, gateway: ModelGateway) -> tuple[Statements | None, bool]:
    """Wait for the request's work to end. Return its statements and whether it ended in time."""
    deadline = time.monotonic() + SETTLE_SECONDS
    seen: tuple | None = None
    since = time.monotonic()
    while time.monotonic() < deadline:
        statements = fixture.read() if fixture else []
        attempts, replying = gateway.activity()
        if (statements, attempts) != seen or replying:
            seen, since = (statements, attempts), time.monotonic()
        elif time.monotonic() - since >= QUIET_SECONDS:
            return statements, True
        time.sleep(0.05)
    return None, False


class Measured:
    """One request's result on a fresh fixture, open to correction until the next request starts."""

    def __init__(self, case: dict, fixture: Fixture | None, gateway: ModelGateway) -> None:
        self._fixture = fixture
        self._gateway = gateway
        gateway.start()
        body = None if case["body"] is None else json.dumps(case["body"]).encode()
        headers = {"Accept": "application/json", **({"Content-Type": "application/json"} if body else {})}
        started = time.monotonic()
        response = exchange(case["method"], case["path"], body, headers, case["timeout"])
        duration = round((time.monotonic() - started) * 1000)
        self._statements, settled = settle(fixture, gateway)
        attempts, complete = gateway.finish()
        self.answered = response is not None
        self.result = {
            "case": case["key"], "http_status": response[0] if response else None, "oracle": judge(case, response),
            "sql": summarize_statements(self._statements), "model": attempts, "model_complete": complete and settled,
            "duration_ms": duration,
        }

    def close(self) -> dict:
        """Mark a count as incomplete when its request was still working after it had settled."""
        if self._gateway.saw_late_attempt():
            self.result["model_complete"] = False
        if self._fixture and self._fixture.read() != self._statements:
            self.result["sql"] = None
        return self.result


def unanswered(case: dict) -> dict:
    return {"case": case["key"], "http_status": None, "oracle": "missing", "sql": None, "model": [],
            "model_complete": False, "duration_ms": None}


def measure_all(cases: list[dict], fixture: Fixture | None, gateway: ModelGateway) -> list[dict]:
    results: list[dict] = []
    failures = 0
    for case in cases:
        # An application that stopped answering would use up the time of the whole comparison.
        if failures >= MAX_UNANSWERED or (fixture and not fixture.reset()):
            results.append(unanswered(case))
            continue
        measured = Measured(case, fixture, gateway)
        failures += not measured.answered
        if case is cases[-1]:
            time.sleep(QUIET_SECONDS)
        results.append(measured.close())
    return results


def emit(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def main() -> None:
    job = json.loads(sys.stdin.readline())
    started = time.monotonic()
    gateway = ModelGateway(job["model_fixtures"])
    serve_gateway(gateway)
    kinds: dict[str, Callable[[dict], Fixture]] = {"postgresql": PostgresFixture, "sqlite": SqliteFixture}
    fixture: Fixture | None = kinds[job["database"]](job) if job["database"] in kinds else None
    if isinstance(fixture, PostgresFixture):
        fixture.reset()
    emit({"event": "ready", "fixture_ms": round((time.monotonic() - started) * 1000)})

    wait_for_container(CONTAINER_SECONDS)
    if not wait_for_app(job["warmup"], job["startup_timeout"]):
        emit({"event": "result", "failure": "app_unavailable", "cases": []})
        return
    startup = round((time.monotonic() - started) * 1000)
    results = measure_all(job["cases"], fixture, gateway)
    emit({"event": "result", "failure": None, "startup_ms": startup, "cases": results,
          "sql_source": fixture.source if fixture else None})


if __name__ == "__main__":
    main()
