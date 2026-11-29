"""Підключення до БД. ЛР6: два пули з'єднань (Multi-Pool Manager).

  * primary_engine  — Primary: усі записи і строго консистентні читання;
  * replica_engine  — Read-Replica: читання, що допускають Eventual Consistency.
    Якщо репліку не налаштовано або вимкнено (READ_REPLICA_ENABLED=false), її немає,
    і всі читання йдуть на Primary (топологія Single Primary).

Вибір вузла для читання робить app/core/db_routing.py. Тут лише пули й сесія для записів.
"""

from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy import DateTime, func
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.core.config import settings


def _make_engine(url: str):
    return create_async_engine(
        url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_pre_ping=True,
        connect_args={"timeout": settings.db_connect_timeout_s},
    )


primary_engine = _make_engine(settings.database_url)
PrimarySession = async_sessionmaker(primary_engine, expire_on_commit=False)

REPLICA_CONFIGURED = bool(settings.database_replica_url) and settings.read_replica_enabled
replica_engine = _make_engine(settings.database_replica_url) if REPLICA_CONFIGURED else None
ReplicaSession = async_sessionmaker(replica_engine, expire_on_commit=False) if replica_engine else None

# Сумісність з ЛР1–5 (seed, скрипти): engine / SessionLocal означають Primary.
engine = primary_engine
SessionLocal = PrimarySession


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    """created_at / updated_at для сутностей.

    eager_defaults=True змушує SQLAlchemy отримувати значення, згенеровані БД,
    через RETURNING одразу під час INSERT/UPDATE (без додаткового SELECT).
    """

    __mapper_args__ = {"eager_defaults": True}

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Сесія для ЗАПИСІВ: завжди Primary.

    Якщо Primary недоступний, помилка з'єднання перетворюється на контрольовану
    503 read_only_mode (замість 500): система працює в режимі «лише читання».
    """
    from app.core.db_routing import DatabaseUnavailableError, is_connection_error, mark
    from app.core.exceptions import AppError

    mark(request, "primary", "write")
    request.state.wrote = True
    async with PrimarySession() as session:
        try:
            yield session
        except Exception as exc:
            if not isinstance(exc, AppError) and is_connection_error(exc):
                raise DatabaseUnavailableError.read_only() from exc
            raise


SessionDep = Annotated[AsyncSession, Depends(get_session)]
