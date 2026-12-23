"""Measure hosted read latency against 10,000 runs with 20 concurrent readers.

Usage: python tools/drills/load.py --output report.json

The target is p95 below 500 ms on every route. The server, the database and the
load generator share this one machine, so the numbers describe it and nothing else.
"""

import argparse
import http.client
import json
import os
import random
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import IO
from urllib.parse import quote

import common
from sqlalchemy import Engine, create_engine, text

from evals.lab.workloads import lab_descriptor, lab_evidence
from packages.core.canonical import canonical_json, digest
from packages.core.evidence import evaluate, parse_evidence
from packages.core.policy import DEFAULT_POLICY
from packages.core.workload import parse_descriptor
from services.api.auth import create_session
from services.api.pagination import encode_cursor
from services.common.database import organization
from services.common.evidence_store import FilesystemStore

TARGET_P95_MS = 500
CASES = ("orders-20", "support-duplicate")

# md5 gives deterministic UUIDs, so comparisons and runs can be joined without round trips.
_COMPARISONS = text("""
    INSERT INTO proofmerge.comparisons (org_id, repo_id, id, policy_version_id, workload_version_id, pull_number,
                                        pull_author, base_sha, head_sha, mode, digest, manifest, created_at)
    SELECT :org_id, :repo_id, md5('c' || n)::uuid, repo.approved_policy_version_id, repo.default_workload_version_id,
           1 + n % 800, 'author-' || (n % 30),
           encode(sha256(convert_to('b' || n, 'UTF8')), 'hex'), encode(sha256(convert_to('h' || n, 'UTF8')), 'hex'),
           'merge_base', encode(sha256(convert_to('d' || n, 'UTF8')), 'hex'),
           jsonb_build_object('schema', 1, 'seed', n), now() - (:total - n) * interval '12 minutes'
    FROM generate_series(1, :comparisons) AS n
    JOIN proofmerge.repositories AS repo ON repo.org_id = :org_id AND repo.id = :repo_id
""")
_CHECKS = text("""
    INSERT INTO proofmerge.check_runs (org_id, repo_id, comparison_id)
    SELECT org_id, repo_id, id FROM proofmerge.comparisons WHERE org_id = :org_id
""")
# The last runs are second attempts of the first comparisons. Verdicts repeat every 20 runs.
_RUNS = text("""
    WITH seed AS (
        SELECT n, (CASE WHEN n > :comparisons THEN n - :comparisons ELSE n END) AS c,
               now() - (:total - n) * interval '12 minutes' AS created,
               CASE WHEN n % 20 = 19 THEN 'failed' WHEN n % 20 = 18 THEN 'cancelled' ELSE 'complete' END AS state,
               CASE WHEN n % 20 = 19 THEN 'inconclusive' WHEN n % 20 = 18 THEN NULL
                    WHEN n % 20 < 5 THEN 'fail' WHEN n % 20 = 5 THEN 'inconclusive' ELSE 'pass' END AS verdict,
               CAST(:reports AS jsonb) -> (n % 2) AS report
        FROM generate_series(1, :total) AS n
    )
    INSERT INTO proofmerge.runs (org_id, repo_id, id, comparison_id, attempt, parent_run_id, state, verdict,
                                 reason_code, coverage, measurements, missingness, usage, created_at, started_at,
                                 finished_at)
    SELECT :org_id, :repo_id, md5('r' || n)::uuid, md5('c' || c)::uuid, CASE WHEN n > :comparisons THEN 2 ELSE 1 END,
           CASE WHEN n > :comparisons THEN md5('r' || c)::uuid END, state, verdict,
           CASE WHEN state = 'failed' THEN 'runner_error' WHEN state = 'cancelled' THEN 'cancel_requested'
                WHEN verdict = 'fail' THEN 'budget_exceeded' WHEN verdict = 'inconclusive' THEN 'evidence_incomplete'
           END,
           CASE WHEN state = 'complete' THEN report -> 'coverage' END,
           CASE WHEN state = 'complete' THEN report -> 'measurements' END,
           CASE WHEN state = 'complete' THEN report -> 'missingness' END,
           CASE WHEN state = 'complete' THEN report -> 'usage' END,
           created, created + interval '2 seconds', created + interval '40 seconds'
    FROM seed
""")
_FINDINGS = text("""
    INSERT INTO proofmerge.findings (org_id, repo_id, run_id, finding_key, metric, evidence)
    SELECT :org_id, :repo_id, md5('r' || n)::uuid, finding ->> 'key', finding ->> 'metric', finding
    FROM generate_series(1, :total) AS n
    CROSS JOIN LATERAL jsonb_array_elements(CAST(:reports AS jsonb) -> (n % 2) -> 'findings') AS finding
    WHERE n % 20 < 5
""")
_ARTIFACT = text("""
    INSERT INTO proofmerge.artifacts
        (org_id, repo_id, run_id, artifact_key, object_key, content_digest, byte_size, expires_at)
    VALUES (:org_id, :repo_id, :run_id, :artifact_key, :object_key, :content_digest, :byte_size,
            now() + interval '14 days')
""")


