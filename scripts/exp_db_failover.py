"""Експеримент 2.5: відмова Replica, потім відмова Primary під навантаженням.

Три потоки запитів через балансувальник:
  * eventual-читання  GET /couriers/{id}            (за замовчуванням з репліки)
  * strict-читання    GET /orders/{id}              (лише Primary)
  * запис             PUT /couriers/{id}/location   (лише Primary)

Хронологія: 0–5 с норма; 5 с stop db-replica; 15 с start db-replica;
            25 с stop db (Primary); 35 с start db; кінець на 45 с.
Посекундно рахується, які вузли обслужили кожен тип запитів і скільки відповідей було 503.

    python3 scripts/exp_db_failover.py

Результати: results/db_failover.md
"""

from __future__ import annotations

import json
import threading
import time
from collections import Counter, defaultdict

from _lb import LB_URL, request_full, save_results, start, stop

EVENTS = {5: ("stop", "db-replica"), 15: ("start", "db-replica"), 25: ("stop", "db"), 35: ("start", "db")}
DURATION = 45
THREADS = {"eventual": 4, "strict": 2, "write": 2}

# Замовлення для strict-читань
s, _, body = request_full(f"{LB_URL}/orders", "POST", json.dumps({
    "customer_id": 1, "restaurant_id": 1, "delivery_address": "ЛР6 failover", "delivery_lat": 50.44,
    "delivery_lng": 30.51, "items": [{"menu_item_id": 1, "quantity": 1}]}).encode())
if s != 201:
    raise SystemExit(f"Не вдалося створити замовлення (HTTP {s}). Чи виконано seed і чи працює Primary?")
ORDER_ID = json.loads(body)["id"]

stats: dict[int, dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
lock = threading.Lock()
t0 = time.time()
stop_evt = threading.Event()


def worker(kind: str, i: int) -> None:
    while not stop_evt.is_set():
        if kind == "eventual":
            url, method, data = f"{LB_URL}/couriers/{1 + i % 2}", "GET", None
        elif kind == "strict":
            url, method, data = f"{LB_URL}/orders/{ORDER_ID}", "GET", None
        else:
            url, method, data = (f"{LB_URL}/couriers/{3 + i % 3}/location", "PUT",
                                 json.dumps({"lat": 50.44, "lng": 30.51}).encode())
        status, h, _ = request_full(url, method, data, timeout=10)
        sec = int(time.time() - t0)
        if status == 200:
            key = h.get("x-db-node", "?")
        elif status == 503:
            key = "503"
        else:
            key = f"err{status}"
        with lock:
            stats[sec][kind][key] += 1
        time.sleep(0.05)


threads = [threading.Thread(target=worker, args=(k, i), daemon=True) for k, n in THREADS.items() for i in range(n)]
for t in threads:
    t.start()
events_done = {}
print(f"Навантаження {DURATION} с. Події: " + ", ".join(f"{s}с {a} {n}" for s, (a, n) in EVENTS.items()))
while (elapsed := time.time() - t0) < DURATION:
    sec = int(elapsed)
    if sec in EVENTS and sec not in events_done:
        action, name = EVENTS[sec]
        events_done[sec] = f"{action} {name}"
        print(f"  {sec:>2} с: docker compose {action} {name}")
        threading.Thread(target=(stop if action == "stop" else start), args=(name,), daemon=True).start()
    time.sleep(0.1)
stop_evt.set()
for t in threads:
    t.join(timeout=12)


def fmt(c: Counter) -> str:
    parts = [f"{k} {v}" for k, v in sorted(c.items())]
    return ", ".join(parts) or "-"


lines = ["| Секунда | Подія | Eventual-читання | Strict-читання | Записи |", "|---|---|---|---|---|"]
for sec in range(DURATION):
    st = stats[sec]
    lines.append(f"| {sec} | {events_done.get(sec, '')} | {fmt(st['eventual'])} | {fmt(st['strict'])} | "
                 f"{fmt(st['write'])} |")
table = "\n".join(lines)
print("\n" + table)


def phase(a: int, b: int) -> dict[str, Counter]:
    out: dict[str, Counter] = defaultdict(Counter)
    for sec in range(a, b):
        for kind, c in stats[sec].items():
            out[kind].update(c)
    return out


phases = [("Норма", 0, 5), ("Replica недоступна", 6, 15), ("Обидва вузли працюють", 18, 25),
          ("Primary недоступний", 26, 35), ("Після відновлення Primary", 38, DURATION)]
summary = ["", "| Фаза | Eventual-читання | Strict-читання | Записи |", "|---|---|---|---|"]
for name, a, b in phases:
    p = phase(a, b)
    summary.append(f"| {name} | {fmt(p['eventual'])} | {fmt(p['strict'])} | {fmt(p['write'])} |")
summary_txt = "\n".join(summary)
print(summary_txt)
other_errors = sum(v for st in stats.values() for c in st.values() for k, v in c.items() if k.startswith("err"))
print(f"\nНеочікуваних помилок (не 200 і не контрольована 503): {other_errors}")

path = save_results("db_failover", "Пояснення: `replica` / `primary` = HTTP 200 з цього вузла, `503` = контрольована "
                    "відмова (read_only_mode або strict read без Primary).\n\n#### Підсумок по фазах\n"
                    + summary_txt + "\n\n#### Посекундно\n\n" + table + "\n")
print(f"Збережено: {path}")
