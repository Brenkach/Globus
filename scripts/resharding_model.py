"""Експеримент 2.5: модель решардингу. Чисті обчислення, база даних не потрібна.

Для 100 000 ключів (customer_id) рахуємо, яка частка ключів змінить шард при розширенні кластера:
  * наївне modulo:          shard = key % N
  * consistent hashing:     кільце з V віртуальними вузлами на шард (V = 1, 16, 128)
  * virtual buckets (наше): key -> один з 1024 кошиків -> шард за кільцем; переїжджають цілі кошики
Теоретичний мінімум при переході N -> N+k: k / (N + k) ключів (лише ті, що мають потрапити на нові шарди).
Додатково: рівномірність розподілу (відхилення найбільшого шарду від ідеалу) залежно від V.

    python3 scripts/resharding_model.py

Результати: results/resharding.md, docs/resharding.svg
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from _lb import ROOT, save_results, svg_bars  # noqa: E402
from app.core.sharding import BUCKETS, build_ring, ring_lookup, stable_hash  # noqa: E402

KEYS = range(1, 100_001)
TRANSITIONS = [(2, 3), (2, 4), (3, 4), (4, 5)]
names = lambda n: [f"shard-{chr(97 + i)}" for i in range(n)]  # noqa: E731


def place_mod(n: int) -> list[int]:
    return [k % n for k in KEYS]


def place_ring(n: int, vnodes: int) -> list[str]:
    ring = build_ring(names(n), vnodes)
    return [ring_lookup(ring, f"customer:{k}") for k in KEYS]


def place_buckets(n: int, vnodes: int = 128) -> tuple[list[str], list[str]]:
    ring = build_ring(names(n), vnodes)
    bmap = [ring_lookup(ring, f"bucket:{b}") for b in range(BUCKETS)]
    return [bmap[stable_hash(f"customer:{k}") % BUCKETS] for k in KEYS], bmap


def moved(a: list, b: list) -> float:
    return sum(x != y for x, y in zip(a, b)) * 100 / len(a)


def max_skew(placement: list, n: int) -> float:
    from collections import Counter
    c = Counter(placement)
    ideal = len(placement) / n
    return (max(c.values()) / ideal - 1) * 100


rows, chart = [], {"modulo": [], "consistent hashing, 128 vnodes": [], "теоретичний мінімум": []}
for a, b in TRANSITIONS:
    mod = moved(place_mod(a), place_mod(b))
    r1 = moved(place_ring(a, 1), place_ring(b, 1))
    r16 = moved(place_ring(a, 16), place_ring(b, 16))
    r128 = moved(place_ring(a, 128), place_ring(b, 128))
    (ka, ba), (kb, bb) = place_buckets(a), place_buckets(b)
    kb_moved = moved(ka, kb)
    buckets_moved = sum(x != y for x, y in zip(ba, bb))
    ideal = (b - a) * 100 / b
    rows.append(f"| {a} -> {b} | {mod:.1f} | {r1:.1f} | {r16:.1f} | {r128:.1f} | {kb_moved:.1f} "
                f"({buckets_moved} з {BUCKETS} кошиків) | {ideal:.1f} |")
    chart["modulo"].append(mod)
    chart["consistent hashing, 128 vnodes"].append(r128)
    chart["теоретичний мінімум"].append(ideal)
    print(rows[-1])

skew = ["", "Рівномірність (наскільки найбільший шард перевищує ідеальну частку), 4 шарди:", "",
        "| Віртуальних вузлів на шард | Перевищення ідеалу, % |", "|---|---|"]
for v in (1, 4, 16, 64, 128, 256):
    skew.append(f"| {v} | {max_skew(place_ring(4, v), 4):.1f} |")
print("\n".join(skew))

table = "\n".join(["| Перехід | Modulo `key % N`, % ключів переїжджає | Consistent hashing, 1 vnode | 16 vnodes | "
                   "128 vnodes | Virtual buckets 1024 + кільце 128 vnodes (наша схема) | Теоретичний мінімум k/(N+k) |",
                   "|---|---|---|---|---|---|---|", *rows, *skew, "", "![Решардинг](docs/resharding.svg)"])
svg = svg_bars(ROOT / "docs" / "resharding.svg", "Частка ключів, що переїжджає при розширенні кластера, %",
               [f"{a} -> {b}" for a, b in TRANSITIONS], chart, unit="%")
print(f"Збережено: {save_results('resharding', table + chr(10))}, {svg}")
