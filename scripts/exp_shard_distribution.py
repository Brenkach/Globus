"""Експеримент 2.3.1: Dataset Distribution Baseline (Data Distribution Matrix).

Генерує тестовий масив через API: N нових клієнтів, M замовлень (паралельно), ресторани обираються
рівномірно. Потім знімає з кожного шарду кількість записів і приріст операцій запису (pg_stat_user_tables).

    python3 scripts/exp_shard_distribution.py
    python3 scripts/exp_shard_distribution.py --customers 500 --orders 5000

Результати: results/shard_distribution.md
"""

from __future__ import annotations

import argparse
import random
import threading
import time
from collections import Counter

from _lb import save_results
from _shards_common import api, catalog, make_customers, order_body

parser = argparse.ArgumentParser()
parser.add_argument("--customers", type=int, default=300)
parser.add_argument("--orders", type=int, default=3000)
parser.add_argument("--threads", type=int, default=16)
args = parser.parse_args()


def snapshot() -> dict[str, dict]:
    s, _, info = api("GET", "/shards")
    if s != 200:
        raise SystemExit("GET /shards недоступний: шардинг вимкнено?")
    return {sh["name"]: sh for sh in info["shards"]}, info


rest = catalog()
print(f"Створюю {args.customers} клієнтів...")
customers = make_customers(args.customers, prefix="gen")
before, info = snapshot()

routed, errors, lock = Counter(), [0], threading.Lock()
queue = list(range(args.orders))


def worker(seed: int) -> None:
    rng = random.Random(seed)
    while True:
        with lock:
            if not queue:
                return
            queue.pop()
        s, h, _ = api("POST", "/orders", order_body(rng.choice(customers), rng.choice(rest), rng))
        with lock:
            if s == 201:
                routed[h.get("x-shard", "?")] += 1
            else:
                errors[0] += 1


print(f"Створюю {args.orders} замовлень у {args.threads} потоків...")
t0 = time.time()
threads = [threading.Thread(target=worker, args=(i,)) for i in range(args.threads)]
for t in threads:
    t.start()
for t in threads:
    t.join()
elapsed = time.time() - t0
after, info = snapshot()

writes = {n: (after[n]["inserts"] + after[n]["updates"]) - (before[n]["inserts"] + before[n]["updates"])
          for n in after}
tot_rec = sum(sh["orders"] for sh in after.values()) or 1
tot_w = sum(writes.values()) or 1
tot_new = sum(routed.values()) or 1
lines = [f"Стратегія `{info['strategy']}`, ключ `{info['shard_key']}`. Згенеровано {sum(routed.values())} замовлень "
         f"від {len(customers)} клієнтів за {elapsed:.0f} с (помилок: {errors[0]}).", "",
         "| Шард / Вузол | Кошиків | Кількість записів (orders) | Частка даних (%) | Нових замовлень у тесті | "
         "Частка Write Operations (%) | Розмір БД, МБ |",
         "|---|---|---|---|---|---|---|"]
for n, sh in after.items():
    lines.append(f"| {n} (вузол {sh['node']}) | {sh['buckets']} | {sh['orders']} | {sh['orders'] * 100 / tot_rec:.1f} | "
                 f"{routed.get(n, 0)} ({routed.get(n, 0) * 100 / tot_new:.1f}%) | {writes[n] * 100 / tot_w:.1f} | "
                 f"{sh['db_bytes'] / 2 ** 20:.1f} |")
lines.append("")
lines.append("Write Operations = INSERT в orders і order_items + UPDATE в orders за час тесту (pg_stat_user_tables).")
table = "\n".join(lines)
print("\n" + table)
print(f"Збережено: {save_results('shard_distribution', table + chr(10))}")
