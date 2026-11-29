import asyncio
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import app.models  # noqa: F401  (реєстрація моделей)
from app.core import cache, db_routing, sharding
from app.core.shard_admin import router as shards_router
from app.core.config import settings
from app.core.exceptions import register_exception_handlers
from app.modules.couriers.router import router as couriers_router
from app.modules.customers.router import router as customers_router
from app.modules.orders.router import router as orders_router
from app.modules.restaurants.router import menu_router, router as restaurants_router

# Логи кешу (HIT / MISS / INVALIDATE) з ідентифікатором екземпляра: docker compose logs -f app1 app2 app3
logging.basicConfig(level=logging.WARNING, format=f"%(asctime)s [{settings.instance_id}] %(name)s %(message)s")
logging.getLogger("globus").setLevel(logging.INFO)

app = FastAPI(
    title=settings.app_name,
    version="0.7.0",
    description="Globus — високонавантажений сервіс доставки їжі з відстеженням кур'єрів у реальному часі.",
)
register_exception_handlers(app)

HEALTH_PATH = "/health"
HEALTH_DB_TIMEOUT_S = 2.0


@app.middleware("http")
async def add_instance_id(request: Request, call_next):
    """Позначає, який саме вузол обробив запит. Стану між запитами не зберігає.

    ЛР3: якщо задано ARTIFICIAL_DELAY_MS, вузол навмисно відповідає повільніше
    (симуляція деградованого сервера). /health затримку не отримує: вузол живий,
    але повільний, і саме тут видно різницю між Round Robin та Least Connections.
    """
    if settings.artificial_delay_ms > 0 and request.url.path != HEALTH_PATH:
        await asyncio.sleep(settings.artificial_delay_ms / 1000)
    response = await call_next(request)
    response.headers["X-Instance-ID"] = settings.instance_id
    return response


@app.middleware("http")
async def db_routing_headers(request: Request, call_next):
    """ЛР6: показує, з якого вузла БД обслужено запит, і видає cookie для Read-Your-Own-Writes.

    X-DB-Node: primary / replica; X-DB-Route: причина вибору (write, eventual, strict, read-your-writes,
    replica-down, cache-fill, single-primary...). Запит, повністю обслужений з кешу, заголовків не має.
    """
    response = await call_next(request)
    shards = getattr(request.state, "shards", None)
    if shards:
        # ЛР7: які шарди обслужили запит; fan-out > 1 означає cross-shard запит.
        response.headers["X-Shard"] = ",".join(shards)
        response.headers["X-Shard-Fanout"] = str(len(shards))
        response.headers["X-Shard-Strategy"] = sharding.router.strategy
    node = getattr(request.state, "db_node", None)
    if node:
        response.headers["X-DB-Node"] = node
        response.headers["X-DB-Route"] = request.state.db_route
    if (request.method in db_routing.MUTATING and response.status_code < 400
            and getattr(request.state, "wrote", False)):
        lsn = await db_routing.current_primary_lsn()
        if lsn:
            # Клієнт отримує позицію WAL свого запису. Поки репліка її не відтворила,
            # його eventual-читання йдуть на Primary. Стан у клієнта, не в пам'яті сервера.
            response.set_cookie(db_routing.LSN_COOKIE, db_routing.lsn_to_cookie(lsn), max_age=settings.ryw_cookie_max_age_s,
                                httponly=True, samesite="lax")
            response.headers["X-DB-Write-LSN"] = lsn
    return response


for r in (customers_router, restaurants_router, menu_router, couriers_router, orders_router, shards_router):
    app.include_router(r)


@app.get(HEALTH_PATH, tags=["system"])
async def health():
    """Readiness-перевірка для балансувальника.

    200: вузол може обслуговувати запити. mode=read-write (Primary доступний) або
         mode=read-only (Primary недоступний, але є репліка: читання працюють, записи дають 503).
    503: недоступна жодна БД, тож балансувальник виключає вузол з пулу.

    ЛР4: стан кешу показується, але НЕ впливає на код відповіді.
    ЛР6: так само недоступність Primary при живій репліці не робить вузол «хворим». Інакше HAProxy
    виключив би всі екземпляри одночасно, і читання з репліки стали б недоступні.
    """
    cache_state = "ok" if await cache.ping() else "unavailable"
    nodes = await db_routing.node_status()
    body = {"status": "ok" if nodes["mode"] == "read-write" else "degraded", "instance": settings.instance_id,
            "mode": nodes["mode"], "database": nodes["primary"], "replica": nodes["replica"], "cache": cache_state}
    if sharding.router is not None:
        # ЛР7: недоступний шард не робить екземпляр «хворим»: замовлення на інших шардах доступні.
        body["shards"] = await sharding.shard_status()
    return JSONResponse(status_code=503 if nodes["mode"] == "unavailable" else 200, content=body)


@app.get("/db/replication", tags=["system"])
async def replication():
    """ЛР6: стан реплікації: LSN на Primary і репліці, відставання в байтах і секундах, затримка застосування."""
    return await db_routing.replication_info()


@app.get("/cache/stats", tags=["system"])
async def cache_stats():
    """ЛР4: спільні для всіх екземплярів лічильники HIT / MISS / BYPASS / інвалідацій."""
    return await cache.stats()
