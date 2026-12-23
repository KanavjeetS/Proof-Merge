"""Migrations apply forward, reverse and reapply, and every tenant table forces row security."""

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
URL = os.environ.get("PROOFMERGE_TEST_DATABASE_URL")


@unittest.skipUnless(URL, "Set PROOFMERGE_TEST_DATABASE_URL to a migrated disposable PostgreSQL database")
class MigrationTests(unittest.TestCase):
    def alembic(self, *command):
        separator = "&" if "?" in URL else "?"
        environment = {
            **os.environ,
            "PROOFMERGE_MIGRATION_DATABASE_URL": f"{URL}{separator}options=-crole%3Dproofmerge_owner",
        }
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", "infra/migrations/alembic.ini", *command],
            cwd=ROOT, env=environment, capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def query(self, statement):
        from sqlalchemy import create_engine

        engine = create_engine(URL)
        self.addCleanup(engine.dispose)
        with engine.connect() as connection:
            return connection.exec_driver_sql(statement).fetchall()

    def execute(self, script):
        import psycopg2

        connection = psycopg2.connect(URL.replace("+psycopg2", ""))
        self.addCleanup(connection.close)
        connection.autocommit = True
        with connection.cursor() as cursor:
            cursor.execute(script)

    def test_reversible_and_reapplicable_from_the_previous_schema(self):
        self.alembic("downgrade", "0001_control_plane")
        self.assertEqual(self.query("SELECT to_regclass('proofmerge.web_sessions')"), [(None,)])
        self.alembic("upgrade", "head")
        self.alembic("downgrade", "base")
        self.alembic("upgrade", "head")
        self.assertEqual(self.query("SELECT version_num FROM proofmerge.alembic_version"), [("0005_check_selection",)])

    def test_the_sql_generated_for_review_builds_the_same_schema(self):
        constraints = """
            SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint
            WHERE connamespace = 'proofmerge'::regnamespace ORDER BY 1, 2
        """
        expected = self.query(constraints)
        self.alembic("downgrade", "base")
        script = self.alembic("upgrade", "head", "--sql")
        self.execute(f"SET ROLE proofmerge_owner; DROP TABLE proofmerge.alembic_version; {script}")
        self.assertEqual(self.query(constraints), expected)

    def test_every_tenant_table_forces_row_security(self):
        unprotected = self.query("""
            SELECT relname FROM pg_class
            WHERE relnamespace = 'proofmerge'::regnamespace AND relkind = 'r'
              AND relname <> 'alembic_version' AND NOT (relrowsecurity AND relforcerowsecurity)
        """)
        self.assertEqual(unprotected, [])

    def test_runtime_roles_cannot_bypass_their_boundary(self):
        forbidden = {
            "proofmerge_gateway": ("web_sessions", "repository_members", "audit_events", "webhook_receipts"),
            "proofmerge_webhook": ("runs", "web_sessions", "runners", "policy_versions"),
            "proofmerge_worker": ("repository_members",),
        }
        for role, tables in forbidden.items():
            for table in tables:
                with self.subTest(role=role, table=table):
                    self.assertEqual(
                        self.query(f"SELECT has_table_privilege('{role}', 'proofmerge.{table}', 'SELECT')"), [(False,)]
                    )
        self.assertEqual(
            self.query("SELECT has_column_privilege('proofmerge_api', 'proofmerge.runners', 'token_digest', 'SELECT')"),
            [(False,)],
        )
        self.assertEqual(
            self.query("SELECT has_column_privilege('proofmerge_api', 'proofmerge.runs', 'verdict', 'UPDATE')"),
            [(False,)],
        )
