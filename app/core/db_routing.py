"""ЛР6: Read/Write Separation і Read-After-Write Consistency.

Кожне читання явно оголошує рівень консистентності, і від нього залежить вузол:

  reader.eventual(fn)  Eventual Consistency  -> Replica
                       (якщо клієнт щойно писав і репліка ще не наздогнала його запис -> Primary;
                        якщо репліка недоступна -> Primary, Primary Fallback)
  reader.strict(fn)    Strong Consistency    -> лише Primary (якщо він недоступний -> 503)
  reader.fresh(fn)     заповнення кешу        -> Primary (якщо він недоступний -> Replica)

Read-Your-Own-Writes Verification (звірка LSN):
  після успішного запису відповідь містить cookie globus_lsn = поточна позиція WAL на Primary;
  при наступному eventual-читанні цього клієнта репліка перевіряє pg_last_wal_replay_lsn() >= LSN.
  Наздогнала -> читаємо з репліки. Ні -> читаємо з Primary. Стан живе в cookie клієнта,
  а не в пам'яті сервера, тож будь-який екземпляр застосунку перевіряє однаково (stateless, ЛР2).

Кожна відповідь містить X-DB-Node (primary / replica) і X-DB-Route (чому обрано цей вузол).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, TypeVar

from fastapi import Depends, Request
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import database as db
from app.core.config import settings
from app.core.exceptions import AppError

logger = logging.getLogger("globus.db")

T = TypeVar("T")
ReadFn = Callable[[AsyncSession], Awaitable[T]]

LSN_COOKIE = "globus_lsn"
# LSN у cookie записується як 16-B374D848 (замість 16/B374D848: «/» у cookie довелося б брати в лапки).
_LSN_RE = re.compile(r"^[0-9A-F]{1,8}-[0-9A-F]{1,8}$")
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}

try:  # класи помилок asyncpg, що означають «вузол недоступний», а не помилку в SQL
    import asyncpg.exceptions as _apg

    _CONN_ERRORS: tuple[type[BaseException], ...] = (
        _apg.PostgresConnectionError, _apg.InterfaceError, _apg.CannotConnectNowError,
        _apg.AdminShutdownError, _apg.CrashShutdownError,
        # З'єднання обірвалося посеред операції і лишилося в неузгодженому стані
        # («cannot switch to state ...; another operation is in progress»): вузол щойно впав.
        _apg.InternalClientError,
    )
except ImportError:  # pragma: no cover
    _CONN_ERRORS = ()


class DatabaseUnavailableError(AppError):
    status_code = 503
    code = "database_unavailable"

    @classmethod
    def read_only(cls) -> "DatabaseUnavailableError":
        err = cls("Primary database is unavailable: the system is in read-only mode, writes are temporarily "
                  "disabled. Retry later.")
        err.code = "read_only_mode"
        return err

    @classmethod
    def strict(cls) -> "DatabaseUnavailableError":
        return cls("Primary database is unavailable: this data requires strong consistency and cannot be served "
                   "from a replica. Retry later.")


def _chain(exc: BaseException):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def is_connection_error(exc: BaseException) -> bool:
    """Чи означає виняток недоступність вузла БД (а не помилку в запиті)."""
    for e in _chain(exc):
        if isinstance(e, DBAPIError) and e.connection_invalidated:
            return True
        if isinstance(e, (OSError, asyncio.TimeoutError, ConnectionError) + _CONN_ERRORS):
            return True
    return False


def _is_recovery_conflict(exc: BaseException) -> bool:
    """Запит на репліці скасовано через конфлікт з відтворенням WAL (SQLSTATE 40001): повторити на Primary."""
    return any(getattr(e, "sqlstate", None) == "40001" for e in _chain(exc))


# ---------------------------------------------------------------- circuit breaker репліки
# Локальний стан процесу, але не бізнес-стан (як і circuit breaker кешу з ЛР4): лише «не пробувати
# репліку до моменту T». Втрата цього значення нічого не ламає.
_replica_skip_until = 0.0


def _replica_available() -> bool:
    return db.ReplicaSession is not None and time.monotonic() >= _replica_skip_until


def _trip_replica(exc: BaseException) -> None:
    global _replica_skip_until
    _replica_skip_until = time.monotonic() + settings.replica_retry_after_s
    logger.warning("replica unavailable (%s): reads go to primary for %.0fs",
                   type(exc).__name__, settings.replica_retry_after_s)


# ---------------------------------------------------------------- позначки для заголовків відповіді

def mark(request: Request, node: str, reason: str) -> None:
    request.state.db_node = node
    request.state.db_route = reason


def client_lsn(request: Request) -> str | None:
    value = request.cookies.get(LSN_COOKIE, "").upper()
    return value.replace("-", "/") if _LSN_RE.match(value) else None


def lsn_to_cookie(lsn: str) -> str:
    return lsn.replace("/", "-")


async def current_primary_lsn() -> str | None:
    """Позиція WAL на Primary після коміту: її має досягти репліка, щоб клієнт побачив свій запис."""
    try:
        async with db.PrimarySession() as s:
            return await asyncio.wait_for(s.scalar(text("SELECT pg_current_wal_lsn()::text")), timeout=1.0)
    except Exception:  # noqa: BLE001  cookie не обов'язковий: без нього клієнт просто читає як усі
        return None


# ---------------------------------------------------------------- маршрутизатор читань

class Reader:
    """Створюється на кожен запит (FastAPI-залежність ReaderDep). Нічого не зберігає між запитами."""

    def __init__(self, request: Request) -> None:
        self.request = request

    async def _primary(self, fn: ReadFn[T], reason: str) -> T:
        try:
            async with db.PrimarySession() as s:
                result = await fn(s)
        except Exception as exc:
            if not isinstance(exc, AppError) and is_connection_error(exc):
                raise DatabaseUnavailableError.strict() from exc
            raise
        mark(self.request, "primary", reason)
        return result

    async def _replica(self, fn: ReadFn[T], min_lsn: str | None) -> tuple[bool, T | None]:
        """(True, результат) або (False, None), якщо репліка ще не наздогнала запис клієнта."""
        async with db.ReplicaSession() as s:
            if min_lsn:
                caught_up = await s.scalar(
                    text("SELECT pg_last_wal_replay_lsn() >= CAST(CAST(:lsn AS TEXT) AS pg_lsn)"), {"lsn": min_lsn})
                if not caught_up:
                    return False, None
            result = await fn(s)
        mark(self.request, "replica", "read-your-writes-ok" if min_lsn else "eventual")
        return True, result

    async def eventual(self, fn: ReadFn[T]) -> T:
        if db.ReplicaSession is None:
            return await self._primary(fn, "single-primary")
        if not _replica_available():
            return await self._primary(fn, "replica-down")
        min_lsn = client_lsn(self.request)
        try:
            ok, result = await self._replica(fn, min_lsn)
        except Exception as exc:
            if is_connection_error(exc):
                _trip_replica(exc)
                return await self._primary(fn, "replica-down")
            if _is_recovery_conflict(exc):
                return await self._primary(fn, "replica-conflict")
            raise
        if not ok:
            return await self._primary(fn, "read-your-writes")
        return result  # type: ignore[return-value]

    async def strict(self, fn: ReadFn[T]) -> T:
        return await self._primary(fn, "strict")

    async def fresh(self, fn: ReadFn[T]) -> T:
        """Для заповнення кешу. Заповнювати кеш з репліки, що відстає, не можна: застарілі дані
        прожили б у кеші весь TTL навіть після того, як репліка наздожене Primary.
        Але якщо Primary недоступний, записів немає взагалі, тож репліка тоді актуальна."""
        try:
            return await self._primary(fn, "cache-fill")
        except DatabaseUnavailableError:
            if not _replica_available():
                raise
            try:
                _, result = await self._replica(fn, None)
            except Exception as exc:
                if is_connection_error(exc):
                    raise DatabaseUnavailableError("No database node is available. Retry later.") from exc
                raise
            mark(self.request, "replica", "primary-down")
            return result  # type: ignore[return-value]


async def get_reader(request: Request) -> Reader:
    return Reader(request)


ReaderDep = Annotated[Reader, Depends(get_reader)]


# ---------------------------------------------------------------- стан вузлів (для /health і /db/replication)

async def _probe(factory, sql: str, timeout: float = 2.0) -> Any:
    async with factory() as s:
        return (await asyncio.wait_for(s.execute(text(sql)), timeout=timeout)).mappings().all()


async def node_status() -> dict:
    status = {"primary": "unavailable", "replica": "disabled" if db.ReplicaSession is None else "unavailable"}
    try:
        await _probe(db.PrimarySession, "SELECT 1")
        status["primary"] = "ok"
    except Exception:  # noqa: BLE001
        pass
    if db.ReplicaSession is not None:
        try:
            await _probe(db.ReplicaSession, "SELECT 1")
            status["replica"] = "ok"
        except Exception:  # noqa: BLE001
            pass
    if status["primary"] == "ok":
        status["mode"] = "read-write"
    elif status["replica"] == "ok":
        status["mode"] = "read-only"
    else:
        status["mode"] = "unavailable"
    return status


async def replication_info() -> dict:
    info: dict[str, Any] = {"topology": "primary+replica" if db.ReplicaSession else "single-primary"}
    try:
        rows = await _probe(db.PrimarySession, """
            SELECT application_name, client_addr::text, state, sync_state,
                   pg_current_wal_lsn()::text AS primary_lsn, sent_lsn::text, replay_lsn::text,
                   pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn)::bigint AS replay_lag_bytes,
                   EXTRACT(EPOCH FROM replay_lag)::float AS replay_lag_s
            FROM pg_stat_replication""")
        info["primary"] = {"status": "ok", "replicas": [dict(r) for r in rows]}
    except Exception as exc:  # noqa: BLE001
        info["primary"] = {"status": "unavailable", "detail": type(exc).__name__}
    if db.ReplicaSession is not None:
        try:
            rows = await _probe(db.ReplicaSession, """
                SELECT pg_is_in_recovery() AS read_only,
                       pg_last_wal_receive_lsn()::text AS receive_lsn,
                       pg_last_wal_replay_lsn()::text AS replay_lsn,
                       pg_last_xact_replay_timestamp() AS last_replayed_tx_at,
                       current_setting('recovery_min_apply_delay') AS apply_delay,
                       (SELECT status FROM pg_stat_wal_receiver) AS wal_receiver""")
            info["replica"] = {"status": "ok", **{k: (str(v) if v is not None and k == "last_replayed_tx_at" else v)
                                                 for k, v in dict(rows[0]).items()}}
        except Exception as exc:  # noqa: BLE001
            info["replica"] = {"status": "unavailable", "detail": type(exc).__name__}
    return info
