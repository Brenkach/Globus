"""Експеримент 2.4.1: Shard-Local проти Cross-Shard (Scatter-Gather) запитів.

Послідовні запити (по одному, без конкуренції), щоб порівняти саме вартість запиту.
Для кожного типу: медіана і p95 затримки, кількість опитаних шардів, кількість рядків, які шарди
повернули застосунку (ресурсоємність: при fan-out кожен шард віддає offset+limit рядків).

    python3 scripts/exp_cross_shard.py

Результати: results/cross_shard.md
"""

from __future__ import annotations

import argparse
import math
import random
import time

from _lb import save_results
from _shards_common import api, catalog

parser = argparse.ArgumentParser()
parser.add_argument("-n", type=int, default=100)
args = parser.parse_args()

rest = catalog()
_, _, info = api("GET", "/shards")
nshards = len(info["shards"])
_, _, recent = api("GET", "/orders?limit=100")
if not recent:
    raise SystemExit("Немає замовлень: спершу python3 scripts/exp_shard_distribution.py")
cust = sorted({o["customer_id"] for o in recent})
ids = [o["id"] for o in recent]
rid = rest[0]["id"]
rng = random.Random(7)

cases = [
    ("Shard-local: замовлення за id", lambda: f"/orders/{rng.choice(ids)}", 1),
    ("Shard-local: історія клієнта (limit 20)", lambda: f"/orders?customer_id={rng.choice(cust)}&limit=20", 20),
    ("Cross-shard: замовлення ресторану (limit 20)", lambda: f"/orders?restaurant_id={rid}&limit=20", 20 * nshards),
    ("Cross-shard: глибока сторінка (offset 80, limit 20)", lambda: f"/orders?restaurant_id={rid}&limit=20&offset=80",
     100 * nshards),
    ("Cross-shard: аналітика по всіх шардах", lambda: "/orders/stats", None),
]


def pct(v: list[float], p: float) -> float:
    s = sorted(v)
    return s[max(0, math.ceil(p / 100 * len(s)) - 1)]


lines = [f"{args.n} послідовних запитів на тип; шардів у кластері: {nshards}.", "",
         "| Запит | Шардів опитано | Рядків з шардів (макс.) | p50, мс | p95, мс |", "|---|---|---|---|---|"]
base = None
for title, path, rows in cases:
    lat, fanout = [], "?"
    for _ in range(args.n):
        t = time.perf_counter()
        s, h, _ = api("GET", path())
        lat.append((time.perf_counter() - t) * 1000)
        fanout = h.get("x-shard-fanout", fanout)
    p50 = pct(lat, 50)
    base = base or p50
    lines.append(f"| {title} | {fanout} | {rows if rows else 'агрегати'} | {p50:.1f} | {pct(lat, 95):.1f} |")
    print(lines[-1])
table = "\n".join(lines)
print(f"Збережено: {save_results('cross_shard', table + chr(10))}")
