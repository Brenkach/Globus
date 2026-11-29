"""Демонстрація для захисту ЛР6 (пункти 1–2 процедури захисту).

    python3 scripts/replication_demo.py              # затримка реплікації 5 с
    python3 scripts/replication_demo.py --delay 8

1. Реплікація: запис через API йде на Primary, і за мілісекунди дані з'являються на Replica
   (читаємо напряму SQL-запитом на репліці, показуємо LSN обох вузлів).
2. Stale Read: вмикаємо синтетичну затримку реплікації. Кур'єр оновлює позицію, і «інший клієнт»
   (без cookie) отримує з репліки СТАРУ позицію.
3. Read-After-Write Consistency: той самий кур'єр (з cookie globus_lsn) читає свої дані з Primary
   і бачить НОВУ позицію. Коли репліка наздоганяє, обидва знову читають з репліки.
4. Strict read: статус замовлення завжди з Primary.
Наприкінці затримка вимикається.
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import time
import urllib.error
import urllib.request

from _lb import LB_URL, primary_sql, replica_sql, replica_sql_error, set_replica_delay

parser = argparse.ArgumentParser()
parser.add_argument("--delay", type=float, default=5.0, help="затримка реплікації, с")
parser.add_argument("--courier", type=int, default=1)
args = parser.parse_args()

author = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
stranger = urllib.request.build_opener()   # без cookie: «інший клієнт»


def call(opener, method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(LB_URL + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with opener.open(req, timeout=10) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, json.loads(e.read() or b"null")


def show(who: str, status: int, h: dict, extra: str = "") -> None:
    print(f"  {who:<26} HTTP {status}  X-DB-Node={h.get('x-db-node', '-'):<8} "
          f"X-DB-Route={h.get('x-db-route', '-'):<22} {extra}")


def courier_pos(opener, who: str) -> tuple[float, float]:
    status, h, body = call(opener, "GET", f"/couriers/{args.courier}")
    show(who, status, h, f"позиція: {body['lat']}, {body['lng']}")
    return body["lat"], body["lng"]


set_replica_delay(0)
time.sleep(0.5)

print("1. Реплікація Primary -> Replica")
stamp = round(50.40 + (time.time() % 1000) / 100000, 5)
status, h, body = call(author, "PUT", f"/couriers/{args.courier}/location", {"lat": stamp, "lng": 30.52})
show("PUT location (запис)", status, h, f"lat={stamp}, LSN запису {h.get('x-db-write-lsn')}")
time.sleep(0.3)
print(f"  Primary: lat={primary_sql(f'SELECT lat FROM couriers WHERE id={args.courier}')}, "
      f"pg_current_wal_lsn={primary_sql('SELECT pg_current_wal_lsn()')}")
print(f"  Replica: lat={replica_sql(f'SELECT lat FROM couriers WHERE id={args.courier}')}, "
      f"pg_last_wal_replay_lsn={replica_sql('SELECT pg_last_wal_replay_lsn()')}, "
      f"read_only={replica_sql('SELECT pg_is_in_recovery()')}")
print("  Стан з боку Primary (pg_stat_replication): "
      + primary_sql("SELECT state || ', ' || sync_state || ', replay_lag=' || coalesce(replay_lag::text, '0') "
                    "FROM pg_stat_replication"))
err = replica_sql_error("UPDATE couriers SET lat = lat WHERE id = -1")
print(f"  Спроба записати прямо в репліку: {err or 'УВАГА: репліка прийняла запис'}")

print(f"\n2. Stale Read: вмикаю затримку реплікації {args.delay:g} с (recovery_min_apply_delay)")
set_replica_delay(args.delay)
time.sleep(0.5)
before = courier_pos(stranger, "інший клієнт, до запису")
new_lat = round(before[0] + 0.01, 5)
status, h, _ = call(author, "PUT", f"/couriers/{args.courier}/location", {"lat": new_lat, "lng": 30.52})
show("кур'єр: PUT location", status, h, f"нова позиція lat={new_lat}")
t0 = time.time()
lat, _ = courier_pos(stranger, "інший клієнт, одразу")
print(f"    -> {'STALE READ: репліка ще віддає стару позицію' if lat != new_lat else 'репліка вже встигла'}")

print("\n3. Read-After-Write Consistency (звірка LSN з cookie globus_lsn)")
lat, _ = courier_pos(author, "кур'єр (автор запису)")
print(f"    -> {'автор бачить свій запис: його читання пішло на Primary' if lat == new_lat else 'ПОМИЛКА'}")

print("\n   Чекаю, поки репліка наздожене...")
while True:
    status, h, body = call(stranger, "GET", f"/couriers/{args.courier}")
    if body["lat"] == new_lat:
        break
    time.sleep(0.2)
print(f"   Репліка наздогнала через {time.time() - t0:.1f} с")
courier_pos(stranger, "інший клієнт, після")
courier_pos(author, "кур'єр, після")

print("\n4. Strict Consistency: статус замовлення завжди з Primary")
status, h, order = call(stranger, "POST", "/orders", {
    "customer_id": 1, "restaurant_id": 1, "delivery_address": "демо ЛР6", "delivery_lat": 50.44,
    "delivery_lng": 30.51, "items": [{"menu_item_id": 1, "quantity": 1}]})
if status == 201:
    show("POST /orders", status, h, f"замовлення {order['id']}")
    status, h, body = call(stranger, "GET", f"/orders/{order['id']}")
    show(f"GET /orders/{order['id']}", status, h, f"статус {body.get('status')} (без cookie, але з Primary)")
else:
    print(f"  не вдалося створити замовлення (HTTP {status}): чи виконано seed?")

set_replica_delay(0)
print("\nЗатримку реплікації вимкнено. Поточний стан:")
print(" ", json.dumps(call(stranger, "GET", "/db/replication")[2], ensure_ascii=False))
