"""Back up, destroy and restore a disposable database, then replay the deletions made after the backup.

Usage: python tools/drills/restore.py [--container proofmerge-dev-db] [--output report.json]

pg_dump and pg_restore run from PATH, or inside the PostgreSQL container when they
are not installed. Roles belong to the server, so a restore onto a new server needs
infra/migrations/bootstrap.sql to have created them first.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4

import common
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, make_url, text
from sqlalchemy.exc import ProgrammingError

from evals.lab.workloads import lab_evidence
from services.api.app import build_control_app, build_gateway_app
from services.api.auth import csrf_token
from services.common.database import organization
from services.common.evidence_store import FilesystemStore
from services.worker.maintenance import Maintenance

ORIGIN = "http://localhost:8000"
ROLES = ("proofmerge_owner", "proofmerge_api", "proofmerge_worker", "proofmerge_gateway", "proofmerge_webhook")
# Privileges, ownership and row security, in a form that does not depend on the order of grants.
_CATALOG = text("""
    SELECT 'table', c.oid::regclass::text, pg_get_userbyid(c.relowner),
           c.relrowsecurity::text || c.relforcerowsecurity::text
    FROM pg_class AS c WHERE c.relnamespace::regnamespace::text LIKE 'proofmerge%' AND c.relkind = 'r'
    UNION ALL
    SELECT 'grant', c.oid::regclass::text, pg_get_userbyid(a.grantee), a.privilege_type
    FROM pg_class AS c, aclexplode(c.relacl) AS a
    WHERE c.relnamespace::regnamespace::text LIKE 'proofmerge%'
    UNION ALL
    SELECT 'column', c.oid::regclass::text || '.' || t.attname, pg_get_userbyid(a.grantee), a.privilege_type
    FROM pg_class AS c JOIN pg_attribute AS t ON t.attrelid = c.oid, aclexplode(t.attacl) AS a
    WHERE c.relnamespace::regnamespace::text LIKE 'proofmerge%'
    UNION ALL
    SELECT 'schema', n.nspname, pg_get_userbyid(a.grantee), a.privilege_type
    FROM pg_namespace AS n, aclexplode(n.nspacl) AS a WHERE n.nspname LIKE 'proofmerge%'
    UNION ALL
    SELECT 'policy', schemaname || '.' || tablename || '.' || policyname, roles::text,
           concat_ws(' ', permissive, cmd, qual, with_check)
    FROM pg_policies WHERE schemaname LIKE 'proofmerge%'
""")


def pg_tool(tool: str, url: str, container: str, arguments: list[str], **streams) -> None:
    parts = make_url(url)
    environment = dict(os.environ)
    if shutil.which(tool):
        command = [tool, "-h", parts.host or "localhost", "-p", str(parts.port or 5432), "-U", str(parts.username)]
        environment["PGPASSWORD"] = parts.password or ""
    else:
        command = ["docker", "exec", "-i", container, tool, "-U", str(parts.username)]
    result: subprocess.CompletedProcess[bytes] = subprocess.run(
        [*command, *arguments], env=environment, stderr=subprocess.PIPE, timeout=120, check=False, **streams
    )
    if result.returncode:
        raise RuntimeError(f"{tool} failed: {result.stderr.decode('utf-8', 'replace')[-500:]}")


@contextmanager
def engines(url: str):
    """One engine per runtime role plus an unrestricted inspector, all closed before the database is dropped."""
    opened = {role: common.role_engine(url, role) for role in ROLES}
    opened["inspector"] = create_engine(url)
    try:
        yield opened
    finally:
        for engine in opened.values():
            engine.dispose()


def client(app, **options) -> TestClient:
    return TestClient(app, base_url=ORIGIN, **options)


def complete_one_run(roles: dict, org_id: UUID, repo_id: UUID, store: FilesystemStore, account: dict) -> str:
    """Create a run through the API and finish it through the runner gateway, as production does."""
    session = account["session"]
    api = client(build_control_app(engine=roles["proofmerge_api"], org_id=org_id, public_url=ORIGIN, store=store),
                 cookies={"proofmerge": session})
    accepted = api.post(
        f"/v1/repos/{repo_id}/runs", json={"base": "a" * 40, "head": uuid4().hex + "0" * 8, "mode": "explicit"},
        headers={"Origin": ORIGIN, "X-CSRF-Token": csrf_token(session), "Idempotency-Key": uuid4().hex},
    )
    accepted.raise_for_status()
    gateway = client(build_gateway_app(engine=roles["proofmerge_gateway"], org_id=org_id, store=store))
    lease = gateway.post("/v1/runner/leases", headers={"Authorization": f"Bearer {account['runner']}"}).json()
    finished = gateway.post(
        f"/v1/runner/leases/{lease['run_id']}/complete",
        json={"generation": lease["generation"], "outcome": "evidence",
              "evidence": lab_evidence(lease["comparison_digest"])},
        headers={"Authorization": f"Bearer {lease['capability']}"},
    )
    finished.raise_for_status()
    assert finished.json() == {"outcome": "completed"} and lease["run_id"] == accepted.json()["run_id"]
    return lease["run_id"]


def tables(inspector: Engine) -> dict:
    with inspector.connect() as connection:
        names = connection.execute(text(
            "SELECT c.oid::regclass::text FROM pg_class AS c WHERE c.relkind = 'r' "
            "AND c.relnamespace::regnamespace::text LIKE 'proofmerge%'")).scalars().all()
        return {name: connection.execute(text(f"SELECT count(*) FROM {name}")).scalar_one() for name in sorted(names)}


def contents(inspector: Engine, repo_id: UUID) -> str:
    """A digest of the surviving repository's rows."""
    digest = hashlib.sha256()
    with inspector.connect() as connection:
        for table in ("runs", "comparisons", "findings", "artifacts", "policy_versions", "workload_versions"):
            for row in connection.execute(text(
                f"SELECT to_jsonb(t)::text FROM proofmerge.{table} AS t WHERE repo_id = :repo ORDER BY 1"
            ), {"repo": repo_id}).scalars():
                digest.update(row.encode())
    return digest.hexdigest()