def seed(owner: Engine, store: FilesystemStore, total: int, artifacts: int) -> dict:
    """Seed one repository, which is the worst case for every repository route."""
    org_id, repo_id = common.provision(owner)
    documents = [lab_evidence("0" * 64, case) for case in CASES]
    reports = [
        evaluate(parse_evidence(document), DEFAULT_POLICY, parse_descriptor(lab_descriptor((case,))))
        for case, document in zip(CASES, documents, strict=True)
    ]
    assert all(report["findings"] for report in reports)
    values = {
        "org_id": org_id, "repo_id": repo_id, "total": total, "comparisons": total - total // 10,
        "reports": json.dumps(reports),
    }
    with organization(owner, org_id) as connection:
        for statement in (_COMPARISONS, _CHECKS, _RUNS, _FINDINGS):
            connection.execute(statement, values)
        # The newest runs that failed their budget get stored evidence, so finding detail reads a real object.
        chosen = connection.execute(text("""
            SELECT r.id, c.digest, n FROM generate_series(1, :total) AS n
            JOIN proofmerge.runs AS r ON r.org_id = :org_id AND r.id = md5('r' || n)::uuid
            JOIN proofmerge.comparisons AS c ON (c.org_id, c.repo_id, c.id) = (r.org_id, r.repo_id, r.comparison_id)
            WHERE n % 20 < 5 ORDER BY n DESC LIMIT :artifacts
        """), {**values, "artifacts": artifacts}).all()
        rows, targets = [], []
        for run_id, comparison_digest, n in chosen:
            document = {**documents[n % 2], "comparison_digest": comparison_digest}
            data, content = canonical_json(document), digest(document)
            key = f"{org_id}/{repo_id}/{run_id}/evidence-{content[:32]}.json"
            store.put(key, data)
            rows.append({"org_id": org_id, "repo_id": repo_id, "run_id": run_id,
                         "artifact_key": key.rsplit("/", 1)[1], "object_key": key, "content_digest": content,
                         "byte_size": len(data)})
            targets.append((str(run_id), reports[n % 2]["findings"][0]["key"]))
        connection.execute(_ARTIFACT, rows)
        session = create_session(connection, {"org_id": org_id, "user_id": 5, "login": "drill"})
        connection.execute(text(
            "INSERT INTO proofmerge.repository_members (org_id, repo_id, github_user_id, role, verified_at) "
            "VALUES (:org_id, :repo_id, 5, 'owner', now())"), values)
        ordered = connection.execute(text(
            "SELECT id, created_at, state FROM proofmerge.runs WHERE org_id = :org_id "
            "ORDER BY created_at DESC, id DESC"), values).all()
    return {
        "org_id": org_id, "repo_id": repo_id, "session": session, "findings": targets,
        "runs": [str(row.id) for row in ordered],
        "cursor": encode_cursor(ordered[total * 8 // 10].created_at, ordered[total * 8 // 10].id),
    }


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def get(connection: http.client.HTTPConnection, path: str, headers: dict) -> tuple[int, str | None, int]:
    connection.request("GET", path, headers=headers)
    response = connection.getresponse()
    body = response.read()
    return response.status, response.getheader("ETag"), len(body)


def routes(data: dict, port: int, headers: dict) -> dict:
    """Each route returns (path, extra headers, expected status) for one request."""
    repo = f"/v1/repos/{data['repo_id']}"
    probe = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    tagged = []
    for run_id in data["runs"][100:120]:
        status, tag, _ = get(probe, f"/v1/runs/{run_id}", headers)
        assert status == 200 and tag, status
        tagged.append((f"/v1/runs/{run_id}", tag))
    probe.close()

    def poll(rng):
        path, tag = rng.choice(tagged)
        return path, {"If-None-Match": tag}, 304

    def finding(rng):
        run_id, key = rng.choice(data["findings"])
        return f"/v1/runs/{run_id}/findings/{quote(key, safe='')}", {}, 200

    return {
        "runs_first_page": lambda rng: (f"{repo}/runs", {}, 200),
        "runs_deep_cursor": lambda rng: (f"{repo}/runs?cursor={data['cursor']}", {}, 200),
        "runs_filtered": lambda rng: (f"{repo}/runs?state=complete&verdict=fail", {}, 200),
        "runs_one_pull": lambda rng: (f"{repo}/runs?pull={rng.randint(1, 800)}", {}, 200),
        "run_detail": lambda rng: (f"/v1/runs/{rng.choice(data['runs'])}", {}, 200),
        "finding_detail": finding,
        "cost_30d": lambda rng: (f"{repo}/cost", {}, 200),
        "cost_90d": lambda rng: (f"{repo}/cost?days=90", {}, 200),
        "poll_unchanged": poll,
    }


def drive(catalogue: dict, port: int, headers: dict, readers: int, seconds: float) -> tuple[dict, list, float]:
    timings: dict[str, list[float]] = defaultdict(list)
    errors: list[tuple[str, str]] = []
    names = list(catalogue)
    started = time.monotonic()
    deadline = started + seconds

    def reader(index: int) -> None:
        rng = random.Random(index)  # noqa: S311 - picks which rows to read
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        turn = index
        while time.monotonic() < deadline:
            name = names[turn % len(names)]
            turn += 1
            path, extra, expected = catalogue[name](rng)
            began = time.perf_counter()
            try:
                status, _, _ = get(connection, path, {**headers, **extra})
            except (OSError, http.client.HTTPException) as error:
                errors.append((name, type(error).__name__))
                connection.close()
                continue
            timings[name].append((time.perf_counter() - began) * 1000)
            if status != expected:
                errors.append((name, f"status {status}"))
        connection.close()

    threads = [threading.Thread(target=reader, args=(index,)) for index in range(readers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return timings, errors, time.monotonic() - started


def percentile(ordered: list[float], fraction: float) -> float:
    return round(ordered[min(len(ordered) - 1, int(fraction * len(ordered)))], 1)


def measure(options: argparse.Namespace) -> dict:
    with common.disposable_database(common.server_url()) as (_, url), tempfile.TemporaryDirectory() as scratch:
        owner = create_engine(url)
        store = FilesystemStore(Path(scratch) / "evidence")
        try:
            began = time.monotonic()
            data = seed(owner, store, options.runs, options.artifacts)
            with owner.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                connection.exec_driver_sql("ANALYZE")
            seed_seconds = time.monotonic() - began
            facts = common.machine_facts(owner)
        finally:
            owner.dispose()
        port = free_port()
        environment = {
            **os.environ, "PROOFMERGE_API_DATABASE_URL": url, "PROOFMERGE_ORG_ID": str(data["org_id"]),
            "PROOFMERGE_PUBLIC_URL": f"http://127.0.0.1:{port}",
            "PROOFMERGE_EVIDENCE_DIR": str(Path(scratch) / "evidence"),
        }
        # An anonymous file: on Windows the server process may release its handle a moment after it is stopped.
        with tempfile.TemporaryFile() as log:
            server = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "tools.drills.common:create_app", "--factory", "--host", "127.0.0.1",
                 "--port", str(port), "--no-access-log"],
                cwd=common.ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT,
            )
            try:
                wait_until_ready(server, port, log)
                headers = {"Cookie": f"proofmerge={data['session']}"}
                catalogue = routes(data, port, headers)
                timings, errors, elapsed = drive(catalogue, port, headers, options.readers, options.seconds)
            finally:
                server.terminate()
                server.wait(timeout=15)
    table = {}
    for name in catalogue:
        ordered = sorted(timings[name])
        table[name] = {
            "count": len(ordered), "errors": sum(route == name for route, _ in errors),
            **({f"p{p}_ms": percentile(ordered, p / 100) for p in (50, 95, 99)} if ordered else {}),
        }
    met = not errors and all(row["count"] and row["p95_ms"] < TARGET_P95_MS for row in table.values())
    return {
        "scope": "One developer machine running the database, one API process and the load generator together. "
                 "Not evidence about a hosted deployment.",
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "target_p95_ms": TARGET_P95_MS, "target_met": met, "runs_seeded": options.runs,
        "artifacts_seeded": options.artifacts, "concurrent_readers": options.readers,
        "duration_seconds": round(elapsed, 1), "seed_seconds": round(seed_seconds, 1),
        "requests": sum(row["count"] for row in table.values()), "errors": len(errors),
        "error_samples": sorted({f"{name}: {what}" for name, what in errors})[:10],
        "routes": table, "machine": facts,
        "versions": {name: version(name) for name in ("fastapi", "uvicorn", "SQLAlchemy", "pydantic",
                                                       "psycopg2-binary")},
    }


def wait_until_ready(server: subprocess.Popen, port: int, log: IO[bytes]) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and server.poll() is None:
        try:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            if get(connection, "/readyz", {})[0] == 200:
                connection.close()
                return
        except (OSError, http.client.HTTPException):
            time.sleep(0.2)
    log.seek(0)
    raise RuntimeError(f"The API did not start: {log.read()[-2000:].decode('utf-8', 'replace')}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--runs", type=int, default=10_000)
    parser.add_argument("--artifacts", type=int, default=300)
    parser.add_argument("--readers", type=int, default=20)
    parser.add_argument("--seconds", type=float, default=30)
    options = parser.parse_args(argv)
    result = measure(options)
    options.output.write_text(json.dumps(result, indent=2) + "\n", "utf-8")
    print(f"{'route':<18}{'count':>7}{'errors':>7}{'p50 ms':>9}{'p95 ms':>9}{'p99 ms':>9}")
    for name, row in result["routes"].items():
        print(f"{name:<18}{row['count']:>7}{row['errors']:>7}"
              f"{row.get('p50_ms', '-'):>9}{row.get('p95_ms', '-'):>9}{row.get('p99_ms', '-'):>9}")
    print(f"{result['requests']} requests, {result['errors']} errors, seeded in {result['seed_seconds']}s")
    print(f"Target p95 < {TARGET_P95_MS} ms: {'met' if result['target_met'] else 'MISSED'}")
    print(result["scope"])
    return 0 if result["target_met"] else 1


if __name__ == "__main__":
    sys.exit(main())
