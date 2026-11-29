"""Бізнес-логіка замовлень.

ЛР7: функції запису отримують дві сесії:
  catalog — основна БД (клієнти, ресторани, меню, кур'єри);
  store   — БД, де живе замовлення (шард або та сама основна БД).
Без шардингу це один і той самий об'єкт сесії, тож операція виконується однією ACID-транзакцією.
З шардингом це дві незалежні БД, і для операцій, що змінюють обидві (призначення кур'єра,
завершення замовлення), використовується Saga: послідовність локальних транзакцій з компенсацією.
"""

import logging
from collections.abc import Awaitable, Callable
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.exceptions import AppError, BusinessRuleError, ConflictError, NotFoundError
from app.modules.couriers import service as couriers
from app.modules.customers import service as customers
from app.modules.orders.models import Order, OrderItem, OrderStatus
from app.modules.orders.schemas import OrderCreate
from app.modules.restaurants import service as restaurants

# Статусна машина замовлення: стан -> дозволені наступні стани.
ALLOWED_TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.CREATED: {OrderStatus.ACCEPTED, OrderStatus.CANCELLED},
    OrderStatus.ACCEPTED: {OrderStatus.COOKING, OrderStatus.CANCELLED},
    OrderStatus.COOKING: {OrderStatus.READY},
    OrderStatus.READY: {OrderStatus.PICKED_UP},
    OrderStatus.PICKED_UP: {OrderStatus.DELIVERED},
    OrderStatus.DELIVERED: set(),
    OrderStatus.CANCELLED: set(),
}

logger = logging.getLogger("globus.saga")


class SagaAbortedError(AppError):
    """Крок Saga не вдався; виконані кроки скасовано компенсацією, стан узгоджений."""

    status_code = 503
    code = "saga_aborted"


ASSIGNABLE_STATUSES = {OrderStatus.ACCEPTED, OrderStatus.COOKING, OrderStatus.READY}
FINAL_STATUSES = {OrderStatus.DELIVERED, OrderStatus.CANCELLED}


def _order_query():
    return select(Order).options(selectinload(Order.items))


async def get_order(session: AsyncSession, order_id: int, *, for_update: bool = False) -> Order:
    stmt = _order_query().where(Order.id == order_id)
    if for_update:
        stmt = stmt.with_for_update()
    order = (await session.scalars(stmt)).first()
    if order is None:
        raise NotFoundError(f"Order {order_id} not found")
    return order


async def list_orders(
    session: AsyncSession,
    customer_id: int | None,
    status: OrderStatus | None,
    limit: int,
    offset: int,
    restaurant_id: int | None = None,
) -> list[Order]:
    # Сортування за часом створення: id у шардованому режимі не монотонні між шардами.
    stmt = _order_query().order_by(Order.created_at.desc(), Order.id.desc()).limit(limit).offset(offset)
    if customer_id is not None:
        stmt = stmt.where(Order.customer_id == customer_id)
    if restaurant_id is not None:
        stmt = stmt.where(Order.restaurant_id == restaurant_id)
    if status is not None:
        stmt = stmt.where(Order.status == status)
    return list((await session.scalars(stmt)).all())


async def order_stats(
    session: AsyncSession, customer_id: int | None = None, restaurant_id: int | None = None
) -> dict[str, dict]:
    """Агрегати по статусах в межах однієї БД: {status: {"orders": n, "revenue": сума}}."""
    stmt = select(Order.status, func.count(), func.coalesce(func.sum(Order.total_amount), 0)).group_by(Order.status)
    if customer_id is not None:
        stmt = stmt.where(Order.customer_id == customer_id)
    if restaurant_id is not None:
        stmt = stmt.where(Order.restaurant_id == restaurant_id)
    rows = (await session.execute(stmt)).all()
    return {st.value: {"orders": n, "revenue": str(rev)} for st, n, rev in rows}


