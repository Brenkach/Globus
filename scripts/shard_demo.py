"""Демонстрація для захисту ЛР7 (пункти 2–3 процедури захисту).

    python3 scripts/shard_demo.py

1. Топологія: стратегія, ключ шардингу, кошики на шард.
2. Детермінована маршрутизація: нові замовлення різних клієнтів -> шард за hash(customer_id);
   перевірка прямим SQL на кожному шарді, що замовлення лежить рівно на одному.
   Повторне замовлення того самого клієнта завжди потрапляє на той самий шард.
3. Shard-local vs Cross-Shard: історія клієнта (1 шард) проти замовлень ресторану і аналітики (усі шарди).
4. Cross-shard транзакція: призначення кур'єра (кур'єр в основній БД, замовлення на шарді) як Saga;
   зі штучним збоєм між кроками компенсація повертає кур'єра у AVAILABLE.
"""

from __future__ import annotations

import re
import time

from _lb import SHARD_NAMES, shard_sql
from _shards_common import api, catalog, make_customers, order_body

print("1. Топологія")
s, _, info = api("GET", "/shards")
if s != 200:
    raise SystemExit(f"GET /shards -> {s}: шардинг вимкнено?")
print(f"  стратегія {info['strategy']}, ключ {info['shard_key']}, віртуальних кошиків {info['buckets']}")
for sh in info["shards"]:
    print(f"  {sh['name']:<8} вузол {sh['node']}  кошиків {sh['buckets']:<4} замовлень {sh.get('orders', '?')}")

rest = catalog()
r0 = rest[0]
customers = make_customers(4, prefix="demo")
print(f"\n2. Маршрутизація: по 2 замовлення для {len(customers)} нових клієнтів у ресторані «{r0['name']}»")
for cid in customers:
    seen = []
    for _ in range(2):
        s, h, o = api("POST", "/orders", order_body(cid, r0))
        _, _, loc = api("GET", f"/shards/locate?order_id={o['id']}")
        where = [n for n in SHARD_NAMES if shard_sql(n, f"SELECT count(*) FROM orders WHERE id = {o['id']}") == "1"]
        seen.append(h.get("x-shard"))
        print(f"  клієнт {cid:<4} -> X-Shard={h.get('x-shard'):<8} order_id={o['id']:<9} "
              f"(seq {loc['seq']}, вузол {loc['node']}, кошик {loc['bucket']})  фізично на: {', '.join(where) or '?'}")
    print(f"    {'той самий шард для обох замовлень: детерміновано' if len(set(seen)) == 1 else 'РІЗНІ ШАРДИ!'}")


def timed(path: str, n: int = 20) -> tuple[float, str, int]:
    best = []
    for _ in range(n):
        t = time.perf_counter()
        s, h, body = api("GET", path)
        best.append((time.perf_counter() - t) * 1000)
    best.sort()
    rows = len(body) if isinstance(body, list) else body.get("orders", "-")
    return best[len(best) // 2], h.get("x-shard-fanout", "?"), rows


print("\n3. Shard-local проти Cross-Shard (медіана з 20 запитів)")
for title, path in [
    ("історія клієнта", f"/orders?customer_id={customers[0]}"),
    ("замовлення за id", f"/orders/{o['id']}"),
    ("замовлення ресторану", f"/orders?restaurant_id={r0['id']}&limit=20"),
    ("аналітика по всіх шардах", "/orders/stats"),
]:
    ms, fanout, rows = timed(path)
    kind = "shard-local" if fanout == "1" else "CROSS-SHARD"
    print(f"  {title:<26} {kind:<12} шардів: {fanout}  рядків: {rows!s:<5} {ms:6.1f} мс")

print("\n4. Cross-shard транзакція: Saga призначення кур'єра (кур'єр — основна БД, замовлення — шард)")
s, h, order = api("POST", "/orders", order_body(customers[0], r0))
oid = order["id"]
api("PATCH", f"/orders/{oid}/status", {"status": "ACCEPTED"})
print(f"  замовлення {oid} на {h.get('x-shard')}, статус ACCEPTED")

s, h, err = api("POST", f"/orders/{oid}/assign-courier", headers={"X-Saga-Fault": "after-reserve"})
if s == 503:
    m = re.search(r"courier (\d+)", err["error"]["message"])
    cid = int(m.group(1)) if m else None
    print(f"  зі штучним збоєм між T1 і T2: HTTP {s} {err['error']['code']}")
    if cid:
        _, _, c = api("GET", f"/couriers/{cid}")
        print(f"    T1 зарезервував кур'єра {cid}, T2 впав, компенсація C1 -> кур'єр зараз {c['status']}")
    _, _, o = api("GET", f"/orders/{oid}")
    print(f"    у замовленні courier_id = {o['courier_id']}: частково виконаної операції не лишилось")
else:
    print(f"  HTTP {s}: ін'єкцію збою вимкнено (SAGA_FAULT_INJECTION=false)")

s, h, o = api("POST", f"/orders/{oid}/assign-courier")
print(f"  без збою: HTTP {s}, призначено кур'єра {o.get('courier_id') if isinstance(o, dict) else o}")
if s == 200:
    for st in ("COOKING", "READY", "PICKED_UP", "DELIVERED"):
        api("PATCH", f"/orders/{oid}/status", {"status": st})
    _, _, c = api("GET", f"/couriers/{o['courier_id']}")
    print(f"  після DELIVERED кур'єр знову {c['status']} (крок 2 Saga звільнив його в основній БД)")
