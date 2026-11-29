"""Спільне для скриптів ЛР7: каталог ресторанів, тестові клієнти, створення замовлень."""

from __future__ import annotations

import json
import random
import time

from _lb import LB_URL, request_full


def api(method: str, path: str, body: dict | None = None, headers: dict | None = None):
    s, h, raw = request_full(LB_URL + path, method, json.dumps(body).encode() if body is not None else None,
                             headers=headers)
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        data = raw.decode(errors="replace")
    return s, h, data


def catalog() -> list[dict]:
    """Активні ресторани з доступними стравами (як loadCatalog у k6 з ЛР5)."""
    s, _, rs = api("GET", "/restaurants?limit=100")
    if s != 200:
        raise SystemExit(f"GET /restaurants -> {s}. Чи запущено систему?")
    out = []
    for r in (x for x in rs if x["is_active"]):
        _, _, menu = api("GET", f"/restaurants/{r['id']}/menu")
        r["menu"] = [i["id"] for i in menu if i["is_available"]]
        if r["menu"]:
            out.append(r)
    if not out:
        raise SystemExit("Немає активних ресторанів з меню: docker compose exec app1 python -m app.seed")
    return out


def make_customers(n: int, prefix: str = "gen") -> list[int]:
    ids, base = [], int(time.time() * 1000) % 10 ** 8
    for i in range(n):
        for attempt in range(10):
            phone = f"+38063{(base + i * 7 + attempt * 100003) % 10 ** 7:07d}"
            s, _, c = api("POST", "/customers", {"name": f"{prefix}-{i}", "phone": phone})
            if s == 201:
                ids.append(c["id"])
                break
    return ids


def order_body(customer_id: int, r: dict, rng: random.Random | None = None) -> dict:
    rng = rng or random
    return {"customer_id": customer_id, "restaurant_id": r["id"], "delivery_address": "ЛР7 test",
            "delivery_lat": r["lat"] + (rng.random() - 0.5) * 0.02,
            "delivery_lng": r["lng"] + (rng.random() - 0.5) * 0.02,
            "items": [{"menu_item_id": rng.choice(r["menu"]), "quantity": 1}]}