async def create_order(
    catalog: AsyncSession, store: AsyncSession, data: OrderCreate,
    new_id: Callable[[], Awaitable[int]] | None = None,
) -> Order:
    await customers.get_customer(catalog, data.customer_id)
    restaurant = await restaurants.get_restaurant(catalog, data.restaurant_id)
    if not restaurant.is_active:
        raise BusinessRuleError(f"Restaurant {restaurant.id} is not accepting orders")

    requested_ids = [i.menu_item_id for i in data.items]
    menu = await restaurants.get_items_for_order(catalog, restaurant.id, requested_ids)

    missing = sorted(set(requested_ids) - menu.keys())
    if missing:
        raise BusinessRuleError(f"Menu items {missing} do not belong to restaurant {restaurant.id}")
    unavailable = sorted(i for i in requested_ids if not menu[i].is_available)
    if unavailable:
        raise BusinessRuleError(f"Menu items {unavailable} are currently unavailable")

    # Ціну рахуємо на сервері з БД і ніколи не довіряємо клієнту.
    order_items = [
        OrderItem(
            menu_item_id=i.menu_item_id,
            name=menu[i.menu_item_id].name,
            unit_price=menu[i.menu_item_id].price,
            quantity=i.quantity,
        )
        for i in data.items
    ]
    total = sum((oi.unit_price * oi.quantity for oi in order_items), Decimal("0"))

    order = Order(
        customer_id=data.customer_id,
        restaurant_id=restaurant.id,
        delivery_address=data.delivery_address,
        delivery_lat=data.delivery_lat,
        delivery_lng=data.delivery_lng,
        total_amount=total,
        items=order_items,
    )
    if new_id is not None:   # шардований режим: id генерує Shard Router
        order.id = await new_id()
    store.add(order)
    await store.commit()
    return await get_order(store, order.id)


async def change_status(
    catalog: AsyncSession, store: AsyncSession, order_id: int, new_status: OrderStatus
) -> Order:
    order = await get_order(store, order_id, for_update=True)

    if new_status not in ALLOWED_TRANSITIONS[order.status]:
        raise ConflictError(f"Cannot change order status from {order.status.value} to {new_status.value}")
    if new_status == OrderStatus.PICKED_UP and order.courier_id is None:
        raise ConflictError("Order cannot be picked up: no courier assigned")

    release_courier = order.courier_id if new_status in FINAL_STATUSES else None
    order.status = new_status

    if catalog is store:   # одна БД: одна ACID-транзакція
        if release_courier is not None:
            await couriers.release(store, release_courier)
        await store.commit()
        return order

    # Різні БД. Крок 1: фіксуємо статус замовлення (джерело істини). Крок 2: звільняємо кур'єра.
    await store.commit()
    if release_courier is not None:
        try:
            await couriers.release(catalog, release_courier)
            await catalog.commit()
        except Exception:  # noqa: BLE001
            # Замовлення вже завершене, тож відкотити крок 1 не можна. Кур'єр лишається BUSY,
            # доки його не звільнить повторна спроба / процес звірки (reconciliation).
            logger.exception("saga: courier %s release failed after order %s finished", release_courier, order_id)
    return order


async def assign_courier(
    catalog: AsyncSession, store: AsyncSession, order_id: int, fault: str | None = None
) -> Order:
    # Блокуємо замовлення, щоб два паралельні запити не призначили двох кур'єрів.
    order = await get_order(store, order_id, for_update=True)

    if order.courier_id is not None:
        raise ConflictError(f"Order {order_id} already has courier {order.courier_id}")
    if order.status not in ASSIGNABLE_STATUSES:
        raise ConflictError(f"Courier cannot be assigned to order in status {order.status.value}")

    restaurant = await restaurants.get_restaurant(catalog, order.restaurant_id)
    courier = await couriers.reserve_nearest_available(
        catalog, restaurant.lat, restaurant.lng, settings.courier_search_radius_m
    )
    if courier is None:
        raise ConflictError("No available couriers near the restaurant, try again later")

    if catalog is store:   # одна БД: кур'єр і замовлення змінюються атомарно
        order.courier_id = courier.id
        await store.commit()
        return order

    # Saga (оркестрація) для двох БД:
    #   T1  (основна БД) кур'єр -> BUSY, commit          компенсація C1: кур'єр -> AVAILABLE
    #   T2  (шард)        order.courier_id = кур'єр, commit
    # Рядок замовлення весь час заблокований (FOR UPDATE у шарді), тож паралельний запит
    # не призначить іншого кур'єра між T1 і T2.
    await catalog.commit()
    logger.info("saga assign order=%s: T1 courier %s reserved", order_id, courier.id)
    try:
        if fault == "after-reserve":
            raise RuntimeError("injected failure between T1 and T2 (X-Saga-Fault)")
        order.courier_id = courier.id
        await store.commit()
    except Exception as exc:
        await store.rollback()
        await couriers.release(catalog, courier.id)   # C1
        await catalog.commit()
        logger.warning("saga assign order=%s: T2 failed (%s), C1 courier %s released",
                       order_id, exc, courier.id)
        raise SagaAbortedError(
            f"Courier assignment aborted: order update failed after courier {courier.id} was reserved; "
            f"the reservation was compensated (courier released). Retry the request.") from exc
    logger.info("saga assign order=%s: T2 committed, courier %s", order_id, courier.id)
    return order
