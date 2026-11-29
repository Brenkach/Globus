"""HTTP-шар замовлень.

Без шардингу (SHARDING_ENABLED=false) усе як у ЛР6: замовлення в основній БД, читання через Reader.
З шардингом (ЛР7) кожен запит спершу проходить Shard Router:
  * POST /orders               -> шард за shard key (клієнт або ресторан)            [shard-local]
  * GET/PATCH/POST /orders/{id} -> шард за кошиком, вшитим в id                        [shard-local]
  * GET /orders?customer_id=   -> один шард, якщо ключ шардингу — клієнт             [shard-local]
  * GET /orders?restaurant_id= -> усі шарди (scatter-gather), якщо ключ — клієнт      [cross-shard]
  * GET /orders/stats          -> усі шарди, агрегація на рівні застосунку            [cross-shard]
Заголовки відповіді: X-Shard (які шарди обслужили), X-Shard-Fanout (скільки шардів опитано),
X-Shard-Strategy (стратегія розміщення).
"""

import asyncio
import heapq
from contextlib import asynccontextmanager
from decimal import Decimal

from fastapi import APIRouter, Header, Query, Request, status

from app.core import sharding
from app.core.config import settings
from app.core.database import SessionDep
from app.core.db_routing import DatabaseUnavailableError, ReaderDep, is_connection_error
from app.core.exceptions import AppError
from app.modules.orders import service
from app.modules.orders.models import OrderStatus
from app.modules.orders.schemas import OrderCreate, OrderRead, OrderStatusUpdate

router = APIRouter(prefix="/orders", tags=["orders"])


def _mark(request: Request, shards: list[sharding.Shard]) -> None:
    request.state.shards = [s.name for s in shards]


@asynccontextmanager
async def shard_session(shard: sharding.Shard):
    """Сесія конкретного шарду. Недоступний шард -> контрольована 503 (інші шарди працюють далі)."""
    async with shard.session() as session:
        try:
            yield session
        except Exception as exc:
            if not isinstance(exc, AppError) and is_connection_error(exc):
                raise DatabaseUnavailableError(
                    f"Shard {shard.name} is unavailable: orders stored on it are temporarily inaccessible. "
                    f"Orders on other shards are not affected.") from exc
            raise


def _order_shard(request: Request, order_id: int) -> sharding.Shard:
    shard = sharding.router.shard_for_order(order_id)
    _mark(request, [shard])
    return shard


def _targets(customer_id: int | None, restaurant_id: int | None) -> list[sharding.Shard]:
    r = sharding.router
    if customer_id is not None and (s := r.shard_for_customer(customer_id)):
        return [s]
    if restaurant_id is not None and (s := r.shard_for_restaurant(restaurant_id)):
        return [s]
    return r.shards   # фільтр не за ключем шардингу -> fan-out на всі шарди


async def _gather(shards: list[sharding.Shard], fn):
    """Scatter-gather: паралельно на всіх шардах; результат — у порядку шардів."""
    async def one(shard):
        async with shard_session(shard) as s:
            return await fn(s)
    return await asyncio.gather(*(one(s) for s in shards), return_exceptions=True)


@router.post("", response_model=OrderRead, status_code=status.HTTP_201_CREATED)
async def create_order(data: OrderCreate, catalog: SessionDep, request: Request):
    """Створення замовлення: перевірка клієнта, ресторану, страв і розрахунок суми на сервері."""
    r = sharding.router
    if r is None:
        return await service.create_order(catalog, catalog, data)
    shard, bucket = r.place(data.customer_id, data.restaurant_id)
    _mark(request, [shard])
    async with shard_session(shard) as s:
        return await service.create_order(catalog, s, data, new_id=lambda: r.next_order_id(shard, s, bucket))


