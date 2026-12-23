"""Serve the real control API and dashboard with synthetic data, for development and browser tests.

Usage: python tools/demo_server.py [--port 8787]

Set PROOFMERGE_TEST_ADMIN_URL to an administrator URL on a disposable PostgreSQL server. The script creates one
database, seeds it from the bundled lab, and drops it on exit. A background loop plays the runner and the worker's
maintenance sweeps, so a replay or a cancelled run finishes as it would in production. Open /demo/sign-in?as=owner,
maintainer, reader, finance or stranger. This route exists only here.
"""

import argparse
import contextlib
import hashlib
import json
import os
import sys
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.run_tests import _admin, _database_url, prepare_template  # noqa: E402

NAMES = {11: "mira-k", 12: "tomasz", 13: "reviewer-one", 14: "ledger", 15: "visitor"}
PULLS = (
    # (pull, author, regressing lab case, days ago, outcome)
    (482, "mira-k", "all", 0, "evidence"),
    (481, "tomasz", "orders-5", 0, "evidence"),
    (479, "dependabot[bot]", None, 1, "evidence"),
    (478, "mira-k", "support-duplicate", 1, "evidence"),
    (475, "ines", "orders-100", 2, "error"),
    (474, "ines", None, 3, "evidence"),
    (470, "tomasz", "orders-20", 5, "partial"),
    (466, "ines", "orders-page", 9, "expired"),
)


def _regress_only(evidence: dict, case: str | None) -> dict:
    """Keep the head's extra work in one case and make every other case match the base."""
    if case == "all":
        return evidence
    for name, measured in evidence["cases"].items():
        if name != case:
            measured["head"] = measured["base"]
    base = {(row["case"], row["metric"]): row["samples"] for row in evidence["observations"]["base"]}
    for row in evidence["observations"]["head"]:
        if row["case"] != case:
            row["samples"] = list(base[row["case"], row["metric"]])
    return evidence


