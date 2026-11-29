"""ЛР7: діагностика шардів — стан, розподіл даних і записів, визначення шарду для ключа."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import text

from app.core import sharding

router = APIRouter(prefix="/shards", tags=["system"])

_STATS_SQL = text("""
    SELECT (SELECT count(*) FROM orders)                                   AS orders,
           (SELECT count(*) FROM order_items)                              AS order_items,
           coalesce((SELECT n_tup_ins FROM pg_stat_user_tables WHERE relname = 'orders'), 0)
         + coalesce((SELECT n_tup_ins FROM pg_stat_user_tables WHERE relname = 'order_items'), 0) AS inserts,
           coalesce((SELECT n_tup_upd FROM pg_stat_user_tables WHERE relname = 'orders'), 0)      AS updates,
           pg_database_size(current_database())                            AS db_bytes
""")


def _router() -> sharding.ShardRouter:
    if sharding.router is None:
        raise HTTPException(status_code=404, detail="Sharding is disabled (SHARDING_ENABLED=false)")
    return sharding.router


async def _shard_stats(shard: sharding.Shard) -> dict:
    try:
        async with shard.session() as s:
            row = (await asyncio.wait_for(s.execute(_STATS_SQL), timeout=3)).mappings().one()
        return {"status": "ok", **dict(row)}
    except Exception as exc:  # noqa: BLE001
        return {"status": "unavailable", "detail": type(exc).__name__}


@router.get("")
async def shards_overview():
    """Топологія і розподіл: скільки кошиків, замовлень і операцій запису на кожному шарді."""
    r = _router()
    stats = await asyncio.gather(*(_shard_stats(s) for s in r.shards))
    buckets = r.buckets_per_shard()
    total_orders = sum(st.get("orders", 0) for st in stats) or 1
    total_writes = sum(st.get("inserts", 0) + st.get("updates", 0) for st in stats) or 1
    return {
        "strategy": r.strategy,
        "shard_key": r.key,
        "buckets": sharding.BUCKETS,
        "shards": [
            {"name": s.name, "node": s.node, "buckets": buckets[s.name], **st,
             "orders_share_pct": round(st.get("orders", 0) * 100 / total_orders, 1),
             "writes_share_pct": round((st.get("inserts", 0) + st.get("updates", 0)) * 100 / total_writes, 1)}
            for s, st in zip(r.shards, stats)
        ],
    }


@router.get("/locate")
async def locate(
    customer_id: int | None = Query(default=None, gt=0),
    restaurant_id: int | None = Query(default=None, gt=0),
    order_id: int | None = Query(default=None, gt=0),
):
    """Куди потрапить (або де лежить) замовлення: кошик і шард. Детерміновано, без звернення до БД."""
    r = _router()
    if order_id is not None:
        parts = r.decompose_id(order_id)
        return {"order_id": order_id, **parts, "shard": r.shard_for_order(order_id).name}
    if customer_id is None or restaurant_id is None:
        raise HTTPException(status_code=422, detail="Pass order_id, or both customer_id and restaurant_id")
    shard, bucket = r.place(customer_id, restaurant_id)
    return {"strategy": r.strategy, "shard_key": r.key, "customer_id": customer_id,
            "restaurant_id": restaurant_id, "bucket": bucket, "shard": shard.name}