@router.get("", response_model=list[OrderRead])
async def list_orders(
    reader: ReaderDep,
    request: Request,
    customer_id: int | None = Query(default=None, gt=0),
    restaurant_id: int | None = Query(default=None, gt=0),
    status: OrderStatus | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    """Історія замовлень клієнта (shard-local) або ресторану / за статусом (cross-shard fan-out)."""
    if sharding.router is None:
        return await reader.eventual(
            lambda s: service.list_orders(s, customer_id, status, limit, offset, restaurant_id))
    shards = _targets(customer_id, restaurant_id)
    _mark(request, shards)
    # Кожен шард повертає свої перші offset+limit; глобальна сторінка — злиття відсортованих списків.
    # Ціна глибокої пагінації: N * (offset + limit) рядків замість limit.
    parts = await _gather(shards, lambda s: service.list_orders(s, customer_id, status, offset + limit, 0,
                                                                 restaurant_id))
    for p in parts:
        if isinstance(p, BaseException):
            raise p
    merged = heapq.merge(*parts, key=lambda o: (o.created_at, o.id), reverse=True)
    return list(merged)[offset:offset + limit]


@router.get("/stats", tags=["orders"])
async def order_stats(
    reader: ReaderDep,
    request: Request,
    customer_id: int | None = Query(default=None, gt=0),
    restaurant_id: int | None = Query(default=None, gt=0),
):
    """Аналітика: кількість і виручка за статусами. З шардингом — scatter-gather з агрегацією в застосунку.

    Якщо частина шардів недоступна, відповідь часткова: missing_shards містить їх імена.
    """
    if sharding.router is None:
        by_status = await reader.eventual(lambda s: service.order_stats(s, customer_id, restaurant_id))
        return _stats_body(by_status, {"db": by_status}, [])
    shards = _targets(customer_id, restaurant_id)
    _mark(request, shards)
    parts = await _gather(shards, lambda s: service.order_stats(s, customer_id, restaurant_id))
    per_shard, missing, total = {}, [], {}
    for shard, part in zip(shards, parts):
        if isinstance(part, DatabaseUnavailableError):
            missing.append(shard.name)
            continue
        if isinstance(part, BaseException):
            raise part
        per_shard[shard.name] = part
        for st, v in part.items():
            agg = total.setdefault(st, {"orders": 0, "revenue": Decimal("0")})
            agg["orders"] += v["orders"]
            agg["revenue"] += Decimal(v["revenue"])
    return _stats_body({k: {"orders": v["orders"], "revenue": str(v["revenue"])} for k, v in total.items()},
                       per_shard, missing)


def _stats_body(by_status: dict, per_shard: dict, missing: list[str]) -> dict:
    return {
        "orders": sum(v["orders"] for v in by_status.values()),
        "revenue": str(sum(Decimal(v["revenue"]) for v in by_status.values())),
        "by_status": by_status,
        "per_shard": {name: sum(v["orders"] for v in part.values()) for name, part in per_shard.items()},
        "partial": bool(missing),
        "missing_shards": missing,
    }


@router.get("/{order_id}", response_model=OrderRead)
async def get_order(order_id: int, reader: ReaderDep, request: Request):
    """Статус і сума конкретного замовлення: Strong Consistency.
    З шардингом шард визначається з id без жодного додаткового запиту."""
    if sharding.router is None:
        return await reader.strict(lambda s: service.get_order(s, order_id))
    async with shard_session(_order_shard(request, order_id)) as s:
        return await service.get_order(s, order_id)


@router.patch("/{order_id}/status", response_model=OrderRead)
async def change_status(order_id: int, data: OrderStatusUpdate, catalog: SessionDep, request: Request):
    """Перехід статусу за статусною машиною. Недопустимий перехід повертає 409."""
    if sharding.router is None:
        return await service.change_status(catalog, catalog, order_id, data.status)
    async with shard_session(_order_shard(request, order_id)) as s:
        return await service.change_status(catalog, s, order_id, data.status)


@router.post("/{order_id}/assign-courier", response_model=OrderRead)
async def assign_courier(
    order_id: int, catalog: SessionDep, request: Request,
    x_saga_fault: str | None = Header(default=None, include_in_schema=False),
):
    """Призначає найближчого вільного кур'єра до ресторану.
    З шардингом кур'єр (основна БД) і замовлення (шард) у різних БД: Saga з компенсацією."""
    fault = x_saga_fault if settings.saga_fault_injection else None
    if sharding.router is None:
        return await service.assign_courier(catalog, catalog, order_id)
    async with shard_session(_order_shard(request, order_id)) as s:
        return await service.assign_courier(catalog, s, order_id, fault=fault)
