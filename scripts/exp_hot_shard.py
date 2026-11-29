"""Експеримент 2.3.2–2.3.3: Hot Shard і вирівнювання навантаження зміною стратегії шардингу.

Навантаження «гарячий тенант»: HOT частка замовлень (80%) іде в один популярний ресторан (обідній пік
у «McDonald's»), решта — рівномірно в інші ресторани; клієнти випадкові з пулу.
Для кожної стратегії: перестворити екземпляри з SHARD_STRATEGY, очистити шарди, дати однакове навантаження,
виміряти частку записів, затримки p50/p95/p99 і CPU кожного шарду.

  restaurant-mod  ключ = restaurant_id % N: низька кардинальність -> гарячий тенант = гарячий шард
  customer-mod    ключ = customer_id % N: рівномірно, але решардинг переміщує ~все (див. resharding_model.py)
  customer-hash   ключ = hash(customer_id) -> 1024 кошики -> consistent hashing (обрана стратегія)

    python3 scripts/exp_hot_shard.py
    python3 scripts/exp_hot_shard.py --duration 30 --threads 32 --hot 0.9
    python3 scripts/exp_hot_shard.py --shard-cpus 0      # без зміни ліміту CPU шардів

Щоб шард став вузьким місцем, на час тесту кожному шарду ставиться ліміт 0.2 CPU (як APP_CPUS у ЛР3):
інакше запис у шард коштує значно менше, ніж перевірка клієнта/ресторану/меню в основній БД,
і перекіс записів не перетворюється на деградацію затримок.

Результати: results/hot_shard.md, docs/hot_shard.svg. Наприкінці відновлюється customer-hash.
"""

from __future__ import annotations

import argparse
import os
import math
import random
import statistics
import threading
import time
from collections import defaultdict
from pathlib import Path

from _lb import (ROOT, SHARD_NAMES, docker_cpu_snapshot, reconfigure_sharding, run, save_results, shard_sql,
                 svg_bars, truncate_shards)
from _shards_common import api, catalog, make_customers, order_body

parser = argparse.ArgumentParser()
parser.add_argument("--duration", type=float, default=25)
parser.add_argument("--threads", type=int, default=24)
parser.add_argument("--hot", type=float, default=0.8, help="частка замовлень у гарячий ресторан")
parser.add_argument("--strategies", default="restaurant-mod,customer-mod,customer-hash")
parser.add_argument("--shard-cpus", default="0.2",
                    help="ліміт CPU кожного шарду на час тесту («невеликий сервер»); 0 = не змінювати")
args = parser.parse_args()

# Перестворення шардів з іншим лімітом CPU (volumes зберігаються). Можна перевизначити для запуску без Docker.
SHARD_CPU_CMD = os.environ.get("SHARD_CPU_CMD", "docker compose up -d shard-a shard-b")


def set_shard_cpus(cpus: str | None) -> None:
    run(SHARD_CPU_CMD, extra_env={"SHARD_CPUS": cpus} if cpus else {})
    for name in SHARD_NAMES:
        for _ in range(90):
            if shard_sql(name, "SELECT 1") == "1":
                break
            time.sleep(1)
    time.sleep(2)

if args.shard_cpus != "0":
    print(f"Обмежую кожен шард до {args.shard_cpus} CPU на час тесту...")
    set_shard_cpus(args.shard_cpus)

rest = catalog()
if len(rest) < 2:
    raise SystemExit("Потрібно щонайменше 2 активні ресторани з меню")
hot, others = rest[0], rest[1:]
print(f"Гарячий тенант: ресторан {hot['id']} «{hot['name']}» отримує {args.hot:.0%} замовлень")
customers = make_customers(200, prefix="hot")


def pct(v: list[float], p: float) -> float:
    s = sorted(v)
    return s[max(0, math.ceil(p / 100 * len(s)) - 1)] if s else 0.0