class Demo:
    def __init__(self, evidence_dir: Path, origin: str) -> None:
        from fastapi.testclient import TestClient

        from evals.lab.workloads import CASES
        from services.api.app import build_control_app, build_gateway_app
        from services.common.evidence_store import FilesystemStore
        from services.worker.maintenance import Maintenance
        from tests.support import DatabaseTestCase, role_engine

        self.case = DatabaseTestCase()
        self.case.setUp()
        self.store = FilesystemStore(evidence_dir)
        self.org_id = uuid4()
        with self.case.tx() as sql:
            sql("INSERT INTO proofmerge.organizations (id, slug) VALUES (:id, 'demo')", id=self.org_id)
        self.repo = self.case.seed_repository(self.org_id, cases=CASES)
        self.other = self.case.seed_repository(self.org_id)
        token = uuid4().hex
        self.case.seed_runner(self.org_id, hashlib.sha256(token.encode()).hexdigest())
        dist = ROOT / "apps/web/dist"
        self.app = build_control_app(
            engine=role_engine("proofmerge_api"), org_id=self.org_id, public_url=origin, store=self.store,
            web_dir=dist if (dist / "index.html").is_file() else None,
        )
        self.gateway = TestClient(
            build_gateway_app(engine=role_engine("proofmerge_gateway"), org_id=self.org_id, store=self.store),
            headers={"Authorization": f"Bearer {token}"},
        )
        self.maintenance = Maintenance(role_engine("proofmerge_worker"), self.org_id, self.store)
        with self.case.tx() as sql:
            sql("UPDATE proofmerge.repositories SET full_name = 'acme/orders-api' WHERE id = :id", id=self.repo.repo_id)
            sql("UPDATE proofmerge.repositories SET full_name = 'acme/empty-service', "
                "default_workload_version_id = NULL WHERE id = :id", id=self.other.repo_id)
        self._seed_history()

    def _seed_history(self) -> None:
        for pull, author, case, days, outcome in reversed(PULLS):
            run_id, comparison_id, _ = self.case.seed_run(self.repo, pull=pull, check=True)
            self.finish(case, outcome)
            when = datetime.now(UTC) - timedelta(days=days, minutes=pull % 50)
            with self.case.tx() as sql:
                sql("UPDATE proofmerge.comparisons SET pull_author = :author WHERE id = :id", author=author,
                    id=comparison_id)
                sql("UPDATE proofmerge.runs SET created_at = :at, started_at = :at + interval '4 seconds', "
                    "finished_at = :at + interval '96 seconds' WHERE id = :id", at=when, id=run_id)
                if outcome == "expired":
                    sql("UPDATE proofmerge.artifacts SET created_at = :made, expires_at = :at WHERE run_id = :id",
                        made=when, at=when + timedelta(days=1), id=run_id)
        old, _, _ = self.case.seed_run(self.repo, pull=482)
        new = self._id_of(482)
        cancelled, _, _ = self.case.seed_run(self.repo, pull=463, check=True)
        with self.case.tx() as sql:
            sql("UPDATE proofmerge.runs SET state = 'superseded', superseded_by_run_id = :new, "
                "reason_code = 'superseded_comparison', finished_at = now(), created_at = now() - interval '2 hours' "
                "WHERE id = :old", new=new, old=old)
            sql("UPDATE proofmerge.runs SET state = 'cancelled', reason_code = 'cancelled_by_user', "
                "finished_at = now(), created_at = now() - interval '11 days' WHERE id = :id", id=cancelled)

    def _id_of(self, pull: int) -> UUID:
        return self.case.rows(
            "SELECT r.id FROM proofmerge.runs r JOIN proofmerge.comparisons c ON c.id = r.comparison_id "
            "WHERE c.org_id = :org AND c.pull_number = :pull AND r.state <> 'queued'", org=self.org_id, pull=pull,
        )[0]["id"]

    def finish(self, case: str | None, outcome: str = "evidence", delay: threading.Event | None = None) -> bool:
        """Claim the next run as the runner would and return its evidence. Says whether there was one."""
        from evals.lab.workloads import lab_evidence

        response = self.gateway.post("/v1/runner/leases")
        if response.status_code != 200:
            return False
        lease = response.json()
        call = f"/v1/runner/leases/{lease['run_id']}"
        headers = {"Authorization": f"Bearer {lease['capability']}"}
        self.gateway.post(f"{call}/heartbeat", headers=headers, json={"generation": lease["generation"]})
        if delay is not None:
            delay.wait(6)
        body: dict = {"generation": lease["generation"], "outcome": "infrastructure_error",
                      "reason_code": "guest_timeout"}
        if outcome != "error":
            evidence = _regress_only(lab_evidence(lease["comparison_digest"]), case)
            if outcome == "partial":
                evidence["observations"]["head"][0]["samples"][2] = None
            body = {"generation": lease["generation"], "outcome": "evidence", "evidence": evidence}
        response = self.gateway.post(f"{call}/complete", headers=headers, json=body)
        if response.status_code != 200:
            print(f"completion refused: {response.text}", file=sys.stderr)
        elif outcome == "error":
            with self.case.tx() as sql:
                sql("UPDATE proofmerge.runs SET state = 'failed', verdict = 'inconclusive', finished_at = now(), "
                    "reason_code = 'guest_timeout' WHERE id = :id AND state = 'queued'", id=lease["run_id"])
        return True

    def play(self, stop: threading.Event) -> None:
        while not stop.wait(2):
            with contextlib.suppress(Exception):
                self.maintenance.cancel_queued()
                self.finish("orders-20", delay=stop)

    def sign_in(self, name: str) -> str:
        from tests.support import ROLES, STRANGER

        users = {role: user for user, role in ROLES.items()} | {"stranger": STRANGER}
        token = uuid4().hex
        with self.case.tx() as sql:
            sql("INSERT INTO proofmerge.web_sessions (org_id, token_digest, github_user_id, github_login, expires_at) "
                "VALUES (:org, :digest, :user, :login, now() + interval '12 hours')", org=self.org_id,
                digest=hashlib.sha256(token.encode()).hexdigest(), user=users[name], login=NAMES[users[name]])
        return token


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    admin_url = os.environ.get("PROOFMERGE_TEST_ADMIN_URL")
    if not admin_url:
        print("Set PROOFMERGE_TEST_ADMIN_URL to a disposable PostgreSQL server", file=sys.stderr)
        return 2
    import uvicorn
    from fastapi.responses import RedirectResponse, Response

    origin = f"http://127.0.0.1:{args.port}"
    database = f"proofmerge_demo_{uuid4().hex[:8]}"
    prepare_template(admin_url, database)
    os.environ["PROOFMERGE_TEST_DATABASE_URL"] = _database_url(admin_url, database)
    stop = threading.Event()
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            demo = Demo(Path(directory) / "evidence", origin)

            def sign_in(**query: str) -> Response:
                response = RedirectResponse("/", status_code=303)
                response.set_cookie("proofmerge", demo.sign_in(query["as"]), httponly=True, samesite="lax")
                return response

            from fastapi import Request

            @demo.app.get("/demo/sign-in", include_in_schema=False)
            def _route(request: Request) -> Response:
                role = request.query_params.get("as", "owner")
                if role not in {"owner", "maintainer", "reader", "finance", "stranger"}:
                    return Response("Unknown role", 400)
                return sign_in(**{"as": role})

            @demo.app.get("/demo/ids", include_in_schema=False)
            def _ids() -> dict:
                """Let browser tests find each seeded state without guessing."""
                return {
                    "repository": str(demo.repo.repo_id), "empty_repository": str(demo.other.repo_id),
                    "runs": {
                        name: str(demo._id_of(pull)) for name, pull in (
                            ("failed", 482), ("small_failure", 481), ("clean_bot", 479), ("duplicate", 478),
                            ("errored", 475), ("clean", 474), ("partial", 470), ("expired", 466),
                            ("cancelled", 463),
                        )
                    },
                }

            print(json.dumps({"url": origin, "sign_in": f"{origin}/demo/sign-in?as=owner"}), flush=True)
            player = threading.Thread(target=demo.play, args=(stop,), daemon=True)
            player.start()
            uvicorn.run(demo.app, host="127.0.0.1", port=args.port, log_level="warning")
            stop.set()
            player.join(15)
    finally:
        stop.set()
        _admin(admin_url, f"DROP DATABASE IF EXISTS {database} WITH (FORCE)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
