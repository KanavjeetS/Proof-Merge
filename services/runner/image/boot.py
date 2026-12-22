"""Untrusted-side entry point. Receives source on stdin, then serves the application.

Everything in this process is under the candidate's control after import, so
nothing it reports is authoritative. The control route exists only for SQLite,
whose statements cannot be observed from outside, and is marked supplemental.
"""

import importlib
import io
import json
import os
import re
import sqlite3
import struct
import sys
import tarfile
from collections import Counter

SOURCE_ROOT = "/srv/app"
SQLITE_PATH = "/srv/data/app.db"
CONTROL_PATH = "/__proofmerge__/sqlite"


def receive_source() -> None:
    size = struct.unpack(">Q", sys.stdin.buffer.read(8))[0]
    archive = sys.stdin.buffer.read(size)
    os.makedirs(SOURCE_ROOT)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as bundle:
        bundle.extractall(SOURCE_ROOT, filter="data")
    os.close(0)
    os.open(os.devnull, os.O_RDONLY)


class StatementLog:
    """Count SQLite statements through the interpreter's own connection audit event."""

    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self.enabled = False

    def install(self) -> None:
        def audit(event: str, arguments: tuple) -> None:
            if event == "sqlite3.connect/handle" and self.enabled:
                arguments[0].set_trace_callback(self.record)

        sys.addaudithook(audit)

    def record(self, statement: str) -> None:
        if self.enabled:
            self.counts[statement] += 1

    def reset(self, fixture: str) -> None:
        self.enabled = False
        os.makedirs(os.path.dirname(SQLITE_PATH), exist_ok=True)
        with sqlite3.connect(SQLITE_PATH) as database:
            database.execute("PRAGMA foreign_keys = OFF")
            for kind, name in database.execute(
                "SELECT type, name FROM sqlite_master WHERE type IN ('view', 'table') AND name NOT LIKE 'sqlite_%'"
            ).fetchall():
                quoted = name.replace('"', '""')
                database.execute(f'DROP {kind} IF EXISTS "{quoted}"')
            database.executescript(fixture)
        database.close()
        self.counts.clear()
        self.enabled = True


def control(application, log: StatementLog):
    """Wrap the ASGI application with the token-guarded SQLite control route."""
    token = os.environ.pop("PROOFMERGE_CONTROL_TOKEN")

    async def wrapped(scope, receive, send):
        if scope["type"] != "http" or scope["path"] != CONTROL_PATH:
            await application(scope, receive, send)
            return
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        headers = dict(scope["headers"])
        status = 403
        payload: object = {}
        if headers.get(b"x-proofmerge-token", b"").decode() == token:
            status = 200
            if scope["method"] == "POST":
                log.reset(body.decode("utf-8"))
            else:
                payload = [[statement, calls] for statement, calls in dict(log.counts).items()]
        data = json.dumps(payload).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]})
        await send({"type": "http.response.body", "body": data})

    return wrapped


def main() -> None:
    receive_source()
    target = os.environ.pop("PROOFMERGE_APP")
    if not re.fullmatch(r"[\w.]+:\w+", target):
        sys.exit("Invalid application target")
    log = StatementLog() if "PROOFMERGE_CONTROL_TOKEN" in os.environ else None
    if log:
        log.install()
        log.reset("")
    sys.path.insert(0, SOURCE_ROOT)
    os.chdir(SOURCE_ROOT)
    module, attribute = target.split(":")
    application = getattr(importlib.import_module(module), attribute)

    import uvicorn

    uvicorn.run(control(application, log) if log else application, host="0.0.0.0", port=8080,  # noqa: S104
                log_level="error", access_log=False, server_header=False)


if __name__ == "__main__":
    main()
