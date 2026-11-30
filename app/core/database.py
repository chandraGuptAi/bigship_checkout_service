"""Async SQLAlchemy engine, session lifecycle, declarative base and tenant scoping."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from sqlalchemy import DateTime, MetaData, func, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.config import Settings
from app.shared.ids import uuid7

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    # Fetch server-generated values (defaults, JSONB '{}') via RETURNING, so attributes are never expired after a
    # flush. Async sessions cannot lazy-load them.
    __mapper_args__ = {"eager_defaults": True}


def check_in(column: str, values: tuple[str, ...]) -> str:
    """SQL for a CHECK constraint restricting ``column`` to ``values`` (text enums, see DATABASE_DESIGN)."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class UUIDPrimaryKeyMixin:
    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid7)


def utcnow() -> datetime:
    return datetime.now(UTC)


class TimestampMixin:
    # Python-side defaults as well as server defaults: values are known after flush without a lazy load, which
    # async sessions cannot perform.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=utcnow, onupdate=utcnow, nullable=False
    )


def create_engine(settings: Settings) -> AsyncEngine:
    return create_async_engine(
        settings.database_url.get_secret_value(),
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_s,
        pool_pre_ping=True,
        pool_recycle=1_800,
        connect_args={
            "timeout": settings.db_pool_timeout_s,
            "server_settings": {
                "application_name": settings.service_name,
                "statement_timeout": str(settings.db_statement_timeout_ms),
                "idle_in_transaction_session_timeout": "15000",
            },
        },
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


async def session_scope(factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    """One transaction per unit of work: commit on success, roll back on any exception."""
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except BaseException:
            await session.rollback()
            raise


async def tenant_scope(session: AsyncSession, merchant_id: uuid.UUID) -> None:
    """Bind the current transaction to a merchant for PostgreSQL RLS policies (DATABASE_DESIGN §6).

    ``set_config(..., true)`` is transaction-local, so it cannot leak to the next user of a pooled connection.
    """
    if not isinstance(merchant_id, uuid.UUID):
        raise TypeError("merchant_id must be a UUID taken from the authenticated principal")
    await session.execute(text("SELECT set_config('app.current_merchant_id', :mid, true)"), {"mid": str(merchant_id)})


@asynccontextmanager
async def system_context(session: AsyncSession, *, reason: str) -> AsyncIterator[None]:
    """Explicit, short-lived RLS bypass for flows that run before a tenant is known.

    Examples are installation registration, code exchange, download-token redemption and VaaS webhooks. Every use
    names a reason so reviews can find them (``grep system_context``). The bypass is transaction-local and is
    switched off again on exit.
    """
    if not reason:
        raise ValueError("system_context requires a reason")
    # Nesting-aware: an inner block must not switch the bypass off while an outer block still relies on it.
    depth = session.info.get("bsc_bypass_depth", 0)
    if depth == 0:
        await session.execute(text("SELECT set_config('app.tenant_bypass', 'on', true)"))
    session.info["bsc_bypass_depth"] = depth + 1
    try:
        yield
    finally:
        session.info["bsc_bypass_depth"] = depth
        if depth == 0 and session.in_transaction() and not _rolled_back(session):
            await session.execute(text("SELECT set_config('app.tenant_bypass', 'off', true)"))


def _rolled_back(session: AsyncSession) -> bool:
    """After a failed flush the transaction is unusable. The setting dies with the transaction anyway (SET LOCAL)."""
    tx = session.sync_session.get_transaction()
    return tx is not None and not tx.is_active


async def ping(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
