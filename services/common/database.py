"""Organisation-scoped PostgreSQL transactions for every control-plane process."""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from sqlalchemy import Connection, Engine, create_engine, text

_SCOPE = text("SELECT pg_catalog.set_config('proofmerge.org_id', :org_id, true)")


def connect(url: str, *, pool_size: int = 10) -> Engine:
    engine = create_engine(
        url,
        isolation_level="READ COMMITTED",
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=pool_size,
        pool_timeout=5,
        hide_parameters=True,
        connect_args={"connect_timeout": 5, "options": "-c statement_timeout=15000 -c lock_timeout=5000"},
    )
    if engine.dialect.name != "postgresql":
        engine.dispose()
        raise ValueError("The control plane requires PostgreSQL")
    return engine


@contextmanager
def organization(engine: Engine, org_id: UUID) -> Iterator[Connection]:
    """Open a transaction whose tenant setting ends with it, so the pool never keeps one."""
    if not isinstance(org_id, UUID):
        raise TypeError("Expected a verified organization UUID")
    with engine.begin() as connection:
        connection.execute(_SCOPE, {"org_id": str(org_id)})
        yield connection
