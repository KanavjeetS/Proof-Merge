"""Run every test module in parallel, each with its own migrated database.

Usage: python tools/run_tests.py [module-substring ...]

Set PROOFMERGE_TEST_ADMIN_URL to an administrator URL on a disposable PostgreSQL
server to include the database tests. The script migrates one template database
and clones it for each module, so modules never share rows or locks.
"""

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = "proofmerge_test_template"
MODULE_TIMEOUT = 240


def _admin(url: str, statement: str) -> None:
    from sqlalchemy import create_engine

    engine = create_engine(url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql(statement)
    finally:
        engine.dispose()


def _database_url(url: str, name: str) -> str:
    from sqlalchemy import make_url

    return make_url(url).set(database=name).render_as_string(hide_password=False)


def prepare_template(url: str, name: str = TEMPLATE) -> None:
    from sqlalchemy import create_engine

    _admin(url, f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    _admin(url, f"CREATE DATABASE {name}")
    template_url = _database_url(url, name)
    engine = create_engine(template_url)
    try:
        with engine.connect() as connection:
            driver = connection.connection.dbapi_connection
            driver.autocommit = True
            with driver.cursor() as cursor:
                cursor.execute((ROOT / "infra/migrations/bootstrap.sql").read_text("utf-8"))
    finally:
        engine.dispose()
    separator = "&" if "?" in template_url else "?"
    environment = {
        **os.environ,
        "PROOFMERGE_MIGRATION_DATABASE_URL": f"{template_url}{separator}options=-crole%3Dproofmerge_owner",
    }
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "infra/migrations/alembic.ini", "upgrade", "head"],
        cwd=ROOT, env=environment, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )


def run_module(path: Path, admin_url: str | None) -> tuple[str, int, float, str]:
    environment = dict(os.environ)
    database = f"proofmerge_{path.stem}"
    if admin_url:
        _admin(admin_url, f"DROP DATABASE IF EXISTS {database} WITH (FORCE)")
        _admin(admin_url, f"CREATE DATABASE {database} TEMPLATE {TEMPLATE}")
        environment["PROOFMERGE_TEST_DATABASE_URL"] = _database_url(admin_url, database)
    started = time.monotonic()
    try:
        result = subprocess.run(
            [sys.executable, "-W", "error::ResourceWarning", "-m", "unittest", f"tests.{path.stem}"],
            cwd=ROOT, env=environment, capture_output=True, text=True, timeout=MODULE_TIMEOUT,
        )
        code, output = result.returncode, result.stdout + result.stderr
    except subprocess.TimeoutExpired:
        code, output = 124, f"Timed out after {MODULE_TIMEOUT}s"
    finally:
        if admin_url:
            _admin(admin_url, f"DROP DATABASE IF EXISTS {database} WITH (FORCE)")
    return path.stem, code, time.monotonic() - started, output


def main(filters: list[str]) -> int:
    modules = sorted((ROOT / "tests").glob("test_*.py"))
    if filters:
        modules = [path for path in modules if any(item in path.stem for item in filters)]
    if not modules:
        print("No test modules matched", file=sys.stderr)
        return 2
    admin_url = os.environ.get("PROOFMERGE_TEST_ADMIN_URL")
    if admin_url:
        try:
            prepare_template(admin_url)
        except subprocess.CalledProcessError as error:
            print(error.stderr.decode("utf-8", "replace"), file=sys.stderr)
            return 1
    else:
        print("PROOFMERGE_TEST_ADMIN_URL is unset: database tests will be skipped")

    failed = 0
    with ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 2)) as pool:
        for name, code, seconds, output in pool.map(lambda path: run_module(path, admin_url), modules):
            summary = output.strip().splitlines()[-1] if output.strip() else ""
            ran = next((line for line in output.splitlines() if line.startswith("Ran ")), "no tests ran")
            print(f"{'ok  ' if code == 0 else 'FAIL'} {name:<28} {seconds:5.1f}s  {ran.split(' in ')[0]}  {summary}")
            if code:
                failed += 1
                print(output)
    print(f"{len(modules) - failed}/{len(modules)} modules passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
