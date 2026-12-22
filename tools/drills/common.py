"""Shared setup for the operational drills: a disposable database and restricted connections."""

import os
import platform
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import Engine, event, text  # noqa: E402

from services.admin.__main__ import run as admin  # noqa: E402
from services.common.database import connect  # noqa: E402
from tools.dev_db import ADMIN_URL  # noqa: E402
from tools.run_tests import _admin, _database_url, prepare_template  # noqa: E402


def server_url() -> str:
    return os.environ.get("PROOFMERGE_TEST_ADMIN_URL") or ADMIN_URL


@contextmanager
def disposable_database(url: str) -> Iterator[tuple[str, str]]:
    """Yield the name and URL of a new migrated database, and always drop it."""
    name = f"proofmerge_drill_{uuid4().hex[:12]}"
    try:
        prepare_template(url, name)
        yield name, _database_url(url, name)
    finally:
        _admin(url, f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def role_engine(url: str, role: str) -> Engine:
    """The application's own engine settings, with every session restricted to one role."""
    engine = connect(url)

    @event.listens_for(engine, "connect")
    def assume(connection, _):
        with connection.cursor() as cursor:
            cursor.execute(f"SET ROLE {role}")
        connection.commit()

    return engine


def provision(owner: Engine, github_base: int = 1000, org_id: UUID | None = None) -> tuple[UUID, UUID]:
    """Register one repository through the operator commands, creating the organisation if needed."""
    if org_id is None:
        org_id = UUID(admin(owner, ["create-org", "--slug", f"drill-{uuid4().hex[:12]}"])["org_id"])
    scope = ["--org", str(org_id)]
    installation = str(github_base)
    admin(owner, ["register-installation", "--github-installation-id", installation, *scope])
    repo = admin(owner, [
        "register-repository", "--github-installation-id", installation, "--github-repository-id",
        str(github_base + 1), "--full-name", f"drill/repo-{github_base}", "--approved-by", "5", *scope,
    ])
    return org_id, UUID(repo["repo_id"])


def machine_facts(owner: Engine) -> dict:
    with owner.connect() as connection:
        postgres = connection.execute(text("SHOW server_version")).scalar_one()
    return {
        "platform": platform.platform(), "processor": platform.processor(), "logical_cpus": os.cpu_count(),
        "python": platform.python_version(), "postgres": postgres,
    }


def create_app():
    """uvicorn factory: the real control API under the restricted API role."""
    from services.api.app import build_control_app
    from services.common.evidence_store import FilesystemStore

    engine = role_engine(os.environ["PROOFMERGE_API_DATABASE_URL"], "proofmerge_api")
    with engine.connect() as connection:
        if connection.execute(text("SELECT current_user")).scalar_one() != "proofmerge_api":
            raise RuntimeError("The drill API must run as proofmerge_api")
    return build_control_app(
        engine=engine,
        org_id=UUID(os.environ["PROOFMERGE_ORG_ID"]),
        public_url=os.environ["PROOFMERGE_PUBLIC_URL"],
        store=FilesystemStore(Path(os.environ["PROOFMERGE_EVIDENCE_DIR"])),
    )
