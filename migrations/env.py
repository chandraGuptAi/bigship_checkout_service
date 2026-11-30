"""Alembic environment (async).

Migrations run with their own credentials (``BSC_MIGRATION_DATABASE_URL``, intended for the table-owner role), separate
from the application's DML-only role. Full application settings are not required.
"""

from __future__ import annotations

import asyncio
import os

from alembic import context
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

import app.models_registry  # noqa: F401  (registers every table on Base.metadata)
from app.core.database import Base

config = context.config
target_metadata = Base.metadata


def _database_url() -> str:
    url = (
        context.get_x_argument(as_dictionary=True).get("db_url")
        or os.environ.get("BSC_MIGRATION_DATABASE_URL")
        or os.environ.get("BSC_DATABASE_URL")
    )
    if not url:
        raise RuntimeError("Set BSC_MIGRATION_DATABASE_URL (or BSC_DATABASE_URL) or pass -x db_url=...")
    return url


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def _run(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    engine = create_async_engine(_database_url())
    async with engine.connect() as connection:
        await connection.run_sync(_run)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