def run_strategy(strategy: str) -> dict:
    print(f"\n=== {strategy}")
    reconfigure_sharding(strategy=strategy)
    truncate_shards()
    lat: dict[str, list[float]] = defaultdict(list)
    errors = [0]
    lock = threading.Lock()
    deadline = time.time() + args.duration

    def worker(seed: int) -> None:
        rng = random.Random(seed)
        while time.time() < deadline:
            r = hot if rng.random() < args.hot else rng.choice(others)
            t = time.perf_counter()
            s, h, _ = api("POST", "/orders", order_body(rng.choice(customers), r, rng))
            ms = (time.perf_counter() - t) * 1000
            with lock:
                if s == 201:
                    lat[h.get("x-shard", "?")].append(ms)
                else:
                    errors[0] += 1

    cpu: dict = {}
    timer = threading.Timer(args.duration * 0.6, lambda: cpu.update(docker_cpu_snapshot()))
    timer.start()
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(args.threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    timer.join()
    total = sum(len(v) for v in lat.values()) or 1
    res = {"strategy": strategy, "rps": total / args.duration, "errors": errors[0], "shards": {}}
    for n in SHARD_NAMES:
        v = lat.get(n, [])
        res["shards"][n] = {"share": len(v) * 100 / total, "count": len(v), "p50": pct(v, 50), "p95": pct(v, 95),
                            "p99": pct(v, 99), "cpu": cpu.get(n, "-")}
        print(f"  {n}: {len(v) * 100 / total:5.1f}% записів, p50 {pct(v, 50):.0f} / p95 {pct(v, 95):.0f} / "
              f"p99 {pct(v, 99):.0f} мс, CPU {cpu.get(n, '-')}")
    allv = [x for v in lat.values() for x in v]
    res["p95"], res["p99"] = pct(allv, 95), pct(allv, 99)
    print(f"  разом: {res['rps']:.0f} замовлень/с, p95 {res['p95']:.0f} мс, p99 {res['p99']:.0f} мс, помилок {errors[0]}")
    return res


results = [run_strategy(s.strip()) for s in args.strategies.split(",")]
reconfigure_sharding(strategy="customer-hash")
truncate_shards()
if args.shard_cpus != "0":
    print("Повертаю шардам ліміт CPU за замовчуванням...")
    set_shard_cpus(None)

lines = [f"Ліміт CPU кожного шарду на час тесту: {args.shard_cpus if args.shard_cpus != '0' else 'без змін'}. "
         f"Навантаження: {args.threads} потоків × {args.duration:.0f} с, лише `POST /orders`; "
         f"{args.hot:.0%} замовлень у ресторан {hot['id']} «{hot['name']}», решта рівномірно в інші {len(others)}.", "",
         "| Стратегія | Шард | Частка записів (%) | p50, мс | p95, мс | p99, мс | CPU шарду | Замовлень/с (усього) | p99 усього, мс |",
         "|---|---|---|---|---|---|---|---|---|"]
for r in results:
    for i, (n, sh) in enumerate(r["shards"].items()):
        tail = f"{r['rps']:.0f} | {r['p99']:.0f}" if i == 0 else " | "
        lines.append(f"| {r['strategy'] if i == 0 else ''} | {n} | {sh['share']:.1f} | {sh['p50']:.0f} | {sh['p95']:.0f} | "
                     f"{sh['p99']:.0f} | {sh['cpu']} | {tail} |")
chart = svg_bars(ROOT / "docs" / "hot_shard.svg", "Частка записів по шардах: до і після зміни стратегії, %",
                 [r["strategy"] for r in results],
                 {n: [r["shards"][n]["share"] for r in results] for n in SHARD_NAMES}, unit="%")
chart2 = svg_bars(ROOT / "docs" / "hot_shard_p99.svg", "p99 затримки запису по шардах, мс",
                  [r["strategy"] for r in results],
                  {n: [r["shards"][n]["p99"] for r in results] for n in SHARD_NAMES})
lines += ["", "![Частка записів по шардах](docs/hot_shard.svg)", "", "![p99 по шардах](docs/hot_shard_p99.svg)"]
table = "\n".join(lines)
print("\n" + table)
print(f"Збережено: {save_results('hot_shard', table + chr(10))}, {chart}, {chart2}")