def catalog(inspector: Engine) -> list:
    with inspector.connect() as connection:
        return sorted(tuple(str(value) for value in row) for row in connection.execute(_CATALOG))


def refused(engine: Engine, org_id: UUID, statement: str) -> bool:
    try:
        with organization(engine, org_id) as connection:
            connection.execute(text(statement))
    except ProgrammingError as error:
        return getattr(error.orig, "pgcode", None) == "42501"
    return False


def role_checks(roles: dict, org_id: UUID) -> dict:
    checks = {}
    for role in ("proofmerge_owner", "proofmerge_api", "proofmerge_worker", "proofmerge_gateway"):
        count = text("SELECT count(*) FROM proofmerge.repositories")
        with roles[role].connect() as connection:
            unscoped = connection.execute(count).scalar_one()
        with organization(roles[role], uuid4()) as connection:
            foreign = connection.execute(count).scalar_one()
        with organization(roles[role], org_id) as connection:
            own = connection.execute(count).scalar_one()
        checks[f"row security for {role}"] = (unscoped, foreign, own) == (0, 0, 1)
    for role, statement in (
        ("proofmerge_api", "UPDATE proofmerge.runs SET verdict = 'pass'"),
        ("proofmerge_api", "DELETE FROM proofmerge.runs"),
        ("proofmerge_gateway", "SELECT 1 FROM proofmerge.web_sessions"),
        ("proofmerge_webhook", "SELECT 1 FROM proofmerge.runs"),
        ("proofmerge_worker", "SELECT 1 FROM proofmerge.repository_members"),
        ("proofmerge_worker", "DELETE FROM proofmerge.repositories"),
    ):
        checks[f"{role} is refused: {statement}"] = refused(roles[role], org_id, statement)
    with organization(roles["proofmerge_worker"], org_id) as connection:
        removed = connection.execute(text("DELETE FROM proofmerge.runs")).rowcount
    checks["the worker cannot delete a recent run"] = removed == 0
    return checks


