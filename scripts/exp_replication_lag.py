"""Експеримент 2.3: природна затримка асинхронної реплікації (Replication Lag).

Кожна вибірка: PUT позиції кур'єра (запис на Primary, відповідь = коміт виконано) -> одразу без cookie
опитуємо GET /couriers/{id} (читання з репліки), поки не побачимо нове значення. Час до появи = lag,
видимий клієнту (з точністю до тривалості одного GET, кілька мс).

Паралельно раз на 0.2 с знімається точний lag, який вимірює сам PostgreSQL:
pg_stat_replication.replay_lag (час) і pg_wal_lsn_diff(current, replay) (байти WAL, ще не відтворені на репліці).

Два режими: без навантаження і під фоновим навантаженням на запис (потоки, що безперервно пишуть).

    python3 scripts/exp_replication_lag.py
    python3 scripts/exp_replication_lag.py -n 50 --writers 30

Результати: results/replication_lag.md
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import threading
import time

from _lb import LB_URL, request_full, save_results

parser = argparse.ArgumentParser()
parser.add_argument("-n", type=int, default=40, help="вибірок на режим")
parser.add_argument("--writers", type=int, default=20, help="потоків фонового запису")
args = parser.parse_args()

PROBE_COURIER = 1


def sample() -> tuple[float, int, str]:
    lat = round(50.40 + random.random() / 10, 6)
    s, h, _ = request_full(f"{LB_URL}/couriers/{PROBE_COURIER}/location", "PUT",
                           json.dumps({"lat": lat, "lng": 30.52}).encode())
    if s != 200:
        raise SystemExit(f"PUT повернув HTTP {s}")
    t0 = time.perf_counter()
    polls, stale = 0, 0
    while True:
        s, h, body = request_full(f"{LB_URL}/couriers/{PROBE_COURIER}")
        polls += 1
        if h.get("x-db-node") != "replica":
            raise SystemExit(f"читання пішло не на репліку ({h.get('x-db-route')}): перевірте, що репліка працює")
        if json.loads(body)["lat"] == lat:
            return (time.perf_counter() - t0) * 1000, stale, h.get("x-instance-id", "?")
        stale += 1
        if time.perf_counter() - t0 > 30:
            raise SystemExit("репліка не наздогнала за 30 с: увімкнена штучна затримка?")


def pct(v: list[float], p: float) -> float:
    s = sorted(v)
    return s[max(0, math.ceil(p / 100 * len(s)) - 1)]


def pg_sampler(out: list, stop_evt: threading.Event) -> None:
    while not stop_evt.is_set():
        s, _, body = request_full(f"{LB_URL}/db/replication")
        if s == 200:
            reps = json.loads(body).get("primary", {}).get("replicas") or []
            if reps:
                out.append((reps[0].get("replay_lag_s") or 0.0, reps[0].get("replay_lag_bytes") or 0))
        stop_evt.wait(0.2)


def run(label: str) -> str:
    lags, stale_reads, pg = [], 0, []
    done = threading.Event()
    sampler = threading.Thread(target=pg_sampler, args=(pg, done), daemon=True)
    sampler.start()
    for _ in range(args.n):
        lag, stale, _ = sample()
        lags.append(lag)
        stale_reads += stale > 0
        time.sleep(0.05)
    done.set()
    sampler.join()
    pg_ms = [x[0] * 1000 for x in pg] or [0.0]
    pg_b = [x[1] for x in pg] or [0]
    row = (f"| {label} | {args.n} | {statistics.median(lags):.1f} | {pct(lags, 95):.1f} | "
           f"{stale_reads} ({stale_reads * 100 // args.n}%) | {statistics.median(pg_ms):.2f} | "
           f"{max(pg_ms):.2f} | {max(pg_b)} |")
    print(row)
    return row


stop = threading.Event()
written = [0]


def writer(i: int) -> None:
    cid = 2 + i % 4   # кур'єри 2..5, не той, що вимірюємо
    while not stop.is_set():
        s, _, _ = request_full(f"{LB_URL}/couriers/{cid}/location", "PUT",
                               json.dumps({"lat": 50.4 + random.random() / 10, "lng": 30.5}).encode())
        written[0] += s == 200


header = ("| Режим | Вибірок | Видимість через API p50, мс | p95, мс | Вибірок зі Stale Read | "
          "replay_lag p50, мс | replay_lag max, мс | Відставання max, байт WAL |\n"
          "|---|---|---|---|---|---|---|---|")
print(header)
rows = [run("Без навантаження")]
threads = [threading.Thread(target=writer, args=(i,), daemon=True) for i in range(args.writers)]
for t in threads:
    t.start()
time.sleep(2)
t_load = time.time()
rows.append(run(f"Фоновий запис, {args.writers} потоків"))
stop.set()
wps = written[0] / (time.time() - t_load + 2)
note = (f"\nФонове навантаження: ~{wps:.0f} записів/с. «Видимість через API»: від відповіді на запис (коміт на "
        f"Primary) до першого читання з репліки з новим значенням; включає тривалість самого GET, тому це верхня "
        f"межа. replay_lag і байти WAL: точні значення, які веде PostgreSQL (pg_stat_replication).")
print(note)
path = save_results("replication_lag", header + "\n" + "\n".join(rows) + "\n" + note + "\n")
print(f"Збережено: {path}")
