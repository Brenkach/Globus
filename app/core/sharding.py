"""ЛР7: Application-Level Sharding замовлень (Shard Router у Data Access Layer).

Що шардується: агрегат «замовлення» (orders + order_items) — сутність, що росте найшвидше
і отримує найбільше записів. Довідкові дані (клієнти, ресторани, меню, кур'єри) малі, читаються
часто й лишаються в основній БД (Primary + Replica з ЛР6).

Маршрутизація у два кроки (Virtual Buckets):

    shard key  --bucket()-->  bucket 0..1023  --placement()-->  фізичний шард

  * bucket — віртуальний «кошик». Їх фіксовано 1024 незалежно від кількості шардів.
  * placement — які кошики живуть на якому шарді. Для customer-hash це Consistent Hashing:
    кільце з VNODES віртуальних вузлів на кожен шард, кошик належить першому вузлу за годинниковою
    стрілкою. Додали шард -> переїжджає лише ~1/N кошиків (див. scripts/resharding_model.py).

Стратегії (SHARD_STRATEGY), для порівняння в експериментах:
  customer-hash  bucket = hash(customer_id) % 1024, кільце     (обрана)
  customer-mod   bucket = customer_id % 1024, шард = bucket % N (наївне modulo)
  restaurant-mod bucket = restaurant_id % 1024, шард = bucket % N (низька кардинальність -> Hot Shard)

Глобально унікальний id замовлення без центрального генератора:

    id = (seq << 16) | (node << 10) | bucket
          seq    — локальна послідовність шарду (order_seq)
          node   — постійний номер фізичного шарду (1..63): пара (node, seq) унікальна глобально
          bucket — 10 біт: за id одразу видно кошик, тож GET /orders/{id} іде прямо на потрібний шард,
                   і навіть після перенесення кошика на інший шард id залишається коректним.

Усе обчислюється детерміновано з конфігурації: кожен екземпляр застосунку отримує ту саму таблицю
кошиків без спільного стану (stateless, ЛР2).
"""

from __future__ import annotations

import bisect
import hashlib
from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings

BUCKETS = 1024
BUCKET_BITS = 10
NODE_BITS = 6
VNODES = 128
STRATEGIES = ("customer-hash", "customer-mod", "restaurant-mod")


def stable_hash(value: str) -> int:
    """Детермінований 64-бітний хеш. Вбудований hash() у Python рандомізований між процесами,
    тож різні екземпляри застосунку розкладали б ключі по-різному."""
    return int.from_bytes(hashlib.md5(value.encode()).digest()[:8], "big")


@dataclass
class Shard:
    name: str
    node: int
    engine: AsyncEngine | None = field(default=None, repr=False)
    session: async_sessionmaker | None = field(default=None, repr=False)


def parse_shards(spec: str) -> list[tuple[str, int]]:
    out = []
    for part in filter(None, (p.strip() for p in spec.split(","))):
        name, _, node = part.partition("=")
        out.append((name.strip(), int(node)))
    if not out:
        raise ValueError("SHARDS порожній")
    if len({n for _, n in out}) != len(out) or any(not 1 <= n < 2 ** NODE_BITS for _, n in out):
        raise ValueError("Номери вузлів шардів мають бути унікальні, 1..63")
    return out


def build_ring(names: list[str], vnodes: int = VNODES) -> tuple[list[int], list[str]]:
    points = sorted((stable_hash(f"{name}#vn{v}"), name) for name in names for v in range(vnodes))
    return [p for p, _ in points], [n for _, n in points]


def ring_lookup(ring: tuple[list[int], list[str]], key: str) -> str:
    keys, owners = ring
    i = bisect.bisect_right(keys, stable_hash(key))
    return owners[i % len(owners)]


class ShardRouter:
    def __init__(self, shards: list[Shard], strategy: str) -> None:
        if strategy not in STRATEGIES:
            raise ValueError(f"Невідома стратегія {strategy}. Доступні: {', '.join(STRATEGIES)}")
        self.shards = shards
        self.by_name = {s.name: s for s in shards}
        self.strategy = strategy
        self.key = "restaurant_id" if strategy.startswith("restaurant") else "customer_id"
        if strategy == "customer-hash":
            ring = build_ring([s.name for s in shards])
            self.bucket_map = [self.by_name[ring_lookup(ring, f"bucket:{b}")] for b in range(BUCKETS)]
        else:
            self.bucket_map = [shards[b % len(shards)] for b in range(BUCKETS)]

    # ---- shard key -> bucket -> shard
    def bucket(self, customer_id: int, restaurant_id: int) -> int:
        if self.strategy == "customer-hash":
            return stable_hash(f"customer:{customer_id}") % BUCKETS
        if self.strategy == "customer-mod":
            return customer_id % BUCKETS
        return restaurant_id % BUCKETS

    def place(self, customer_id: int, restaurant_id: int) -> tuple[Shard, int]:
        b = self.bucket(customer_id, restaurant_id)
        return self.bucket_map[b], b

    def shard_for_order(self, order_id: int) -> Shard:
        return self.bucket_map[order_id & (BUCKETS - 1)]

    def shard_for_customer(self, customer_id: int) -> Shard | None:
        """Шард з усіма замовленнями клієнта, якщо ключ шардингу — клієнт; інакше None (потрібен fan-out)."""
        if self.key != "customer_id":
            return None
        return self.place(customer_id, 0)[0]

    def shard_for_restaurant(self, restaurant_id: int) -> Shard | None:
        if self.key != "restaurant_id":
            return None
        return self.place(0, restaurant_id)[0]

    def buckets_per_shard(self) -> dict[str, int]:
        out = {s.name: 0 for s in self.shards}
        for s in self.bucket_map:
            out[s.name] += 1
        return out

    @staticmethod
    def compose_id(seq: int, node: int, bucket: int) -> int:
        return (seq << (NODE_BITS + BUCKET_BITS)) | (node << BUCKET_BITS) | bucket

    @staticmethod
    def decompose_id(order_id: int) -> dict:
        return {"seq": order_id >> (NODE_BITS + BUCKET_BITS),
                "node": (order_id >> BUCKET_BITS) & (2 ** NODE_BITS - 1),
                "bucket": order_id & (BUCKETS - 1)}

    async def next_order_id(self, shard: Shard, session: AsyncSession, bucket: int) -> int:
        seq = await session.scalar(text("SELECT nextval('order_seq')"))
        return self.compose_id(seq, shard.node, bucket)


async def shard_status() -> dict[str, str]:
    import asyncio

    async def probe(shard: Shard) -> str:
        try:
            async with shard.session() as s:
                await asyncio.wait_for(s.execute(text("SELECT 1")), timeout=2)
            return "ok"
        except Exception:  # noqa: BLE001
            return "unavailable"

    names = [s.name for s in router.shards] if router else []
    results = await asyncio.gather(*(probe(s) for s in router.shards)) if router else []
    return dict(zip(names, results))


def _make_router() -> ShardRouter | None:
    if not settings.sharding_enabled:
        return None
    shards = []
    for name, node in parse_shards(settings.shards):
        engine = create_async_engine(
            settings.shard_url_template.format(name=name),
            pool_size=settings.db_pool_size, max_overflow=settings.db_max_overflow, pool_pre_ping=True,
            connect_args={"timeout": settings.db_connect_timeout_s},
        )
        shards.append(Shard(name, node, engine, async_sessionmaker(engine, expire_on_commit=False)))
    return ShardRouter(shards, settings.shard_strategy)


router: ShardRouter | None = _make_router()
