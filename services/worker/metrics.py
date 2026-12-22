"""Prometheus metrics and health for the coordinator. Labels never carry identifiers."""

import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import UUID

from sqlalchemy import Engine, text

from services.common.database import organization

from .retry import IN_FLIGHT

_STATES = ("queued", "leased", "running", "analyzing", "complete", "failed", "cancelled", "superseded")
_RUN_STATES = text("SELECT state, count(*) AS total FROM proofmerge.runs WHERE org_id = :org_id GROUP BY state")
_SUMMARY = text("""
    WITH recent AS (
        SELECT verdict, EXTRACT(EPOCH FROM finished_at - created_at) AS seconds FROM proofmerge.runs
        WHERE org_id = :org_id AND state IN ('complete', 'failed') AND finished_at > now() - interval '1 day'
    ), pending AS (
        SELECT created_at, last_error_code, delivered_at FROM proofmerge.publication_outbox WHERE org_id = :org_id
    )
    SELECT
        (SELECT COALESCE(EXTRACT(EPOCH FROM now() - min(available_at)), 0) FROM proofmerge.runs
         WHERE org_id = :org_id AND state = 'queued' AND available_at <= now()) AS queue_age_seconds,
        (SELECT count(*) FROM proofmerge.runs
         WHERE org_id = :org_id AND lease_owner IS NOT NULL AND lease_expires_at <= now()) AS expired_leases,
        (SELECT COALESCE(percentile_cont(0.5) WITHIN GROUP (ORDER BY seconds), 0) FROM recent) AS verdict_p50,
        (SELECT COALESCE(percentile_cont(0.95) WITHIN GROUP (ORDER BY seconds), 0) FROM recent) AS verdict_p95,
        (SELECT COALESCE(avg((verdict = 'inconclusive')::int), 0) FROM recent) AS incomplete_fraction,
        (SELECT COALESCE(sum(byte_size), 0) FROM proofmerge.artifacts
         WHERE org_id = :org_id AND deleted_at IS NULL) AS evidence_bytes,
        (SELECT count(*) FROM pending WHERE delivered_at IS NULL) AS outbox_pending,
        (SELECT count(*) FROM pending WHERE last_error_code <> :in_flight
           AND (delivered_at IS NULL OR last_error_code LIKE 'abandoned%')) AS outbox_failed,
        (SELECT COALESCE(EXTRACT(EPOCH FROM now() - min(created_at)), 0) FROM pending
         WHERE delivered_at IS NULL) AS outbox_oldest_age_seconds,
        (SELECT count(*) FROM proofmerge.webhook_receipts
         WHERE org_id = :org_id AND processed_at IS NULL) AS receipts_pending
""")
_GAUGES = (
    ("queue_age_seconds", "queue_age_seconds", "Age of the oldest claimable run."),
    ("expired_leases", "expired_leases", "Leases past their deadline and not yet reclaimed."),
    ("incomplete_fraction", "incomplete_fraction", "Inconclusive share of runs finished in the last day."),
    ("evidence_bytes", "evidence_bytes", "Bytes of retained evidence."),
    ("outbox_pending", "outbox_pending", "Undelivered publication intents."),
    ("outbox_failed", "outbox_failed", "Publication intents that are retrying or abandoned."),
    ("outbox_oldest_age_seconds", "outbox_oldest_age_seconds", "Age of the oldest undelivered intent."),
    ("receipts_pending", "receipts_pending", "Webhook receipts not yet processed."),
)


def render(engine: Engine, org_id: UUID) -> str:
    with organization(engine, org_id) as connection:
        states = {row.state: row.total for row in connection.execute(_RUN_STATES, {"org_id": org_id})}
        values = connection.execute(_SUMMARY, {"org_id": org_id, "in_flight": IN_FLIGHT}).mappings().one()
    lines = ["# HELP proofmerge_runs Runs by state.", "# TYPE proofmerge_runs gauge"]
    lines += [f'proofmerge_runs{{state="{state}"}} {states.get(state, 0)}' for state in _STATES]
    for name, column, description in _GAUGES:
        lines += [
            f"# HELP proofmerge_{name} {description}",
            f"# TYPE proofmerge_{name} gauge",
            f"proofmerge_{name} {float(values[column])}",
        ]
    lines += [
        "# HELP proofmerge_time_to_verdict_seconds Creation to verdict for runs finished in the last day.",
        "# TYPE proofmerge_time_to_verdict_seconds gauge",
        f'proofmerge_time_to_verdict_seconds{{quantile="0.5"}} {float(values["verdict_p50"])}',
        f'proofmerge_time_to_verdict_seconds{{quantile="0.95"}} {float(values["verdict_p95"])}',
    ]
    return "\n".join(lines) + "\n"


class Heartbeat:
    """Records main-loop progress so a stuck loop shows up as unhealthy."""

    def __init__(self, stall_seconds: float = 180, clock: Callable[[], float] = time.monotonic) -> None:
        self._stall = stall_seconds
        self._clock = clock
        self._last = clock()

    def beat(self) -> None:
        self._last = self._clock()

    def healthy(self) -> bool:
        return self._clock() - self._last < self._stall


def serve(address: str, metrics: Callable[[], str], heartbeat: Heartbeat) -> ThreadingHTTPServer:
    """Start the metrics server on a background thread. The caller shuts it down."""
    host, _, port = address.rpartition(":")

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def do_GET(self) -> None:
            if self.path == "/healthz":
                healthy = heartbeat.healthy()
                self._reply(200 if healthy else 503, "ok\n" if healthy else "stalled\n")
            elif self.path == "/metrics":
                try:
                    body = metrics()
                except Exception:
                    self._reply(503, "metrics unavailable\n")
                    return
                self._reply(200, body)
            else:
                self._reply(404, "not found\n")

        def _reply(self, status: int, body: str) -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer((host.strip("[]"), int(port)), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