def drill(container: str) -> dict:
    checks: dict[str, bool] = {}
    timings: dict[str, float] = {}
    server = common.server_url()
    with common.disposable_database(server) as (name, url), tempfile.TemporaryDirectory() as scratch:
        evidence, backup = Path(scratch) / "evidence", Path(scratch) / "backup"
        dump, receipts = Path(scratch) / "database.dump", Path(scratch) / "receipts.jsonl"
        store = FilesystemStore(evidence)
        with engines(url) as roles:
            owner = roles["proofmerge_owner"]
            org_id, kept = common.provision(owner, 1000)
            _, doomed = common.provision(owner, 2000, org_id)
            scope = ["--org", str(org_id)]
            account = {
                "runner": common.admin(owner, ["create-runner", "--name", "drill", *scope])["token"],
                "session": common.admin(owner, ["create-session", "--github-user-id", "5", "--login", "drill",
                                                *scope])["session_token"],
            }
            for repo in (kept, doomed):
                common.admin(owner, ["grant-role", "--repo", str(repo), "--github-user-id", "5", "--role", "owner",
                                     *scope])
            runs = {repo: complete_one_run(roles, org_id, repo, store, account) for repo in (kept, doomed)}

            began = time.monotonic()
            with dump.open("wb") as stream:
                pg_tool("pg_dump", url, container, ["-Fc", "-d", name], stdout=stream)
            shutil.copytree(evidence, backup)
            timings["backup_seconds"] = time.monotonic() - began
            expected_catalog = catalog(roles["inspector"])

            receipt = common.admin(owner, ["delete-repository", "--repo", str(doomed), "--reason", "drill",
                                           "--evidence-dir", str(evidence), *scope])
            receipts.write_text(json.dumps(receipt) + "\n", "utf-8")
            expected_tables = tables(roles["inspector"])
            expected_contents = contents(roles["inspector"], kept)

        common._admin(server, f"DROP DATABASE {name} WITH (FORCE)")
        shutil.rmtree(evidence)

        began = time.monotonic()
        common._admin(server, f"CREATE DATABASE {name}")
        with dump.open("rb") as stream:
            pg_tool("pg_restore", url, container, ["-d", name, "--exit-on-error"], stdin=stream)
        shutil.copytree(backup, evidence)
        timings["restore_seconds"] = time.monotonic() - began

        with engines(url) as roles:
            owner, inspector = roles["proofmerge_owner"], roles["inspector"]
            checks["the backup still holds the deleted repository"] = contents(inspector, doomed) != contents(
                inspector, uuid4())
            replay = ["replay-deletions", "--receipts", str(receipts), "--evidence-dir", str(evidence)]
            began = time.monotonic()
            first = common.admin(owner, replay)
            timings["replay_seconds"] = time.monotonic() - began
            checks["replay deletes it again"] = first["deleted"] == 1
            checks["a second replay changes nothing"] = common.admin(owner, replay)["already_absent"] == 1

            restored = tables(inspector)
            checks["row counts match the state after deletion"] = restored == expected_tables
            checks["surviving rows are identical"] = contents(inspector, kept) == expected_contents
            checks["the deleted repository has no rows"] = contents(inspector, doomed) == contents(inspector, uuid4())
            checks["the deleted repository has no evidence"] = not (evidence / str(org_id) / str(doomed)).exists()
            checks["grants, owners and policies match"] = catalog(inspector) == expected_catalog
            checks |= role_checks(roles, org_id)

            with inspector.connect() as connection:
                artifacts = connection.execute(text(
                    "SELECT object_key, content_digest FROM proofmerge.artifacts WHERE deleted_at IS NULL")).all()
            orphan = f"{org_id}/{kept}/{runs[kept]}/written-after-backup.json"
            store.put(orphan, b"{}")
            for key, _ in list(store.list_objects()):
                os.utime(evidence.joinpath(*key.split("/")), (1_000_000, 1_000_000))
            removed = Maintenance(roles["proofmerge_worker"], org_id, store).collect_orphans()
            checks["the orphan sweep removes only the unreferenced object"] = removed == 1
            checks["every evidence digest is readable"] = bool(artifacts) and all(
                hashlib.sha256(store.get(key, digest)).hexdigest() == digest for key, digest in artifacts
            )
            checks |= api_checks(roles["proofmerge_api"], org_id, store, account["session"], runs, kept, doomed)
        facts = None
        with engines(url) as roles:
            facts = common.machine_facts(roles["inspector"])
    return {
        "passed": all(checks.values()), "checks": checks, "rows": restored,
        **{key: round(value, 2) for key, value in timings.items()}, "machine": facts,
        "scope": "A tiny dataset on one developer machine. Restore time says nothing about production volumes, "
                 "and point-in-time recovery is not exercised.",
    }


def api_checks(engine, org_id, store, session, runs, kept, doomed) -> dict:
    api = client(build_control_app(engine=engine, org_id=org_id, public_url=ORIGIN, store=store),
                 cookies={"proofmerge": session})
    path = f"/v1/runs/{runs[kept]}"
    run = api.get(path)
    served = run.status_code == 200 and bool(run.json()["findings"]) and bool(run.json()["artifacts"])
    checks = {"the API serves the restored run": served}
    if served:
        finding = api.get(f"{path}/findings/{run.json()['findings'][0]['key'].replace('%', '%25')}")
        checks["finding detail reads its evidence"] = finding.json().get("evidence_status") == "available"
        checks["the artifact downloads"] = api.get(
            f"{path}/artifacts/{run.json()['artifacts'][0]['key']}").status_code == 200
    checks["the deleted repository is not served"] = (
        api.get(f"/v1/runs/{runs[doomed]}").status_code == 404
        and api.get(f"/v1/repos/{doomed}").status_code == 404
    )
    return checks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--container", default="proofmerge-dev-db")
    parser.add_argument("--output", type=Path)
    options = parser.parse_args(argv)
    result = drill(options.container)
    if options.output:
        options.output.write_text(json.dumps(result, indent=2) + "\n", "utf-8")
    for name, passed in result["checks"].items():
        print(f"{'ok  ' if passed else 'FAIL'} {name}")
    print(f"backup {result['backup_seconds']}s, restore {result['restore_seconds']}s, "
          f"replay {result['replay_seconds']}s, {sum(result['rows'].values())} rows")
    print(result["scope"])
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
