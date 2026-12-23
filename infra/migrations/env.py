"""ProofMerge uses explicit PostgreSQL migrations."""

import os

from alembic import context
from sqlalchemy import create_engine, pool

if context.is_offline_mode():
    # The driver's own parameter style would double every percent sign in the generated SQL.
    context.configure(
        dialect_name="postgresql", dialect_opts={"paramstyle": "named"}, version_table_schema="proofmerge"
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    database_url = os.environ.get("PROOFMERGE_MIGRATION_DATABASE_URL")
    if not database_url:
        raise RuntimeError("Set PROOFMERGE_MIGRATION_DATABASE_URL for online migrations")
    engine = create_engine(database_url, poolclass=pool.NullPool)
    try:
        with engine.connect() as connection:
            if connection.dialect.name != "postgresql":
                raise RuntimeError("ProofMerge migrations require PostgreSQL")
            context.configure(connection=connection, version_table_schema="proofmerge")
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()
