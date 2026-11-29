# Globus

**Globus** — високонавантажений сервіс доставки їжі з відстеженням кур'єрів у реальному часі.
Навчальний проєкт з дисципліни «Інженерія високонавантажених систем».

**Стек:** Python 3.12, FastAPI, SQLAlchemy 2.0 (async) + asyncpg, Alembic, PostgreSQL 16 + PostGIS (Primary + streaming Read-Replica), шарди замовлень PostgreSQL 16, Redis 7, HAProxy 2.8, k6, Docker Compose.

---

## Запуск

Потрібен лише Docker (Docker Desktop на Windows/macOS).

```bash
git clone <repo-url> && cd globus
docker compose up --build
```

Ця команда піднімає PostgreSQL **Primary** (`db`), чекає його готовності (healthcheck), один раз застосовує міграції (сервіс `migrate`), запускає **Read-Replica** (`db-replica`, перший запуск сам знімає копію Primary), **шарди замовлень** (`shard-a`, `shard-b`), кеш **Redis**, **пул із трьох instances API** (`app1`, `app2`, `app3`) та балансувальник **HAProxy**. Назовні відкрито лише балансувальник (див. розділ «Лабораторна 3»).

- API (єдина точка входу, через балансувальник): http://localhost:8000
- Swagger UI: http://localhost:8000/docs
- Статистика балансувальника (стан вузлів, розподіл запитів): http://localhost:8404
- Стан реплікації БД: http://localhost:8000/db/replication
- Шарди замовлень (розподіл даних і записів): http://localhost:8000/shards
- pgAdmin: http://localhost:5050 (сервери «Globus Primary» і «Globus Replica» уже налаштовані, пароль `globus`)

Прямий доступ до окремих instances (8001–8003), Primary (5434), Replica (5435) і шардів (5436, 5437) з ЛР2 тепер вмикається лише окремим файлом для налагодження:

```bash
docker compose -f docker-compose.yml -f docker-compose.direct.yml up -d
```

Демо-дані (3 ресторани з меню, 5 кур'єрів, 2 клієнти):

```bash
docker compose exec app1 python -m app.seed
```

> На Mac з Apple Silicon образ `postgis/postgis` запускається через емуляцію x86. Це працює, але повільніше.

### Перевірка збереження даних (persistence)

```bash
docker compose restart db          # перезапуск контейнера БД
curl localhost:8000/orders/1       # дані на місці
docker compose down && docker compose up -d   # навіть повне перестворення контейнерів
curl localhost:8000/orders/1       # дані на місці, бо лежать у volume pgdata
```

Дані видаляються лише явно: `docker compose down -v`.

---

## Архітектура

**Стиль: модульний моноліт.** Один backend-застосунок, розділений на модулі з чіткими межами: кожен модуль має власні моделі, схеми, сервіс і роутер, а інші модулі звертаються до нього лише через публічні функції сервісного шару (не до його таблиць напряму). Це дає простоту розгортання й транзакційну цілісність на старті, а межі модулів є готовими лініями розрізу для виділення мікросервісів у наступних лабораторних.

### Діаграма контейнерів (C4, Container level)

```mermaid
flowchart LR
    client["Клієнт / Ресторан"]
    courierApp["Застосунок кур'єра"]

    subgraph docker["Docker Compose"]
        subgraph api["Globus API · FastAPI"]
            orders["orders"]
            restaurants["restaurants"]
            couriers["couriers"]
            customers["customers"]
            orders --> restaurants
            orders --> couriers
            orders --> customers
        end
        db[("PostgreSQL + PostGIS")]
        pgadmin["pgAdmin"]
    end

    client -- "REST / JSON" --> api
    courierApp -- "PUT location" --> api
    api -- "asyncpg" --> db
    pgadmin --> db
```

### Модель даних

```mermaid
erDiagram
    CUSTOMER ||--o{ ORDER : places
    RESTAURANT ||--o{ MENU_ITEM : has
    RESTAURANT ||--o{ ORDER : receives
    COURIER |o--o{ ORDER : delivers
    ORDER ||--|{ ORDER_ITEM : contains
    MENU_ITEM ||--o{ ORDER_ITEM : "snapshot of"

    CUSTOMER {
        int id PK
        string name
        string phone UK
    }
    RESTAURANT {
        int id PK
        string name
        string address
        float lat
        float lng
        bool is_active
    }
    MENU_ITEM {
        int id PK
        int restaurant_id FK
        string name
        decimal price
        bool is_available
    }
    COURIER {
        int id PK
        string name
        string phone UK
        enum status
        float lat
        float lng
        timestamp location_updated_at
    }
    ORDER {
        int id PK
        int customer_id FK
        int restaurant_id FK
        int courier_id FK
        enum status
        string delivery_address
        decimal total_amount
    }
    ORDER_ITEM {
        int id PK
        int order_id FK
        int menu_item_id FK
        string name
        decimal unit_price
        int quantity
    }
```

Рішення щодо даних:
- `order_items` зберігає **знімок** назви й ціни: зміна меню не змінює історію замовлень.
- Сума замовлення рахується **на сервері** з цін у БД, клієнту не довіряємо.
- Геопошук через PostGIS: координати в колонках `lat/lng`, над виразом `geography`-точки побудовано **GiST-індекси** (`ix_restaurants_location`, `ix_couriers_location`).

### Статусна машина замовлення

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> ACCEPTED
    CREATED --> CANCELLED
    ACCEPTED --> COOKING
    ACCEPTED --> CANCELLED
    COOKING --> READY
    READY --> PICKED_UP : лише з призначеним кур'єром
    PICKED_UP --> DELIVERED
    DELIVERED --> [*]
    CANCELLED --> [*]
```

Недопустимий перехід повертає `409 Conflict`. Кур'єра можна призначити в статусах ACCEPTED / COOKING / READY. При DELIVERED або CANCELLED кур'єр автоматично звільняється.

---

## API

Повна інтерактивна специфікація: **http://localhost:8000/docs**.

| Метод | Endpoint | Опис |
|---|---|---|
| POST | `/customers` | Реєстрація клієнта |
| GET | `/customers/{id}` | Дані клієнта |
| POST | `/restaurants` | Створення ресторану |
| GET | `/restaurants?lat=&lng=&radius_m=` | Список або **геопошук** ресторанів поруч (з відстанню) |
| GET / PATCH | `/restaurants/{id}` | Отримання / оновлення ресторану |
| POST / GET | `/restaurants/{id}/menu` | Додавання страви / меню ресторану |
| PATCH | `/menu-items/{id}` | Оновлення страви (ціна, доступність) |
| POST | `/orders` | **Створення замовлення** з валідацією та розрахунком суми |
| GET | `/orders?customer_id=&status=` | Список замовлень з фільтрами й пагінацією |
| GET | `/orders/{id}` | Замовлення з позиціями |
| PATCH | `/orders/{id}/status` | **Зміна статусу** через статусну машину |
| POST | `/orders/{id}/assign-courier` | **Призначення найближчого вільного кур'єра** |
| POST | `/couriers` | Реєстрація кур'єра |
| GET | `/couriers/{id}` | Дані кур'єра |
| PUT | `/couriers/{id}/location` | **Оновлення геопозиції** |
| PATCH | `/couriers/{id}/status` | Вихід на лінію (AVAILABLE) / завершення зміни (OFFLINE) |
| GET | `/health` | Перевірка стану сервісу та БД |

**Коди відповідей:** `200`/`201` успіх; `400` некоректний запит; `404` ресурс не знайдено; `409` конфлікт стану (недопустимий перехід статусу, кур'єр уже призначений, дублікат телефону); `422` невалідні дані або порушення бізнес-правила (страва з іншого ресторану, ресторан неактивний).

Формат бізнес-помилки:
```json
{"error": {"code": "conflict", "message": "Cannot change order status from CREATED to READY"}}
```

### Демо-сценарій (curl)

```bash
# Ресторани поруч з точкою
curl "localhost:8000/restaurants?lat=50.445&lng=30.52&radius_m=3000"

# Створити замовлення
curl -X POST localhost:8000/orders -H "Content-Type: application/json" -d '{
  "customer_id": 1, "restaurant_id": 1,
  "delivery_address": "вул. Прикладна, 1", "delivery_lat": 50.44, "delivery_lng": 30.51,
  "items": [{"menu_item_id": 1, "quantity": 2}, {"menu_item_id": 2, "quantity": 1}]
}'

# Прийняти й призначити кур'єра
curl -X PATCH localhost:8000/orders/1/status -H "Content-Type: application/json" -d '{"status":"ACCEPTED"}'
curl -X POST  localhost:8000/orders/1/assign-courier

# Кур'єр надсилає координати
curl -X PUT localhost:8000/couriers/1/location -H "Content-Type: application/json" -d '{"lat":50.446,"lng":30.521}'
```

---

## Піковий сценарій навантаження (High-Load Scenario)

**Обідній пік (12:00–14:00).** Одночасно активні ~5 000 кур'єрів, кожен надсилає `PUT /couriers/{id}/location` кожні 3–5 с, тобто **≈1 000–1 700 записів/с** лише від геолокації. Паралельно хвиля `POST /orders` і `POST /orders/{id}/assign-courier` (геопошук найближчого кур'єра з блокуванням рядка), а клієнти періодично опитують `GET /orders/{id}`, щоб побачити статус.

Найбільш ресурсоємна комбінація: інтенсивний потік записів у таблицю `couriers` + конкурентні геозапити з блокуванням до тієї ж таблиці.

---

## Аналіз вузьких місць (Bottleneck Analysis)

### 1. Оновлення геопозиції кур'єрів: `PUT /couriers/{id}/location`

- **Причина.** Кожне оновлення є транзакцією UPDATE у PostgreSQL: запис у WAL, fsync при коміті, створення нової версії рядка (MVCC). Через MVCC оновлюються також **усі індекси** таблиці, включно з GiST-індексом геолокації, який дорожчий за B-tree. Мертві версії рядків накопичуються швидше, ніж їх прибирає autovacuum (table bloat). Кожен запит займає з'єднання з пулу (у нас 10 + 5 overflow).
- **Симптоматика.** Зростання p99 latency для всіх ендпоінтів (вони ділять той самий пул з'єднань і диск), помилки очікування з'єднання (`QueuePool limit ... timeout`, Connection Pool Exhaustion), високий I/O Wait на сервері БД, падіння throughput при зростанні кількості кур'єрів.

### 2. Призначення кур'єра: `POST /orders/{id}/assign-courier`

- **Причина.** Геопошук + блокування рядка `FOR UPDATE SKIP LOCKED` у тій самій таблиці, яку постійно оновлює пункт 1 (Lock Contention). Під час піку багато замовлень з одного району конкурують за тих самих найближчих кур'єрів: запити пропускають заблоковані рядки й беруть дальших кандидатів, а коли кандидати закінчуються, отримують `409`. Сам геозапит з KNN-сортуванням навантажує CPU БД, а його результат швидко застаріває, бо координати змінюються кожні кілька секунд.
- **Симптоматика.** Зростання частки відповідей `409 No available couriers` при фактично вільних кур'єрах далі від ресторану, зростання CPU БД, збільшення тривалості транзакцій і p99 latency для цього ендпоінта.

### 3. Опитування статусу замовлення: `GET /orders/{id}`

- **Причина.** Клієнти дізнаються про зміну статусу через polling (запит кожні кілька секунд), що множить кількість читань на кількість активних замовлень, хоча статус змінюється рідко. Кожен запит виконує 2 SQL-запити (замовлення + позиції через `selectinload`); без явного eager loading це був би класичний N+1 (у коді заборонено через `lazy="raise"`). Кешу немає, тому кожне читання йде в БД.
- **Симптоматика.** RPS на читання росте лінійно з кількістю активних замовлень, конкуренція за пул з'єднань з операціями запису, зростання latency для всіх користувачів без реальної зміни даних.

### 4. Геопошук ресторанів: `GET /restaurants?lat=&lng=`

- **Причина.** Найпопулярніший запит клієнтів (відкриття застосунку). Обчислення `ST_Distance` для кожного кандидата в радіусі; з великим радіусом у щільному місті індекс повертає багато рядків. Результати однакові для сусідніх точок, але щоразу перераховуються.
- **Симптоматика.** Зростання CPU БД, деградація p95/p99 при великих `radius_m`.

**Напрями оптимізації на наступні етапи:** зберігання актуальних координат кур'єрів у Redis (GEOADD / GEOSEARCH) з періодичним скиданням у БД; кешування меню та результатів геопошуку; асинхронна обробка через чергу повідомлень; заміна polling на WebSocket / SSE; горизонтальне масштабування API за балансувальником; read-репліки PostgreSQL.

---

## Структура проєкту

```
app/
  core/            конфігурація, підключення до БД, обробка помилок, геохелпери
  modules/
    customers/     клієнти
    restaurants/   ресторани, меню, геопошук
    couriers/      кур'єри, геолокація, резервування кур'єра
    orders/        замовлення, статусна машина, призначення кур'єра
  main.py          збирання застосунку
  seed.py          демо-дані
migrations/        міграції Alembic (схема БД, PostGIS, індекси)
nginx/             конфіг балансувальника (round-robin, без sticky sessions)
scripts/           PowerShell-скрипти перевірки cross-instance консистентності та failover
Dockerfile
docker-compose.yml
```

Кожен модуль: `models.py` (ORM), `schemas.py` (валідація Pydantic), `service.py` (бізнес-логіка), `router.py` (HTTP-шар).

---

## Розподіл відповідальності

| Компонент | Заньковський В | Бренькач Д |
|---|----------------|------------|
| Модулі `restaurants`, `customers` | **R**          | C          |
| Модуль `orders`, статусна машина | **R**          | C          |
| Обробка помилок, валідація, OpenAPI | **R**          | C          |
| Модуль `couriers`, геопошук, призначення кур'єра | C              | **R**      |
| Схема БД, міграції, індекси | C              | **R**      |
| Docker / docker-compose, відтворюваність | C              | **R**      |
| Архітектурна схема, аналіз вузьких місць | **R**          | **R**      |
| ЛР2: stateless, аудит стану, два екземпляри, сервіс `migrate` | **R**          | C          |
| ЛР3: HAProxy, health checks, інкапсуляція пулу | C              | **R**      |
| ЛР3: експерименти з алгоритмами, відмовою вузла, scale-out | C              | **R**      |
| ЛР4: кеш Redis, Cache-Aside, схема ключів, інвалідація | C              | **R**      |
| ЛР4: fallback, захист від stampede, експерименти | C              | **R**      |
| ЛР5: k6-сценарії, оркестратор, звіт і Performance Baseline | **R**          | C          |
| ЛР6: топологія Primary / Replica, конфігурація реплікації | C              | **R**      |
| ЛР6: Read/Write Separation, Read-Your-Own-Writes (LSN), Read-Only mode | C              | **R**      |
| ЛР6: експерименти lag / failover / Read Scaling | C              | **R**      |
| ЛР7: Shard Router, virtual buckets, consistent hashing | C              | **R**      |
| ЛР7: scatter-gather, Saga, експерименти Hot Shard / Cross-Shard / k6 | C              | **R**      |
| Code review | **R**          | **R**      |

**R** — відповідальний виконавець, **C** — консультує та переглядає код.


---

## Лабораторна робота № 2: Stateless-архітектура та винесення стану

Мета: підготувати backend до горизонтального масштабування: будь-який instance може обробити будь-який запит, а втрата instance не призводить до втрати даних.

### 1. Звіт про аудит стану (State Audit)

Проаналізовано весь код `app/` (модулі, `core`, `main.py`, `seed.py`) на наявність статичних змінних, in-memory колекцій, локальних кешів, блокувань, лічильників і файлових сесій.

| Елемент у коді | Де | Категорія | Рішення |
|---|---|---|---|
| `engine`, `SessionLocal` (пул з'єднань) | `core/database.py` | **Ephemeral / Local Safe** | Пул з'єднань це інфраструктура процесу, бізнес-даних не містить. Кожен instance має власний пул (10+5), разом 30 з'єднань, що менше за `max_connections=100` у PostgreSQL |
| `settings` (конфіг) | `core/config.py` | **Ephemeral / Local Safe** | Незмінний після старту, береться зі змінних оточення. Додано `instance_id` лише для ідентифікації вузла |
| `ALLOWED_TRANSITIONS`, `ASSIGNABLE_STATUSES`, `COURIER_CANDIDATES_LIMIT` | `orders/service.py`, `couriers/service.py` | **Ephemeral / Local Safe** | Константи (лише читаються), однакові в усіх instances, бо це та сама кодова база |
| `AsyncSession` на запит | `core/database.py::get_session` | **Ephemeral / Local Safe** | Створюється через `Depends` на один запит і закривається. Між запитами нічого не живе |
| Замовлення, позиції, клієнти, ресторани, меню | PostgreSQL | **Shared / Externalized** | Уже зберігається в зовнішній БД (primary DB) |
| Статус і геопозиція кур'єра | PostgreSQL (`couriers`) | **Shared / Externalized** | Те саме. Резервування кур'єра через `FOR UPDATE SKIP LOCKED` це **блокування на рівні БД**, а не в пам'яті процесу, тому працює між instances |
| Блокування замовлення при зміні статусу / призначенні кур'єра | `SELECT ... FOR UPDATE` | **Shared / Externalized** | Розподілений lock через БД (а не `asyncio.Lock`) |
| Сесії користувачів, авторизація | немає | n/a | API не має сесій: кожен запит самодостатній (`customer_id` тощо передаються в тілі). Sticky sessions не потрібні |
| Критичні stateful-залежності (module-level dict/list, кеші, локальні лічильники, файли) | не знайдено | **Critical Stateful Dependencies** | Не виявлено, усувати нічого |

**Перелік усунених залежностей / прихованої affinity** (знайдено при аудиті та виправлено):

1. **Міграції в кожному контейнері.** `CMD` образу виконував `alembic upgrade head` при старті. З двома instances обидва запускали б міграції одночасно (гонка за `alembic_version`). *Виправлено:* міграції винесено в одноразовий сервіс `migrate`, instances стартують після `service_completed_successfully`.
2. **Read-modify-write статусу кур'єра** (`PATCH /couriers/{id}/status`). Було `SELECT` + перевірка `BUSY` у Python + `UPDATE`. Це прихована залежність від того, що між читанням і записом ніхто інший стан не змінить, що з кількома instances хибно: інший вузол міг призначити кур'єра на замовлення (BUSY), а ми перезаписали б статус на AVAILABLE, і кур'єр отримав би друге замовлення. *Виправлено:* перевірка і запис виконуються одним атомарним `UPDATE ... WHERE status != 'BUSY' RETURNING`.
3. **Прив'язка до одного порту/процесу.** Один сервіс `app` з прямою публікацією порту 8000. *Виправлено:* два однакові instances за nginx (round-robin, без `ip_hash` / cookie), порт 8000 тепер належить балансувальнику.

### 2. Stateless Request Flow: «призначення кур'єра» (`POST /orders/{id}/assign-courier`)

```mermaid
sequenceDiagram
    participant C as Клієнт
    participant LB as nginx (round-robin)
    participant A as Instance app-1 або app-2
    participant DB as PostgreSQL

    C->>LB: POST /orders/42/assign-courier
    LB->>A: проксі (X-Instance-ID додає instance)
    A->>DB: BEGIN + SELECT order FOR UPDATE - читаємо контекст і блокуємо замовлення
    A->>DB: SELECT ресторан - координати
    A->>DB: SELECT найближчого AVAILABLE кур'єра FOR UPDATE SKIP LOCKED
    A->>DB: UPDATE couriers SET status=BUSY + UPDATE orders SET courier_id
    A->>DB: COMMIT - атомарно
    A-->>C: 200 OrderRead + X-Instance-ID
    Note over A: Сесія закрита - у пам'яті процесу нічого не лишилось
```

- **Вхід:** `order_id` у шляху. Токенів/сесій немає, весь контекст береться з БД.
- **Читання контексту зі shared storage:** замовлення, ресторан, кандидати-кур'єри.
- **Атомарні зміни:** одна транзакція (зміна кур'єра + замовлення). Якщо instance падає до `COMMIT`, PostgreSQL відкочує транзакцію, часткового стану немає.
- **Відсутність залишкових мутацій:** жодних глобальних змінних, кешів чи локальних блокувань. `AsyncSession` живе лише в межах запиту.

### 3. Мульти-екземплярне розгортання та ідентифікація

- Два контейнери з **одного образу**: `app1` (`INSTANCE_ID=app-1`) і `app2` (`INSTANCE_ID=app-2`). Відрізняються лише змінною оточення.
- Кожна відповідь (включно з помилками) містить заголовок **`X-Instance-ID`** (middleware у `app/main.py`). Якщо змінна не задана, використовується hostname контейнера.
- nginx: `upstream` з двох вузлів, round-robin, **без sticky sessions**. При недоступності вузла запит прозоро повторюється на іншому (`proxy_next_upstream error timeout`).

### 4. Оновлена архітектурна схема (C4, Component/Container level)

```mermaid
flowchart LR
    client["Клієнт / Ресторан"]
    courierApp["Застосунок кур'єра"]

    subgraph docker["Docker Compose"]
        lb["nginx<br/>load balancer<br/>(round-robin, без sticky)"]

        subgraph i1["Instance app-1 (stateless)"]
            a1["Globus API<br/>orders · restaurants<br/>couriers · customers"]
        end
        subgraph i2["Instance app-2 (stateless)"]
            a2["Globus API<br/>orders · restaurants<br/>couriers · customers"]
        end

        migrate["migrate<br/>(одноразово: alembic)"]
        db[("PostgreSQL + PostGIS<br/>єдине джерело стану:<br/>дані, статуси, блокування")]
        pgadmin["pgAdmin"]
    end

    client -- "REST / JSON" --> lb
    courierApp -- "PUT location" --> lb
    lb --> a1
    lb --> a2
    a1 -- "asyncpg" --> db
    a2 -- "asyncpg" --> db
    migrate --> db
    pgadmin --> db
```

### 5. Інструкція: локальне розгортання та перевірка

```powershell
docker compose up -d --build        # db, migrate, app1, app2, lb, pgadmin
docker compose ps                   # app1 і app2 мають бути healthy
docker compose exec app1 python -m app.seed   # (необов'язково) демо-дані
```

**Автоматичні перевірки (PowerShell):**

```powershell
.\scripts\test_cross_instance.ps1          # POST->app-1, GET->app-2, PATCH->app-2, GET->app-1 + розподіл через LB
.\scripts\test_failover.ps1                # зупинка app-1 посеред сценарію (docker compose stop)
.\scripts\test_failover.ps1 -Mode kill     # аварійно (SIGKILL)
```

Якщо PowerShell забороняє запуск скриптів: `Set-ExecutionPolicy -Scope Process Bypass`.

**Ручна перевірка cross-instance консистентності (cURL).** Порт 8001 це app-1, 8002 це app-2 (у PowerShell використовуйте `curl.exe`, а в JSON екрануйте лапки або беріть дані з файлу `-d "@order.json"`):

```bash
# 1) створити замовлення на instance 1
curl -i -X POST localhost:8001/orders -H "Content-Type: application/json" -d '{
  "customer_id": 1, "restaurant_id": 1, "delivery_address": "вул. Прикладна, 1",
  "delivery_lat": 50.44, "delivery_lng": 30.51,
  "items": [{"menu_item_id": 1, "quantity": 2}]}'          # X-Instance-ID: app-1

# 2) прочитати на instance 2
curl -i localhost:8002/orders/1                              # X-Instance-ID: app-2, статус CREATED

# 3) змінити статус на instance 2
curl -i -X PATCH localhost:8002/orders/1/status -H "Content-Type: application/json" -d '{"status":"ACCEPTED"}'

# 4) прочитати на instance 1: бачить зміну, зроблену instance 2
curl -i localhost:8001/orders/1                              # X-Instance-ID: app-1, статус ACCEPTED

# 5) через балансувальник: заголовок чергується
curl -si localhost:8000/orders/1 | findstr /i "X-Instance-ID"
```

**Сценарій втрати instance вручну:**

```powershell
docker compose kill app1                  # аварійна зупинка app-1 (або: docker compose stop app1)
curl.exe -i localhost:8000/orders/1       # відповідає app-2, дані на місці
curl.exe -i -X PATCH localhost:8000/orders/1/status -H "Content-Type: application/json" -d "{\"status\":\"COOKING\"}"
docker compose start app1
curl.exe -i localhost:8001/orders/1       # app-1 одразу бачить актуальний стан
```

Нюанси: після зупинки вузла перший запит може тривати до `proxy_connect_timeout` (2 с), потім nginx на 10 с виводить вузол з ротації. Запит, який саме виконувався на вбитому вузлі, може завершитись помилкою `502`: клієнт має його повторити. Завдяки транзакціям (все або нічого) часткових змін у БД не лишається.

### 6. Відповіді для теоретичного опитування

- **Stateless це не «немає даних».** Дані є й критично важливі, але вони живуть поза процесом (у PostgreSQL). Stateless означає, що *процес* не зберігає між запитами нічого, від чого залежить коректність: його можна замінити, перезапустити чи розмножити.
- **Прихована affinity** це ситуація, коли система «працює», доки запити одного клієнта потрапляють на один вузол: локальний кеш, `dict` із сесіями, `asyncio.Lock`, файл на диску, лічильник у пам'яті, sticky-cookie балансувальника. Ризики: різні відповіді різних вузлів, втрата стану при рестарті, дубль обробки, неможливість зменшити/збільшити кількість вузлів. Виявляється саме тестом, де запити свідомо розкидані по різних instances (наш `test_cross_instance`).
- **Консистентність.** Усі instances читають і пишуть в одну PostgreSQL: консистентність забезпечується транзакціями, `SELECT ... FOR UPDATE` та атомарними `UPDATE ... WHERE` (приклад: виправлення `set_status`).
- **Вузьке місце, яке з'являється.** Stateless-шар масштабується горизонтально, але БД стає єдиною точкою (див. напрями оптимізації вище: Redis, репліки, черги).

---

## Лабораторна робота № 3: Горизонтальне масштабування та балансування навантаження

Мета: пул із кількох stateless-екземплярів за єдиною точкою входу, порівняння алгоритмів балансування, автоматичне виключення несправних вузлів і аналіз того, що стає вузьким місцем після масштабування.

### 1. Що змінено порівняно з ЛР2

| Було (ЛР2) | Стало (ЛР3) | Навіщо |
|---|---|---|
| Nginx | **HAProxy 2.8** | Безкоштовний Nginx має лише пасивні health checks. HAProxy має **активні** (сам опитує `/health`), сторінку статистики та всі потрібні алгоритми |
| 2 instances | **3 instances** (`app1`–`app3`) з одного образу | Експеримент 1 / 2 / 3 |
| Instances доступні з хоста на 8001/8002 | Портів назовні **немає** (`expose`, а не `ports`) | Інкапсуляція: клієнт бачить лише балансувальник |
| `/health` при недоступній БД падав із 500 | `/health` повертає **503 degraded** | Балансувальник виключає деградований вузол з пулу |
| — | `ARTIFICIAL_DELAY_MS` | Симуляція повільного вузла для порівняння алгоритмів |
| — | Ліміт **0.5 CPU** на instance (`APP_CPUS`) | Кожен instance як «невеликий сервер», щоб ефект масштабування був помітний |

### 2. Архітектура: єдина точка входу та upstream-пул

```mermaid
flowchart LR
    client["Клієнти"]

    subgraph host["Хост: відкриті порти"]
        p8000[":8000 API"]
        p8404[":8404 статистика"]
    end

    subgraph net["Внутрішня мережа Docker backend · недоступна ззовні"]
        lb["HAProxy · балансувальник"]
        subgraph pool["Upstream-пул globus_api"]
            a1["app-1 · 0.5 CPU"]
            a2["app-2 · 0.5 CPU"]
            a3["app-3 · 0.5 CPU"]
        end
        db[("PostgreSQL + PostGIS")]
    end

    client --> p8000 --> lb
    p8404 --> lb
    lb -- "запити" --> a1
    lb -- "запити" --> a2
    lb -- "запити" --> a3
    lb -. "GET /health кожні 2 с" .-> pool
    a1 --> db
    a2 --> db
    a3 --> db
```

Конфігурація балансувальника: [`haproxy/haproxy.cfg`](haproxy/haproxy.cfg). Клієнт взаємодіє лише з `localhost:8000`; адреси `app1`–`app3` існують тільки всередині мережі Docker.

### 3. Алгоритми балансування

| Алгоритм | Як обирається вузол | Коли доречний | Слабке місце | Для Globus |
|---|---|---|---|---|
| **Round Robin** | По черзі | Однакові вузли, короткі запити однакової вартості | Не враховує завантаження: повільний вузол отримує стільки ж, скільки швидкий | Базовий варіант |
| **Least Connections** | Вузол з найменшою кількістю активних з'єднань | Запити різної тривалості, вузли різної швидкості | Трохи дорожчий для балансувальника; неточний для дуже коротких запитів | **Обраний** для продакшену: призначення кур'єра й геопошук мають різну вартість |
| **Weighted Round Robin** | По черзі пропорційно вагам | Різні за потужністю сервери | Ваги статичні, не реагують на деградацію | Корисний при неоднорідних вузлах |
| **IP Hash** (`balance source`) | Хеш IP клієнта | Потрібна прив'язка клієнта до вузла (локальний кеш, WebSocket) | За NAT чи проксі всі клієнти мають один IP і потрапляють на один вузол | **Не потрібен**: система stateless (ЛР2), прив'язка лише шкодить рівномірності |

Live-переключення без зупинки сервісу (HAProxy перечитує конфігурацію за сигналом HUP; старі з'єднання дообслуговуються):

```bash
python3 scripts/lb_switch.py leastconn
python3 scripts/lb_switch.py weighted --weights 3,1,1
python3 scripts/lb_switch.py source
python3 scripts/lb_switch.py roundrobin
```

Розподіл запитів по Instance ID видно у відповідях (`X-Instance-ID`), у звіті навантажувального тесту і наживо на http://localhost:8404:

```bash
for i in {1..9}; do curl -s -D - -o /dev/null localhost:8000/health | grep -i x-instance-id; done
python3 scripts/load_test.py -c 20 -d 15
```

#### Результати порівняння (`python3 scripts/exp_algorithms.py`)

<!-- RESULTS:algorithms -->
### A. Розподіл запитів при рівноправних вузлах

Навантаження: 30 клієнтів, 20 с на кожен алгоритм.

| Конфігурація | Запитів | RPS | p50, мс | p95, мс | p99, мс | Помилки | Розподіл по вузлах |
|---|---|---|---|---|---|---|---|
| roundrobin (Round Robin) | 14838 | 740.7 | 14 | 135 | 313 | 0 | app-1: 4946 (33%), app-2: 4946 (33%), app-3: 4946 (33%) |
| weighted (Weighted Round Robin) | 13016 | 646.6 | 27 | 112 | 204 | 0 | app-1: 7810 (60%), app-2: 2603 (20%), app-3: 2603 (20%) |
| source (IP Hash) | 10690 | 534.0 | 70 | 103 | 190 | 0 | app-2: 10690 (100%) |
| leastconn (Least Connections) | 26581 | 1328.0 | 11 | 68 | 89 | 0 | app-1: 8482 (32%), app-2: 8273 (31%), app-3: 9826 (37%) |

### B. Асиметричне навантаження: app2 з затримкою 300 мс

| Конфігурація | Запитів | RPS | p50, мс | p95, мс | p99, мс | Помилки | Розподіл по вузлах |
|---|---|---|---|---|---|---|---|
| roundrobin | 5598 | 275.8 | 3 | 306 | 457 | 0 | app-1: 1877 (34%), app-2: 1843 (33%), app-3: 1878 (34%) |
| leastconn | 22728 | 1122.7 | 9 | 75 | 308 | 0 | app-1: 11042 (49%), app-2: 655 (3%), app-3: 11031 (49%) |

Least Connections проти Round Robin: RPS 1122.7 проти 275.8 (+307%), p99 308 мс проти 457 мс. Частка запитів на повільний app2: 3% проти 33%.
<!-- /RESULTS:algorithms -->

**Як читати результати.** При рівноправних вузлах Round Robin і Least Connections дають рівномірний розподіл (~33% на вузол), Weighted RR із вагами 3:1:1 ділить 60/20/20, а IP Hash відправляє **всі** запити на один вузол, бо всі тестові запити йдуть з одного IP. При асиметричному навантаженні Round Robin продовжує слати третину запитів на повільний app-2: ці запити довго чекають, і саме вони визначають p99 та знижують загальний RPS. Least Connections помічає, що на app-2 накопичуються незавершені з'єднання, і відправляє туди значно менше запитів, тому p99 і пропускна здатність системи кращі.

### 4. Health Check та відмовостійкість

Endpoint `GET /health` перевіряє з'єднання з БД (таймаут 2 с): `200 ok`, якщо вузол готовий, і `503 degraded`, якщо БД недоступна.

| Механізм | Налаштування в `haproxy.cfg` | Що робить |
|---|---|---|
| Активний health check | `option httpchk GET /health`, `inter 2s fall 3 rise 2`, `timeout check 5s` | HAProxy сам опитує кожен вузол кожні 2 с; 3 невдачі поспіль виключають вузол, 2 успіхи повертають |
| Пасивний health check | `observe layer4 error-limit 5 on-error mark-down` | Збої з'єднання на реальному трафіку теж виводять вузол з пулу (до ЛР6 було `layer7`, див. розділ ЛР6, п. 8) |
| Повтор запиту | `retries 3`, `option redispatch`, `retry-on conn-failure empty-response response-timeout` | Запит, що не дійшов до вузла чи обірвався без відповіді, автоматично йде на інший вузол |
| Динамічний DNS | `resolvers docker` | Перестворений контейнер з новою IP-адресою коректно повертається в пул |

`timeout check 5s` і `fall 3` підібрано так, щоб завантажений, але живий вузол не «мерехтів» (flapping): під піковим навантаженням `/health` відповідає повільніше, і надто суворі пороги виключали б здорові вузли.

#### Відмова вузла під навантаженням (`python3 scripts/exp_failover.py`)

Безперервне навантаження через балансувальник 30 с; на 5-й секунді `app2` зупиняється, на 15-й запускається знову.

<!-- RESULTS:failover_stop -->
### Відмова вузла (stop app2)

| Секунда | Подія | Обслужили (app-1 / app-2 / app-3) | Помилки клієнта | Стан пулу в HAProxy |
|---|---|---|---|---|
| 0 |  | 254 / 253 / 253 | 0 | app1=UP app2=UP app3=UP |
| 1 |  | 252 / 253 / 253 | 0 | app1=UP app2=UP app3=UP |
| 2 |  | 374 / 373 / 373 | 0 | app1=UP app2=UP app3=UP |
| 3 |  | 269 / 269 / 270 | 0 | app1=UP app2=UP app3=UP |
| 4 |  | 247 / 249 / 248 | 0 | app1=UP app2=UP app3=UP |
| 5 | stop app2 | 436 / 76 / 434 | 0 | app1=UP app2=DOWN app3=UP |
| 6 |  | 446 / 0 / 446 | 0 | app1=UP app2=DOWN app3=UP |
| 7 |  | 385 / 0 / 385 | 0 | app1=UP app2=DOWN app3=UP |
| 8 |  | 482 / 0 / 482 | 0 | app1=UP app2=DOWN app3=UP |
| 9 |  | 467 / 0 / 468 | 0 | app1=UP app2=DOWN app3=UP |
| 10 |  | 437 / 0 / 436 | 0 | app1=UP app2=MAINT app3=UP |
| 11 |  | 496 / 0 / 496 | 0 | app1=UP app2=MAINT app3=UP |
| 12 |  | 380 / 0 / 380 | 0 | app1=UP app2=MAINT app3=UP |
| 13 |  | 470 / 0 / 470 | 0 | app1=UP app2=MAINT app3=UP |
| 14 |  | 509 / 0 / 509 | 0 | app1=UP app2=MAINT app3=UP |
| 15 | start app2 | 325 / 0 / 325 | 0 | app1=UP app2=MAINT app3=UP |
| 16 |  | 509 / 0 / 509 | 0 | app1=UP app2=MAINT app3=UP |
| 17 |  | 457 / 0 / 457 | 0 | app1=UP app2=DOWN app3=UP |
| 18 |  | 388 / 0 / 388 | 0 | app1=UP app2=DOWN app3=UP |
| 19 |  | 570 / 0 / 570 | 0 | app1=UP app2=DOWN app3=UP |
| 20 |  | 417 / 136 / 417 | 0 | app1=UP app2=UP app3=UP |
| 21 |  | 285 / 285 / 285 | 0 | app1=UP app2=UP app3=UP |
| 22 |  | 342 / 341 / 342 | 0 | app1=UP app2=UP app3=UP |
| 23 |  | 322 / 322 / 322 | 0 | app1=UP app2=UP app3=UP |
| 24 |  | 454 / 455 / 454 | 0 | app1=UP app2=UP app3=UP |
| 25 |  | 450 / 450 / 450 | 0 | app1=UP app2=UP app3=UP |
| 26 |  | 336 / 335 / 336 | 0 | app1=UP app2=UP app3=UP |
| 27 |  | 323 / 324 / 323 | 0 | app1=UP app2=UP app3=UP |
| 28 |  | 463 / 462 / 463 | 0 | app1=UP app2=UP app3=UP |
| 29 |  | 326 / 327 / 327 | 0 | app1=UP app2=UP app3=UP |

Усього запитів: 28652, успішних: 28652, помилок 5xx: 0, мережевих помилок: 0.
<!-- /RESULTS:failover_stop -->

Аварійний варіант (`docker compose kill`, SIGKILL): `python3 scripts/exp_failover.py --kill`.

<!-- RESULTS:failover_kill -->
### Відмова вузла (kill app2)

| Секунда | Подія | Обслужили (app-1 / app-2 / app-3) | Помилки клієнта | Стан пулу в HAProxy |
|---|---|---|---|---|
| 0 |  | 370 / 370 / 369 | 0 | app1=UP app2=UP app3=UP |
| 1 |  | 323 / 323 / 324 | 0 | app1=UP app2=UP app3=UP |
| 2 |  | 326 / 326 / 325 | 0 | app1=UP app2=UP app3=UP |
| 3 |  | 301 / 302 / 303 | 0 | app1=UP app2=UP app3=UP |
| 4 |  | 456 / 455 / 455 | 0 | app1=UP app2=UP app3=UP |
| 5 | kill app2 | 487 / 60 / 486 | 0 | app1=UP app2=DOWN app3=UP |
| 6 |  | 474 / 0 / 474 | 0 | app1=UP app2=DOWN app3=UP |
| 7 |  | 439 / 0 / 440 | 0 | app1=UP app2=DOWN app3=UP |
| 8 |  | 552 / 0 / 552 | 0 | app1=UP app2=DOWN app3=UP |
| 9 |  | 357 / 0 / 357 | 0 | app1=UP app2=DOWN app3=UP |
| 10 |  | 533 / 0 / 533 | 0 | app1=UP app2=MAINT app3=UP |
| 11 |  | 564 / 0 / 565 | 0 | app1=UP app2=MAINT app3=UP |
| 12 |  | 306 / 0 / 304 | 0 | app1=UP app2=MAINT app3=UP |
| 13 |  | 605 / 0 / 605 | 0 | app1=UP app2=MAINT app3=UP |
| 14 |  | 438 / 0 / 438 | 0 | app1=UP app2=MAINT app3=UP |
| 15 | start app2 | 456 / 0 / 457 | 0 | app1=UP app2=MAINT app3=UP |
| 16 |  | 494 / 0 / 494 | 0 | app1=UP app2=MAINT app3=UP |
| 17 |  | 511 / 0 / 511 | 0 | app1=UP app2=DOWN app3=UP |
| 18 |  | 390 / 0 / 388 | 0 | app1=UP app2=DOWN app3=UP |
| 19 |  | 525 / 0 / 528 | 0 | app1=UP app2=DOWN app3=UP |
| 20 |  | 267 / 166 / 265 | 0 | app1=UP app2=UP app3=UP |
| 21 |  | 454 / 454 / 454 | 0 | app1=UP app2=UP app3=UP |
| 22 |  | 331 / 331 / 331 | 0 | app1=UP app2=UP app3=UP |
| 23 |  | 298 / 299 / 299 | 0 | app1=UP app2=UP app3=UP |
| 24 |  | 437 / 436 / 436 | 0 | app1=UP app2=UP app3=UP |
| 25 |  | 309 / 309 / 309 | 0 | app1=UP app2=UP app3=UP |
| 26 |  | 390 / 391 / 390 | 0 | app1=UP app2=UP app3=UP |
| 27 |  | 290 / 290 / 291 | 0 | app1=UP app2=UP app3=UP |
| 28 |  | 419 / 418 / 418 | 0 | app1=UP app2=UP app3=UP |
| 29 |  | 321 / 321 / 321 | 0 | app1=UP app2=UP app3=UP |

Усього запитів: 30096, успішних: 30096, помилок 5xx: 0, мережевих помилок: 0.
<!-- /RESULTS:failover_kill -->

Клієнт не отримує 5xx навіть при аварійному вбивстві вузла: запити, що потрапили на мертвий вузол, HAProxy повторює на живих (`retry-on`), а за кілька секунд health check повністю виключає вузол з пулу. Після запуску вузол повертається автоматично, щойно пройде 2 успішні перевірки.

Ручна демонстрація для захисту:

```bash
docker compose stop app2          # на http://localhost:8404 app2 стає червоним (DOWN)
python3 scripts/load_test.py      # помилок 0, трафік ділять app-1 і app-3
docker compose start app2         # через ~5 с app2 знову зелений (UP)
```

### 5. Scale-out: 1 / 2 / 3 instances (`python3 scripts/exp_scale.py`)

<!-- RESULTS:scale -->
### Scale-out: 1 / 2 / 3 екземпляри (Least Connections)

Навантаження: 40 клієнтів, 20 с, кожен екземпляр обмежено 0.5 CPU.

| Конфігурація | Запитів | RPS | p50, мс | p95, мс | p99, мс | Помилки | Розподіл по вузлах | Приріст RPS |
|---|---|---|---|---|---|---|---|---|
| 1 instance(s) | 10828 | 539.3 | 81 | 117 | 212 | 0 | app-1: 10828 (100%) | x1.00 |
| 2 instance(s) | 15085 | 748.2 | 37 | 102 | 277 | 0 | app-1: 7552 (50%), app-2: 7533 (50%) | x1.39 |
| 3 instance(s) | 16112 | 802.2 | 27 | 106 | 304 | 0 | app-1: 5510 (34%), app-2: 5005 (31%), app-3: 5597 (35%) | x1.49 |

CPU контейнерів у середині прогону:

| Екземплярів | CPU |
|---|---|
| 1 | app1: 49.62%, db: 21.41%, lb: 8.49%, pgadmin: 0.01% |
| 2 | app1: 48.87%, app2: 49.45%, db: 231.76%, lb: 20.59%, pgadmin: 0.04% |
| 3 | app1: 50.27%, app2: 50.30%, app3: 51.92%, db: 418.59%, lb: 43.14%, pgadmin: 0.02% |
<!-- /RESULTS:scale -->

### 6. Аналіз вузьких місць після масштабування

Масштабування compute-шару переносить навантаження на спільні компоненти. Для кожного кандидата оцінено, коли він стане наступним обмеженням:

| Компонент | Оцінка для Globus | Коли стане обмеженням |
|---|---|---|
| **Пул з'єднань з БД** | Кожен instance тримає до 15 з'єднань (10 + 5 overflow). 3 instances = 45, а `max_connections` у PostgreSQL = 100 | Уже при **7 instances** (105 з'єднань) нові instances отримуватимуть відмову в підключенні. Рішення: PgBouncer (пул з'єднань перед БД) або менший пул на instance |
| **CPU PostgreSQL** | Усі instances виконують геозапити в одній БД; її CPU видно у `docker stats` під час `exp_scale.py` | **Найімовірніше наступне вузьке місце**: коли CPU БД наближається до 100%, додавання instances перестає збільшувати RPS. Рішення: read-репліки для геопошуку, кешування меню та результатів пошуку (Redis) |
| **Блокування у спільному сховищі** | `FOR UPDATE SKIP LOCKED` при призначенні кур'єра та оновлення геопозиції пишуть в одну таблицю `couriers` | Під час піку більше instances означає більше паралельних транзакцій, які конкурують за ті самі рядки, і зростання частки відповідей 409. Масштабування API тут не допомагає. Рішення: координати кур'єрів у Redis (GEO), черга призначень |
| **CPU балансувальника** | HAProxy обробляє десятки тисяч запитів/с на одному ядрі; у наших тестах його CPU — одиниці відсотків | Стане обмеженням значно пізніше, ніж БД |
| **Network I/O** | Відповіді API невеликі (одиниці КБ), усе в одній мережі Docker | Не є обмеженням у цій конфігурації |

Висновок: масштабування backend-шару збільшує пропускну здатність, доки обмеженням є CPU самих instances. Після цього наступним вузьким місцем стає PostgreSQL — спершу її CPU та конкуренція за блокування в таблиці `couriers`, а при подальшому зростанні кількості instances — ліміт з'єднань. Тому наступні кроки оптимізації стосуються шару даних: кешування, репліки, винесення геопозиції кур'єрів у Redis.

### 7. Single Point of Failure: сам балансувальник

Зараз HAProxy — єдина точка відмови: якщо впаде контейнер `lb`, система недоступна, хоча всі instances живі.

| Підхід | Як працює | Плюси | Мінуси |
|---|---|---|---|
| **Keepalived / VRRP** | Два балансувальники (active + standby) ділять віртуальну IP-адресу. Standby стежить за active і при відмові за ~1–3 с забирає IP собі | Прозоро для клієнтів, швидке переключення | Потрібна мережа одного сегмента (L2), standby простоює |
| **DNS Round Robin** | Домен має кілька A-записів (по одному на балансувальник), клієнти розподіляються між ними | Просто, масштабується на кілька дата-центрів | DNS кешується (TTL), тож після відмови частина клієнтів ще довго йде на мертву адресу |
| **Хмарний балансувальник** (AWS ALB, GCP LB) | Провайдер сам забезпечує відмовостійкість балансувальника | Нічого не треба підтримувати | Залежність від провайдера, вартість |

Для продакшену Globus: дві пари HAProxy + Keepalived у кожному дата-центрі та DNS із кількома адресами дата-центрів поверх них.

### 8. Як відтворити всі експерименти

```bash
docker compose up -d --build
docker compose exec app1 python -m app.seed
python3 scripts/exp_algorithms.py     # ~3 хв
python3 scripts/exp_failover.py
python3 scripts/exp_failover.py --kill
python3 scripts/exp_scale.py          # ~2 хв
python3 scripts/update_readme.py      # вставляє результати з results/ у цей README
```

Результати кожного прогону також зберігаються в `results/*.md`.

---

## Лабораторна робота № 4: Розподілене кешування

Мета: розвантажити PostgreSQL (вузьке місце, виявлене в ЛР3) спільним для всіх екземплярів кешем Redis за паттерном Cache-Aside, з коректною інвалідацією і роботою без кешу при його відмові.

### 1. Що кешуємо і чому (аналіз read-intensive сценаріїв)

| Endpoint | Читання | Запис | Допустиме застарівання | Вартість запиту | Рішення |
|---|---|---|---|---|---|
| `GET /restaurants/{id}/menu` | дуже часто: кожен перегляд ресторану | рідко: ресторан змінює меню | секунди (скидається явно при зміні) | 2 SQL-запити | **Кешуємо**, TTL 5 хв + інвалідація |
| `GET /restaurants?lat=&lng=` | найчастіший: кожне відкриття застосунку | рідко: новий ресторан, зміна адреси | до 1 хв | геообчислення PostGIS | **Кешуємо** з округленням координат, TTL 1 хв |
| `GET /restaurants/{id}` | часто | дуже рідко | секунди (скидається явно) | 1 SQL-запит | **Кешуємо**, TTL 10 хв + інвалідація |
| `GET /orders/{id}` | часто (опитування статусу) | часто: статус змінюється кожні кілька хвилин | **неприпустиме**: клієнт має бачити актуальний статус | 2 SQL-запити | **Не кешуємо** |
| Геопозиція кур'єрів | рідше, ніж запис | 1 000+ записів/с | неприпустиме | — | **Не кешуємо**: кеш, що змінюється частіше, ніж читається, лише додає роботу |
| Ціни при `POST /orders` | — | — | **неприпустиме**: сума має бути точною | — | **Завжди з БД**, кеш не використовується |

### 2. Архітектура з кешувальним шаром

```mermaid
flowchart LR
    client["Клієнти"]
    subgraph net["Внутрішня мережа Docker"]
        lb["HAProxy"]
        subgraph pool["Upstream-пул"]
            a1["app-1"]
            a2["app-2"]
            a3["app-3"]
        end
        redis[("Redis · спільний кеш · 64 MB, allkeys-lru")]
        db[("PostgreSQL + PostGIS")]
    end
    client -- ":8000" --> lb
    lb --> a1
    lb --> a2
    lb --> a3
    a1 -- "1. GET key" --> redis
    a2 -- "1. GET key" --> redis
    a3 -- "1. GET key" --> redis
    a1 -. "2. при MISS" .-> db
    a2 -. "2. при MISS" .-> db
    a3 -. "2. при MISS" .-> db
```

Redis один на всі екземпляри, тому дані, закешовані одним екземпляром, одразу доступні іншим: перший запит обробив `app-1` з БД (MISS), а наступний на `app-2` вже отримує HIT.

Redis налаштовано саме як кеш, а не сховище: `--save "" --appendonly no` (на диск нічого не пишеться, після перезапуску кеш порожній і наповнюється з БД), `--maxmemory 64mb --maxmemory-policy allkeys-lru` (при заповненні пам'яті витісняються ключі, які найдовше не читали). Екземпляри **не залежать** від Redis у `docker-compose.yml`: без нього вони стартують і працюють напряму з БД.

### 3. Паттерн Cache-Aside

Реалізація: [`app/core/cache.py`](app/core/cache.py), функція `cache_aside`.

```mermaid
sequenceDiagram
    participant A as Екземпляр
    participant R as Redis
    participant DB as PostgreSQL
    A->>R: GET key
    alt Cache Hit
        R-->>A: дані
        Note over A: X-Cache: HIT, БД не чіпаємо
    else Cache Miss
        A->>R: SET key:lock NX (захист від stampede)
        A->>DB: SELECT ...
        DB-->>A: дані
        A->>R: SET key дані EX ttl
        Note over A: X-Cache: MISS
    else Redis недоступний
        A->>DB: SELECT ...
        Note over A: X-Cache: BYPASS, помилки немає
    end
```

Помилки бізнес-логіки (наприклад, 404 для неіснуючого ресторану) не кешуються.

### 4. Схема ключів і TTL

Шаблон: `globus:v1:<сутність>:<ідентифікатор>[:<параметри>]`. Префікс `globus` відділяє ключі проєкту, `v1` — версія формату даних (змінюється, якщо змінюється структура закешованого JSON, і старі ключі просто перестають читатися). Кожен параметр, що впливає на відповідь, входить у ключ, тому різні відповіді не можуть потрапити під один ключ.

| Ключ | Приклад | TTL | Інвалідація |
|---|---|---|---|
| `globus:v1:restaurant:{id}` | `globus:v1:restaurant:1` | 600 с | `PATCH /restaurants/{id}` |
| `globus:v1:menu:restaurant:{id}:available:{0\|1}` | `globus:v1:menu:restaurant:1:available:1` | 300 с | `POST /restaurants/{id}/menu`, `PATCH /menu-items/{id}` (обидва варіанти) |
| `globus:v1:nearby:gen:{n}:{hash}` | `globus:v1:nearby:gen:3:123dc0b2912cc7b3` | 60 с | збільшення покоління `n` при `POST /restaurants`, `PATCH /restaurants/{id}` |

**Геопошук.** Координати округлюються до 3 знаків (≈110 м), і з них разом з `radius_m` і `limit` будується рядок параметрів, а з нього хеш `sha1(...)[:16]`. Без округлення кожен клієнт мав би свій ключ, і кеш майже ніколи не спрацьовував би. Ціна рішення: відстань рахується від центру «квадрата» 110 м, що для списку ресторанів прийнятно.

**Чому покоління.** Новий ресторан може з'явитися в результатах пошуку з будь-якої точки, а перелічити всі такі ключі неможливо. Тому номер покоління входить у ключ: після зміни ресторанів він збільшується, нові запити шукають ключі з новим номером, а старі ключі самі зникають за TTL.

**TTL з розкидом ±10%** (функція `jittered`): ключі, створені одночасно, закінчуються в різний час, і БД не отримує сплеск промахів (захист від Cache Avalanche).

TTL — страховка, а не основний механізм свіжості: при зміні даних ключі скидаються явно, а TTL лише обмежує час, протягом якого можуть жити дані, якщо інвалідація з якоїсь причини не відбулася.

### 5. Інвалідація

| Операція | Що скидається |
|---|---|
| `POST /restaurants` | покоління геопошуку |
| `PATCH /restaurants/{id}` | картка ресторану + покоління геопошуку |
| `POST /restaurants/{id}/menu` | обидва варіанти меню цього ресторану |
| `PATCH /menu-items/{id}` | обидва варіанти меню ресторану, до якого належить страва |

Інвалідація виконується **після** коміту транзакції. Якщо скинути ключ до коміту, паралельний запит може встигнути прочитати з БД ще старі дані й закешувати їх знову. Залишається маленьке вікно, коли читання почалося до коміту, а запис у кеш стався після інвалідації; його закриває TTL.

### 6. Метрики та демонстрація

- Заголовок **`X-Cache: HIT | MISS | BYPASS`** у кожній кешованій відповіді.
- **`GET /cache/stats`**: спільні для всіх екземплярів лічильники hit / miss / bypass / invalidation і hit ratio.
- Логи: `docker compose logs -f app1 app2 app3 | grep cache` показують `HIT`, `MISS`, `INVALIDATE` з ідентифікатором екземпляра.
- `GET /health` показує `"cache": "ok"` або `"unavailable"`, але **код відповіді від кешу не залежить**: якби `/health` падав без Redis, HAProxy виключив би всі вузли одночасно, і відмова кешу поклала б увесь сервіс.

Демонстрація Hit / Miss / інвалідації одним скриптом:

```bash
python3 scripts/cache_demo.py
```

Або вручну:

```bash
curl -si localhost:8000/restaurants/1/menu | grep -iE "x-cache|x-instance"    # MISS
curl -si localhost:8000/restaurants/1/menu | grep -iE "x-cache|x-instance"    # HIT, інший екземпляр
curl -s -X PATCH localhost:8000/menu-items/1 -H "Content-Type: application/json" -d '{"price":"200.00"}'
curl -si localhost:8000/restaurants/1/menu | grep -iE "x-cache|x-instance"    # MISS, нова ціна
```

#### Холодний і гарячий запит (`python3 scripts/exp_cache_latency.py`)

<!-- RESULTS:cache_latency -->
Запити послідовні, через балансувальник, по 30 вимірювань.

| Сценарій | MISS p50, мс | MISS p95, мс | HIT p50, мс | HIT p95, мс | Прискорення (p50) |
|---|---|---|---|---|---|
| Меню ресторану `GET /restaurants/1/menu` | 3.9 | 13.3 | 1.6 | 2.6 | у 2.4 раза |
| Геопошук `GET /restaurants?lat=&lng=` (PostGIS) | 2.6 | 63.5 | 1.3 | 1.9 | у 2.1 раза |
<!-- /RESULTS:cache_latency -->

#### Захист від Cache Stampede (`python3 scripts/exp_stampede.py`)

<!-- RESULTS:stampede -->
50 одночасних запитів до холодного ключа геопошуку.

| Показник | Значення |
|---|---|
| Пішли в БД (MISS) | 1 |
| Дочекались кешу (HIT) | 49 |
| Без кешу (BYPASS) | 0 |
| Помилки | 0 |
| Розподіл по екземплярах | app-1: 17, app-2: 17, app-3: 16 |
<!-- /RESULTS:stampede -->

#### Відмова Redis під навантаженням (`python3 scripts/exp_cache_fallback.py`)

<!-- RESULTS:cache_fallback -->
Навантаження: 10 клієнтів, `/restaurants/1/menu`.

| Секунда | Подія | Запитів | HIT | MISS | BYPASS | Помилки | Затримка p50, мс |
|---|---|---|---|---|---|---|---|
| 0 |  | 1253 | 1252 | 1 | 0 | 0 | 3.4 |
| 1 |  | 2097 | 2097 | 0 | 0 | 0 | 2.9 |
| 2 |  | 2012 | 2012 | 0 | 0 | 0 | 3.0 |
| 3 |  | 1918 | 1918 | 0 | 0 | 0 | 3.0 |
| 4 |  | 1880 | 1880 | 0 | 0 | 0 | 3.4 |
| 5 |  | 1584 | 1584 | 0 | 0 | 0 | 3.3 |
| 6 |  | 1740 | 1740 | 0 | 0 | 0 | 3.3 |
| 7 |  | 1432 | 1432 | 0 | 0 | 0 | 3.5 |
| 8 | stop redis | 527 | 350 | 0 | 177 | 0 | 5.0 |
| 9 |  | 1117 | 0 | 0 | 1117 | 0 | 5.3 |
| 10 |  | 934 | 0 | 0 | 934 | 0 | 5.2 |
| 11 |  | 1150 | 0 | 0 | 1150 | 0 | 5.4 |
| 12 |  | 1265 | 0 | 0 | 1265 | 0 | 5.2 |
| 13 |  | 1379 | 0 | 0 | 1379 | 0 | 5.2 |
| 14 |  | 1235 | 0 | 0 | 1235 | 0 | 5.0 |
| 15 |  | 1353 | 0 | 0 | 1353 | 0 | 5.3 |
| 16 |  | 843 | 0 | 0 | 843 | 0 | 5.2 |
| 17 |  | 1309 | 0 | 0 | 1309 | 0 | 5.0 |
| 18 | start redis | 1747 | 1462 | 1 | 284 | 0 | 3.4 |
| 19 |  | 2040 | 2040 | 0 | 0 | 0 | 2.9 |
| 20 |  | 1859 | 1859 | 0 | 0 | 0 | 3.0 |
| 21 |  | 1615 | 1615 | 0 | 0 | 0 | 3.1 |
| 22 |  | 2025 | 2025 | 0 | 0 | 0 | 3.0 |
| 23 |  | 2065 | 2065 | 0 | 0 | 0 | 3.2 |
| 24 |  | 2178 | 2178 | 0 | 0 | 0 | 2.9 |
| 25 |  | 1713 | 1713 | 0 | 0 | 0 | 3.4 |
| 26 |  | 1044 | 1044 | 0 | 0 | 0 | 3.7 |
| 27 |  | 1164 | 1164 | 0 | 0 | 0 | 5.3 |
| 28 |  | 1462 | 1462 | 0 | 0 | 0 | 4.4 |
| 29 |  | 2036 | 2036 | 0 | 0 | 0 | 3.2 |
| 30 |  | 1944 | 1944 | 0 | 0 | 0 | 3.0 |
| 31 |  | 1905 | 1905 | 0 | 0 | 0 | 3.0 |

Усього запитів: 49825, помилок 5xx: 0, мережевих помилок: 0.
З кешем: ~1809 запитів/с, p50 3.2 мс. Без кешу (напряму з БД): ~1184 запитів/с, p50 5.2 мс.
<!-- /RESULTS:cache_fallback -->

### 7. Відмовостійкість (Fallback)

| Механізм | Що робить |
|---|---|
| Таймаут 300 мс на операцію з Redis | повільний кеш не робить повільним увесь сервіс |
| Будь-яка помилка Redis = читання з БД | клієнт отримує відповідь (`X-Cache: BYPASS`), а не помилку |
| Circuit breaker | після 3 помилок поспіль екземпляр 5 с не звертається до Redis, щоб не чекати таймаут на кожному запиті; одиночна помилка вимикає кеш лише для одного запиту |
| Помилка при інвалідації | операція запису все одно успішна; застарілі дані проживуть не довше TTL |
| `/health` не залежить від Redis | відмова кешу не виключає вузли з пулу HAProxy |

Circuit breaker зберігає в пам'яті процесу лише час «не пробувати Redis до…». Це не бізнес-стан (ЛР2): у кожного екземпляра він свій, і його втрата нічого не ламає.

Ручна демонстрація для захисту:

```bash
docker compose stop redis
curl -si localhost:8000/restaurants/1/menu | grep -iE "^HTTP|x-cache"   # HTTP 200, X-Cache: BYPASS
curl -s localhost:8000/health                                           # "cache": "unavailable", але 200
docker compose start redis
```

### 8. Теорія

**Cache Stampede (Thundering Herd).** Популярний ключ закінчився (чи кеш порожній після перезапуску), і сотні одночасних запитів отримують MISS і всі йдуть у БД за тими самими даними. БД отримує сплеск, якого кеш мав би запобігти. У нас: розподілене блокування `SET key:lock NX PX 3000`. У БД іде лише власник блокування, інші екземпляри чекають до 1 с, поки він заповнить кеш. Після отримання блокування кеш перевіряється повторно (double-checked locking): поки запит брав блокування, попередній власник міг уже все заповнити. Якщо власник упав, блокування саме зникне через 3 с, а ті, хто чекав, через 1 с підуть у БД самі, тож запит не зависне.

**Cache Avalanche.** Велика кількість ключів закінчується одночасно (наприклад, усі створені під час прогріву з однаковим TTL), або падає сам кеш, і все навантаження разом приходить у БД. У нас: розкид TTL ±10%, а на випадок падіння Redis — fallback і circuit breaker.

**Expiration проти Invalidation.** Expiration (TTL) — пасивне закінчення терміну: ключ зникає сам через заданий час, незалежно від того, змінились дані чи ні. Invalidation — активне скидання: застосунок видаляє ключ у момент зміни даних. Expiration простий, але дані можуть бути застарілими до кінця TTL; Invalidation дає свіжі дані одразу, але треба знати, які ключі зачіпає кожна зміна. У нас обидва: інвалідація для свіжості, TTL як страховка.

**Стратегії витіснення (Eviction)**, коли пам'ять кешу заповнена:

| Стратегія | Кого витісняє | Коли доречна |
|---|---|---|
| **LRU** (Least Recently Used) | ключ, який найдовше не читали | популярність змінюється з часом: зранку одні ресторани, увечері інші |
| **LFU** (Least Frequently Used) | ключ, який читали найрідше | є стабільно популярні ключі, які не можна втрачати через короткий сплеск інших |
| TTL-based (`volatile-ttl`) | ключ, якому найменше залишилось жити | коли TTL відображає цінність даних |

Обрано `allkeys-lru`: усі наші ключі мають TTL і їх можна відновити з БД, а популярність ресторанів і районів залежить від часу доби.

### 9. Як відтворити

```bash
docker compose up -d --build
docker compose exec app1 python -m app.seed
python3 scripts/cache_demo.py
python3 scripts/exp_cache_latency.py
python3 scripts/exp_stampede.py
python3 scripts/exp_cache_fallback.py
python3 scripts/update_readme.py
```

---

## Лабораторна робота № 5: Навантажувальне тестування та Performance Baseline

Мета: перейти від суб'єктивних оцінок швидкодії до кількісного профілю системи (Throughput, Latency p50/p95/p99, Error Rate), знайти точку насичення та первинне вузьке місце, виміряти ефект масштабування (1 vs N екземплярів) і кешу (Cold vs Warm).

### 1. Інструменти та структура

Навантаження генерує **k6** (декларативні скрипти на JavaScript), який запускається в Docker-контейнері. Нічого встановлювати на хост не треба, а Postman/Swagger для вимірювань не використовуються.

```
load-tests/
  lib.js                    спільна бібліотека: профіль навантаження, метрики, setup, підсумок
  scenario_a_read.js        Scenario A: Read-Intensive
  scenario_b_write.js       Scenario B: Write-Intensive
  scenario_c_workflow.js    Scenario C: Complex Workflow
  run_suite.py              оркестратор: керує стендом, запускає k6, знімає CPU/БД, чистить дані
  report.py                 генератор звіту: таблиці, SVG-графіки, картка Baseline
  results/                  JSON-результати, REPORT.md, chart_*.svg
docker-compose.loadtest.yml сервіс k6 (окремий контейнер з обмеженням CPU)
```

### 2. Сценарії навантаження

| Сценарій | Тип | Що робить | Ресурсний профіль |
|---|---|---|---|
| **A** | Read-Intensive | 50% геопошук ресторанів, 30% меню, 20% картка ресторану (по сітці з `KEYS` точок) | Redis (cache layer), серіалізація JSON, PostGIS при промахах кешу |
| **B** | Write-Intensive | 70% `POST /orders` (1-3 страви, розрахунок суми на сервері), 30% `PUT /couriers/{id}/location` | I/O PostgreSQL (WAL, fsync), транзакційні блокування, оновлення GiST-індексу |
| **C** | Complex Workflow | пошук → меню → створення замовлення → ACCEPTED → призначення кур'єра → COOKING → READY → PICKED_UP → DELIVERED → перевірка стану (~10 запитів за ітерацію) | змішане читання/запис, `FOR UPDATE SKIP LOCKED`, KNN-геозапит |

У сценарії C відповідь `409 No available couriers` рахується як бізнес-відповідь (лічильник `no_courier`), а не як збій сервісу: це окремий сигнал деградації під піком.

### 3. Профіль навантаження (як це працює в коді)

- **Рівні.** Кожен рівень (10 → 25 → 50 → 100 → 200 VUs) це **окремий сценарій k6** з виконавцем `constant-vus` і власним тегом `stage=vuN`. `lib.js::buildOptions` розраховує `startTime` кожного рівня. Завдяки тегам k6 рахує метрики окремо для кожного рівня (підметрики `http_req_duration{stage:vu50}` тощо), а `buildSummary` складає з них таблицю.
- **Warm-up.** Перед рівнями йде сценарій `warmup` (за замовчуванням 10 VUs, 30 с). Він ініціалізує пули підключень, DNS-кеш Docker, кеш Redis і стейтменти asyncpg. У таблицю він не входить.
- **Детермінованість.** Кожен VU має власний генератор випадкових чисел (`mulberry32`), залежний лише від `SEED` і номера VU. Ключовий простір кешу будується за сіткою координат. Тестові дані (клієнти й кур'єри з префіксом `k6-` та їхні замовлення) видаляються після кожного прогону, тож БД не накопичує сміття між експериментами.
- **Межі рівнів.** Перша ітерація кожного сценарію друкує мітку часу `K6_STAGE`. Оркестратор по ній знаходить точні вікна рівнів і відносить до них вимірювання CPU контейнерів та лічильники БД.
- **Закрита та відкрита моделі.** `MODE=closed` (за замовчуванням): N VUs шлють запити безперервно. `MODE=open`: фіксований темп запитів (`constant-arrival-rate`), надлишок видно як `dropped_iterations`. Порівняння моделей показує Coordinated Omission.

### 4. Конфігурація тестового середовища

Фіксується автоматично в `load-tests/results/environment.json` і розділі «Специфікація» нижче: ресурси хоста, 3 екземпляри по 0.5 CPU, пул підключень (10 + 5 на екземпляр), алгоритм HAProxy, стан Redis. **Ізоляція генератора:** k6 працює в окремому контейнері з обмеженням `K6_CPUS` (2 за замовчуванням). Це все одно одна фізична машина, тому під час прогону знімається завантаження CPU хоста, і звіт попереджає, якщо воно перевищує 85% (тоді результат обмежений хостом, а не системою).

### 5. Запуск

```powershell
docker compose up -d --build
docker compose exec app1 python -m app.seed          # демо-дані (ресторани з меню) потрібні сценаріям

python load-tests/run_suite.py check                  # перевірка готовності (docker, k6, сид, пул)
python load-tests/run_suite.py baseline --quick       # короткий пробний прогін, щоб побачити, що конвеєр працює
python load-tests/run_suite.py baseline               # три сценарії, ~12 хв
python load-tests/run_suite.py scale                  # 1 / 2 / 3 екземпляри, ~10 хв
python load-tests/run_suite.py cache                  # Disabled / Cold / Warm, ~3 хв
python load-tests/run_suite.py open                   # відкрита модель, ~4 хв
python load-tests/run_suite.py all                    # усе підряд + звіт
python load-tests/run_suite.py report --update-readme # звіт у load-tests/results/REPORT.md і в README
```

На Windows замість `python` можна `py`. Під час прогону оркестратор друкує початок кожного рівня навантаження, а k6 виводить підсумкову таблицю. Окремий сценарій без оркестратора:

```powershell
docker compose -f docker-compose.yml -f docker-compose.loadtest.yml run --rm --no-deps -T -e LEVELS=10,50 -e STAGE_S=20 -e RUN_LABEL=demo k6 run /scripts/scenario_a_read.js
```

Корисні змінні: `LEVELS`, `STAGE_S`, `WARMUP_S`, `MODE`, `THINK_MS` (пауза між ітераціями), `KEYS` (розмір ключового простору кешу), `COURIERS`, `SEED`. Після прогону стенд автоматично повертається до стану за замовчуванням (3 екземпляри, кеш увімкнено).

### 6. Контрольні експерименти

- **Scaling Impact (`scale`).** 1, 2 і 3 екземпляри в тотожних умовах (однаковий рівень навантаження, кеш увімкнено, ліміт 0.5 CPU на екземпляр). Зайві вузли зупиняються, HAProxy виключає їх за health check. Розраховується **Scalability Efficiency Factor** E(N) = (RPS(N)/RPS(1))/N.
- **Caching Impact (`cache`).** Scenario A у трьох режимах: *Disabled* (`CACHE_ENABLED=false`, екземпляри перестворюються), *Cold* (`FLUSHDB` і вимірювання одразу), *Warm* (після розігріву). Окрім затримок знімається навантаження на СУБД: різниця лічильника транзакцій `pg_stat_database` за час прогону, перерахована на один запит.

### 7. Результати

<!-- LAB5:report -->
### 1. Специфікація тестового середовища (Baseline Environment)

| Параметр | Значення |
|---|---|
| Дата прогону | 2026-11-11 12:37 |
| ОС хоста | Windows-11-10.0.26100-SP0 |
| Ресурси Docker-хоста | 12 CPU, 11.6 GiB RAM |
| Backend-екземпляри | 3 × FastAPI/uvicorn, кожен обмежений 0.5 CPU (для експерименту scale: 1 / 2 / 3) |
| Пул підключень до БД | 10 + 5 overflow на екземпляр |
| Балансувальник | HAProxy (haproxy:2.8-alpine), algorithm: roundrobin |
| База даних | postgis/postgis:16-3.4 (CPU/RAM limits: none) |
| Redis-кеш | redis:7.4-alpine, maxmemory 64mb, policy allkeys-lru; enabled (Cache-Aside, TTL: restaurant 600 s, menu 300 s, nearby 60 s) |
| Генератор навантаження | k6 (grafana/k6:0.54.0) у окремому контейнері, ліміт 2.0 CPU, у тій самій Docker-мережі |

Профіль навантаження: Warm-up (ініціалізація пулів, DNS, кешу) → ступені VUs у закритій моделі (кожен рівень в окремому сценарії k6 з власним тегом, метрики рахуються окремо). Дані прогону детерміновані: SEED фіксує послідовності запитів кожного VU, ключовий простір кешу будується за сіткою координат, тестові дані видаляються після кожного прогону.

### 2. Результати baseline за сценаріями

#### Scenario A: Read-Intensive (геопошук, меню, картка ресторану)

| VUs | Throughput, req/s | Avg, мс | p50, мс | p95, мс | p99, мс | p99/p50 | Error rate, % |
|---|---|---|---|---|---|---|---|
| 10 | 697.7 | 14.2 | 5.1 | 61.2 | 88.3 | 17.2 | 0.00 |
| 25 | 741.5 | 33.6 | 14.7 | 112.6 | 189.6 | 12.9 | 0.00 |
| 50 | 771.3 | 64.7 | 38.7 | 198.3 | 372.7 | 9.6 | 0.00 |
| 100 | 804.3 | 124.3 | 49.5 | 406.8 | 603.8 | 12.2 | 0.00 |
| 200 | 708.0 | 283.9 | 125.4 | 1176.4 | 2698.9 | 21.5 | 0.00 |

![A throughput](load-tests/results/chart_scenario_a_read_throughput.svg)
![A latency](load-tests/results/chart_scenario_a_read_latency.svg)
![A errors](load-tests/results/chart_scenario_a_read_errors.svg)

**Saturation Point:** 50 VUs (Throughput ≈ 771 req/s, ≥95% від піку 804 req/s). Далі додаткові VUs лише збільшують затримку: p95 198 → 1176 мс на 200 VUs.

**Первинне вузьке місце (кандидат):** CPU-квота екземплярів застосунку (0.5 CPU на екземпляр): обчислювальний шар насичений.

- CPU екземплярів застосунку: 97% від квоти 0.5 CPU
- CPU контейнера БД: 2% (100% = одне ядро)
- завантаження CPU хоста контейнерами: 17% (12 ядер, разом з k6)
- підключень до БД: макс. 29 із 45 можливих у пулах

#### Scenario B: Write-Intensive (створення замовлень + геопозиції кур'єрів)

| VUs | Throughput, req/s | Avg, мс | p50, мс | p95, мс | p99, мс | p99/p50 | Error rate, % |
|---|---|---|---|---|---|---|---|
| 10 | 189.6 | 52.5 | 31.9 | 160.8 | 277.4 | 8.7 | 0.00 |
| 25 | 174.0 | 144.0 | 40.8 | 520.4 | 906.8 | 22.2 | 0.00 |
| 50 | 182.3 | 275.0 | 129.4 | 1047.9 | 1573.7 | 12.2 | 0.00 |
| 100 | 189.6 | 532.3 | 271.3 | 2109.6 | 3898.1 | 14.4 | 0.00 |
| 200 | 191.1 | 1064.2 | 440.5 | 4235.0 | 7995.6 | 18.2 | 0.00 |

![B throughput](load-tests/results/chart_scenario_b_write_throughput.svg)
![B latency](load-tests/results/chart_scenario_b_write_latency.svg)
![B errors](load-tests/results/chart_scenario_b_write_errors.svg)

**Saturation Point:** 10 VUs (Throughput ≈ 190 req/s, ≥95% від піку 191 req/s). Далі додаткові VUs лише збільшують затримку: p95 161 → 4235 мс на 200 VUs.

**Первинне вузьке місце (кандидат):** чіткого ресурсного обмеження не виявлено: перевірте блокування в БД та мережу (див. докази).

- CPU екземплярів застосунку: 87% від квоти 0.5 CPU
- CPU контейнера БД: 23% (100% = одне ядро)
- завантаження CPU хоста контейнерами: 14% (12 ядер, разом з k6)
- підключень до БД: макс. 31 із 45 можливих у пулах

#### Scenario C: Complex Workflow (пошук → замовлення → кур'єр → доставка)

| VUs | Throughput, req/s | Avg, мс | p50, мс | p95, мс | p99, мс | p99/p50 | Error rate, % |
|---|---|---|---|---|---|---|---|
| 10 | 254.5 | 39.2 | 18.5 | 138.6 | 201.9 | 10.9 | 0.00 |
| 25 | 227.8 | 110.8 | 34.4 | 406.6 | 828.0 | 24.1 | 0.00 |
| 50 | 245.0 | 206.9 | 57.4 | 849.6 | 1292.4 | 22.5 | 0.00 |
| 100 | 268.8 | 381.3 | 216.7 | 1378.0 | 2118.7 | 9.8 | 0.00 |
| 200 | 289.2 | 735.7 | 312.1 | 3104.4 | 6175.6 | 19.8 | 0.00 |

![C throughput](load-tests/results/chart_scenario_c_workflow_throughput.svg)
![C latency](load-tests/results/chart_scenario_c_workflow_latency.svg)
![C errors](load-tests/results/chart_scenario_c_workflow_errors.svg)

**Saturation Point не досягнуто:** Throughput росте до останнього рівня (200 VUs). Додайте вищі рівні: `--levels ...,400`.
Бізнес-відповіді 409 «немає вільних кур'єрів»: 0; завершених циклів: 5141.

**Первинне вузьке місце (кандидат):** CPU-квота екземплярів застосунку (0.5 CPU на екземпляр): обчислювальний шар насичений.

- CPU екземплярів застосунку: 95% від квоти 0.5 CPU
- CPU контейнера БД: 29% (100% = одне ядро)
- завантаження CPU хоста контейнерами: 16% (12 ядер, разом з k6)
- підключень до БД: макс. 46 із 45 можливих у пулах

**Чому p99 значно більше за p50 і росте нелінійно.** Середнє приховує хвіст розподілу. Повільні запити потрапляють у p95/p99 через черги (час очікування вільного підключення в пулі, черга в event loop, блокування рядків у БД, промахи кешу, що вирушають у БД, паузи GC/планувальника та CPU throttling контейнера). Під навантаженням черга росте нелінійно (чим ближче завантаження ресурсу до 100%, тим різкіше зростає час очікування), тому хвіст деградує раніше й різкіше за медіану.

### 3. Scaling Impact Analysis (1 vs 2 vs 3 екземпляри)

Тотожні умови: однаковий профіль навантаження, кеш увімкнено, ліміт CPU на екземпляр однаковий. **Scalability Efficiency Factor** E(N) = (RPS(N) / RPS(1)) / N: 1.00 означає лінійне масштабування.

| Сценарій | Екземплярів | req/s | Speedup | E(N) | p50, мс | p95, мс | p99, мс | Error, % | CPU app, % квоти | CPU БД, % | Підключень до БД |
|---|---|---|---|---|---|---|---|---|---|---|---|
| A | 1 | 329.7 | x1.00 | 1.00 | 279.4 | 579.4 | 759.8 | 0.00 | 97 | 2 | 13 |
| A | 2 | 580.8 | x1.76 | 0.88 | 191.8 | 395.3 | 620.3 | 0.00 | 97 | 2 | 21 |
| A | 3 | 669.3 | x2.03 | 0.68 | 27.2 | 557.9 | 844.0 | 0.00 | 90 | 1 | 36 |
| B | 1 | 78.3 | x1.00 | 1.00 | 699.5 | 4515.7 | 6692.0 | 0.00 | 98 | 10 | 16 |
| B | 2 | 129.0 | x1.65 | 0.82 | 369.1 | 3209.1 | 5907.4 | 0.00 | 95 | 18 | 31 |
| B | 3 | 178.3 | x2.28 | 0.76 | 379.0 | 1866.7 | 3393.3 | 0.00 | 92 | 29 | 46 |
| C | 1 | 118.2 | x1.00 | 1.00 | 378.7 | 3074.4 | 4796.1 | 0.00 | 97 | 9 | 16 |
| C | 2 | 191.8 | x1.62 | 0.81 | 323.1 | 1703.5 | 2731.8 | 0.00 | 96 | 16 | 31 |
| C | 3 | 254.3 | x2.15 | 0.72 | 279.5 | 1358.8 | 2330.6 | 0.00 | 93 | 27 | 42 |

![scale](load-tests/results/chart_scale_rps.svg)

Якщо E(N) помітно нижче 1.00, обчислювальний шар перестав бути обмеженням: подивіться на колонки CPU БД та кількість підключень (спільне сховище, блокування, пул).

### 4. Caching Impact Analysis (Scenario A)

| Режим | req/s | Avg, мс | p50, мс | p95, мс | p99, мс | Cache hit ratio | Транзакцій БД/с | Транзакцій БД на запит | CPU БД, % |
|---|---|---|---|---|---|---|---|---|---|
| Cache Disabled | 371.3 | 135.0 | 25.7 | 527.8 | 911.9 | 0% | 759.0 | 2.04 | 26 |
| Cold Cache (після FLUSH) | 768.1 | 65.0 | 39.2 | 203.0 | 390.5 | 93% | 111.7 | 0.15 | 3 |
| Warm Cache (після розігріву) | 959.9 | 52.0 | 40.8 | 141.4 | 233.7 | 100% | 1.2 | 0.00 | 2 |

Зниження навантаження на СУБД (транзакцій на запит): **100%** (Warm Cache проти Disabled).
Затримка p50: 25.7 → 40.8 мс, p95: 527.8 → 141.4 мс, p99: 911.9 → 233.7 мс; throughput: 371 → 960 req/s.

### 5. Відкрита модель навантаження (фіксований RPS) і Coordinated Omission

| Цільовий RPS | Досягнуто, req/s | Dropped iterations | p50, мс | p95, мс | p99, мс | Error, % |
|---|---|---|---|---|---|---|
| 100 | 100.0 | 0 | 2.1 | 5.6 | 43.5 | 0.00 |
| 200 | 200.0 | 0 | 2.0 | 19.6 | 58.3 | 0.00 |
| 400 | 400.0 | 0 | 1.8 | 51.0 | 85.4 | 0.00 |
| 800 | 611.3 | 0 | 2.7 | 7922.8 | 14267.1 | 0.00 |

У закритій моделі (VUs) клієнт чекає на відповідь, перш ніж надіслати наступний запит, тому при уповільненні системи генерується менше запитів, а повільні моменти потрапляють у вибірку рідше: хвостові перцентилі виглядають кращими, ніж їх бачили б реальні користувачі (**Coordinated Omission**). Відкрита модель тримає заданий темп незалежно від відповідей, тому надлишок видно як dropped_iterations і ріст затримок. Для чесного порівняння дивіться обидві моделі.

### 6. System Performance Baseline

```
=== SYSTEM PERFORMANCE BASELINE ===
Environment Config: 0.5 CPU/instance, 3 instances, DB pool 10 + 5 overflow/instance, Redis cache ON, host 12 CPU / 11.6 GiB
Stable Throughput:  A: 804 req/s @ 100 VUs | B: 190 req/s @ 10 VUs | C: 254 req/s @ 10 VUs   (SLO: p95 <= 500 мс, errors <= 1.0%)
Saturation Point:   A: 50 VUs | B: 10 VUs | C: 200 VUs (не досягнуто в межах тесту)
p95 / p99 Latency:  A: 407 мс / 604 мс | B: 161 мс / 277 мс | C: 139 мс / 202 мс  (під стабільним навантаженням)
Error Rate:         A: 0.00% | B: 0.00% | C: 0.00%  (на точці насичення)
Critical Scenario:  Scenario B: Write-Intensive (найвищий p95 на 200 VUs: 4235 мс)
Primary Bottleneck: чіткого ресурсного обмеження не виявлено: перевірте блокування в БД та мережу (див. докази)
```

_Звіт згенеровано `python load-tests/report.py`. Числа відображають конкретне обладнання та момент прогону; відтворюваність забезпечують скрипти й фіксований SEED._

<!-- /LAB5:report -->

### 8. Теорія для захисту

- **Saturation Point.** Рівень навантаження, після якого Throughput перестає зростати (досягнуто плато), а затримки та помилки ростуть. У закритій моделі за законом Літтла `VUs ≈ Throughput × Latency`: коли Throughput упирається в стелю, додаткові VUs перетворюються лише на ріст затримки. У звіті точка насичення це найменший рівень, на якому Throughput ≥ 95% від піку.
- **Різниця p50 і p99.** Медіана описує типовий запит, а p99 описує запити, що потрапили в чергу: очікування вільного підключення в пулі (15 на екземпляр), блокування рядків у БД, промах кешу, пауза GC, CPU throttling контейнера (квота 0.5 CPU). Час очікування в черзі росте нелінійно біля 100% завантаження ресурсу, тому хвіст деградує раніше й різкіше за середнє.
- **Coordinated Omission.** У закритій моделі клієнт не шле наступний запит, поки не отримав відповідь на попередній. Коли система «зависає», генерується менше запитів саме у найгірший момент, і повільні запити недопредставлені у вибірці, тож перцентилі виглядають кращими за реальні. Відкрита модель (фіксований RPS) цього уникає, але k6 також не рахує затримку від запланованого моменту відправки. Тому надлишок бачимо через `dropped_iterations`.
- **GC та JIT.** Наш backend працює на CPython (JIT немає), але паузи збирача сміття та розігрів (пули з'єднань, кеш підготовлених запитів asyncpg, кеш Redis, DNS) спотворюють перші секунди й хвіст розподілу. Тому є Warm-up, а виміри робляться після нього. У JVM/Node додається ще й JIT-компіляція гарячих шляхів.
- **Чому метрики по рівнях, а не за весь тест.** Середнє за весь тест змішує режими, а перцентилі різних рівнів не можна усереднювати.

---

## Лабораторна робота № 6: Реплікація БД та розділення читання і запису

Мета: винести читання з Primary на Read-Replica (ЛР3 і ЛР5 показали, що наступне вузьке місце після масштабування застосунку — PostgreSQL), керувати консистентністю читань залежно від бізнес-сценарію і зберегти працездатність системи при відмові будь-якого вузла БД.

### 1. Що змінено

| Компонент | Що зроблено |
|---|---|
| `docker-compose.yml` | Сервіс `db` став **Primary** з явними параметрами реплікації; новий сервіс **`db-replica`** (hot standby) з власним volume `pgdata_replica` |
| `db/pg_hba.conf` | Доступ для потокової реплікації лише користувачу `replicator` з паролем (scram-sha-256) |
| `db/replica-entrypoint.sh` | Перший запуск репліки: користувач і слот реплікації на Primary, `pg_basebackup`, старт як standby |
| `app/core/database.py` | Два пули з'єднань (Multi-Pool Manager): Primary і Replica; сесія для записів |
| `app/core/db_routing.py` | Маршрутизатор читань: Eventual / Strict / Fresh, Read-Your-Own-Writes за LSN, Primary Fallback, режим Read-Only |
| Роутери модулів | Кожне читання явно оголошує рівень консистентності |
| `app/main.py` | Заголовки `X-DB-Node` / `X-DB-Route`, cookie `globus_lsn`, `/health` з режимом `read-only`, `GET /db/replication` |
| `scripts/` | Демонстрація і експерименти: `replication_demo.py`, `exp_replication_lag.py`, `exp_db_failover.py` |
| `load-tests/run_suite.py` | Експеримент `replication`: Single Primary vs Primary + Replica на сценаріях k6 з ЛР5 |

### 2. Топологія і потоки трафіку

```mermaid
flowchart LR
    client["Клієнти"]
    subgraph net["Внутрішня мережа Docker"]
        lb["HAProxy :8000"]
        subgraph pool["app-1 · app-2 · app-3"]
            router["db_routing: Reader"]
        end
        redis[("Redis · кеш")]
        primary[("Primary · db<br/>читання + запис")]
        replica[("Replica · db-replica<br/>лише читання")]
    end
    client --> lb --> pool
    pool -- "WRITE: POST / PUT / PATCH" --> primary
    router -- "STRICT read: статус замовлення" --> primary
    router -- "заповнення кешу (MISS)" --> primary
    router -- "EVENTUAL read: каталог, кур'єри, історія" --> replica
    pool --- redis
    primary == "WAL streaming, асинхронно, слот replica_1" ==> replica
```

Кожна відповідь показує, звідки взято дані:

| Заголовок | Значення |
|---|---|
| `X-DB-Node` | `primary` або `replica` (запит, повністю обслужений з кешу, заголовка не має) |
| `X-DB-Route` | причина вибору: `write`, `eventual`, `strict`, `cache-fill`, `read-your-writes`, `read-your-writes-ok`, `replica-down`, `primary-down`, `single-primary` |
| `X-DB-Write-LSN` | після запису: позиція WAL на Primary, яку має досягти репліка |

Стан реплікації: `GET /db/replication` (LSN обох вузлів, відставання в байтах і секундах, затримка застосування).

### 3. Конфігурація реплікації

**Primary** (`db`): `wal_level=replica`, `max_wal_senders=10`, `max_replication_slots=10`, `max_slot_wal_keep_size=1GB`, власний `pg_hba.conf` з рядком `host replication replicator all scram-sha-256`. `pg_hba.conf` підключається через `-c hba_file=...`, тому діє і на вже наявному volume (скрипти `docker-entrypoint-initdb.d` виконуються лише на порожньому).

**Replica** (`db-replica`), перший запуск (`db/replica-entrypoint.sh`):

1. чекає Primary (`pg_isready`);
2. ідемпотентно створює на Primary роль `replicator WITH REPLICATION LOGIN` і фізичний слот `replica_1`. Слот гарантує, що Primary не видалить WAL, поки репліка його не отримала (наприклад, коли вона лежить); `max_slot_wal_keep_size` обмежує, скільки WAL так може накопичитись;
3. `pg_basebackup -X stream -R -S replica_1` знімає повну копію Primary. Прапорець `-R` створює `standby.signal` і записує `primary_conninfo`;
4. стартує з `hot_standby=on` (приймає SELECT) і `hot_standby_feedback=on` (Primary не прибирає версії рядків, які ще читає репліка, тож менше скасованих запитів).

Наступні запуски одразу стартують як standby і дочитують пропущений WAL.

Реплікація **асинхронна**: `synchronous_standby_names` порожній, тому коміт підтверджується клієнту, щойно WAL записано на диск Primary, без очікування репліки. Перевірка:

```bash
docker compose exec db psql -U globus -d globus -c "SELECT application_name, state, sync_state, replay_lag FROM pg_stat_replication"
docker compose exec db-replica psql -U globus -d globus -c "SELECT pg_is_in_recovery(), pg_last_wal_replay_lsn()"
docker compose exec db-replica psql -U globus -d globus -c "UPDATE couriers SET lat = lat"   # ERROR: read-only transaction
```

### 4. Read/Write Separation у коді

Маршрутизація програмна, на рівні Data Access Layer (Dynamic DataSource Routing / Multi-Pool Manager):

- `app/core/database.py`: два пули `PrimarySession` і `ReplicaSession`. Записи отримують `SessionDep`, який завжди веде на Primary.
- `app/core/db_routing.py`: `Reader` (FastAPI-залежність `ReaderDep`) з трьома методами:

| Метод | Вузол | Якщо вузол недоступний |
|---|---|---|
| `reader.eventual(fn)` | Replica; Primary, якщо клієнт щойно писав і репліка ще не наздогнала | Primary (Primary Fallback) |
| `reader.strict(fn)` | лише Primary | 503 `database_unavailable` |
| `reader.fresh(fn)` | Primary (заповнення кешу) | Replica (записів однаково немає) |

Приклад з `app/modules/orders/router.py`:

```python
async def list_orders(reader: ReaderDep, ...):
    return await reader.eventual(lambda s: service.list_orders(s, customer_id, status, limit, offset))

async def get_order(order_id: int, reader: ReaderDep):
    return await reader.strict(lambda s: service.get_order(s, order_id))
```

Сервісний шар не знає про реплікацію: він отримує сесію, а рівень консистентності вирішує роутер, де видно бізнес-контекст запиту.

Вимкнути репліку для всієї системи (топологія Single Primary): `READ_REPLICA_ENABLED=false docker compose up -d app1 app2 app3`.

### 5. Класифікація читань

| Операція | Консистентність | Вузол | Обґрунтування |
|---|---|---|---|
| `GET /restaurants` (список), геопошук, картка, меню без кешу | Eventual | Replica | публічний каталог; кілька мс застарілості непомітні |
| `GET /couriers/{id}` | Eventual + Read-Your-Own-Writes | Replica | позиція кур'єра на карті клієнта оновлюється кожні 3–5 с, частки секунди не важливі; сам кур'єр бачить свої зміни одразу |
| `GET /customers/{id}` | Eventual + Read-Your-Own-Writes | Replica | профіль; власник бачить свої зміни одразу |
| `GET /orders` (історія) | Eventual + Read-Your-Own-Writes | Replica | список для перегляду; щойно створене замовлення автор бачить завдяки LSN |
| `GET /orders/{id}` | **Strict** | Primary | статус і сума замовлення — підтвердження транзакції, на їх основі клієнт, ресторан і кур'єр діють |
| Заповнення кешу (MISS) меню, картки, геопошуку | **Fresh** | Primary | див. нижче |
| Читання всередині операцій запису (ціни при `POST /orders`, `FOR UPDATE` при призначенні кур'єра) | Strict, у тій самій транзакції | Primary | рішення на основі застарілих даних означали б неправильну суму чи двох кур'єрів на замовлення |

**Чому кеш заповнюється з Primary.** Якщо заповнити Redis із репліки, що відстає, застарілі дані проживуть у кеші весь TTL (до 5–10 хв), навіть коли репліка давно наздогнала Primary, і інвалідація з ЛР4 стає марною. Тому MISS читає Primary, а репліка обслуговує читання, які кеш не покриває: некешовані ендпоінти і режим, коли кеш вимкнено чи Redis недоступний (`BYPASS`).

### 6. Replication Lag і Stale Read

**Природний lag** (`python3 scripts/exp_replication_lag.py`). PostgreSQL сам вимірює відставання репліки (`pg_stat_replication.replay_lag`, байти WAL `pg_wal_lsn_diff`), а скрипт додатково вимірює, коли новий запис стає видимим через API на репліці.

<!-- RESULTS:replication_lag -->
| Режим | Вибірок | Видимість через API p50, мс | p95, мс | Вибірок зі Stale Read | replay_lag p50, мс | replay_lag max, мс | Відставання max, байт WAL |
|---|---|---|---|---|---|---|---|
| Без навантаження | 40 | 3.3 | 5.4 | 0 (0%) | 0.50 | 0.71 | 0 |
| Фоновий запис, 20 потоків | 40 | 10.2 | 64.5 | 0 (0%) | 0.52 | 1.69 | 1904 |

Фонове навантаження: ~436 записів/с. «Видимість через API»: від відповіді на запис (коміт на Primary) до першого читання з репліки з новим значенням; включає тривалість самого GET, тому це верхня межа. replay_lag і байти WAL: точні значення, які веде PostgreSQL (pg_stat_replication).
<!-- /RESULTS:replication_lag -->

Природний lag у межах однієї машини менший за тривалість одного HTTP-запиту, тож Stale Read «наживо» майже не трапляється. У реальній мережі (інший дата-центр, завантажена репліка, довгі транзакції на ній) lag зростає до секунд, тому механізм захисту потрібен.

**Синтетичний lag** для демонстрації: `recovery_min_apply_delay` — репліка отримує WAL одразу, але застосовує його не раніше ніж через N секунд після коміту. Вмикається на ходу, без перезапуску:

```bash
docker compose exec db-replica psql -U globus -d globus -c "ALTER SYSTEM SET recovery_min_apply_delay = '5s'" -c "SELECT pg_reload_conf()"
```

### 7. Read-After-Write Consistency

Реалізовано **Read-Your-Own-Writes Verification (звірка LSN)**, а для критичних даних **Explicit Primary Routing** (`reader.strict`).

1. Після успішного запису (`POST/PUT/PATCH/DELETE`) застосунок бере `pg_current_wal_lsn()` з Primary і повертає клієнту cookie `globus_lsn` (діє 60 с) і заголовок `X-DB-Write-LSN`.
2. Коли цей клієнт робить eventual-читання, у тому самому з'єднанні з реплікою виконується `SELECT pg_last_wal_replay_lsn() >= <LSN з cookie>`.
3. Репліка наздогнала: читаємо з неї (`X-DB-Route: read-your-writes-ok`). Ні: читаємо з Primary (`read-your-writes`).

| Механізм | Плюси | Мінуси |
|---|---|---|
| Session Sticky Routing (Primary на TTL після запису) | простий | TTL вгадується: замалий — stale при великому lag; завеликий — зайве навантаження на Primary, навіть коли репліка давно наздогнала |
| **Звірка LSN (обрано)** | на Primary йдуть рівно ті читання, які репліка ще не може обслужити; не залежить від величини lag | один додатковий легкий запит до репліки для клієнтів, що писали протягом останніх 60 с |
| Explicit Primary Routing | гарантія для критичних об'єктів | ці читання не масштабуються репліками |

Стан зберігається в cookie клієнта, а не в пам'яті сервера, тому механізм stateless (ЛР2): будь-який екземпляр за HAProxy перевіряє однаково.

Демонстрація одним скриптом (реплікація, Stale Read, Read-Your-Own-Writes, Strict):

```bash
python3 scripts/replication_demo.py
```

Те саме вручну (`-c` / `-b` зберігають і надсилають cookie, тобто «автор запису»):

```bash
docker compose exec db-replica psql -U globus -d globus -c "ALTER SYSTEM SET recovery_min_apply_delay = '5s'" -c "SELECT pg_reload_conf()"
curl -s -c jar -X PUT localhost:8000/couriers/1/location -H "Content-Type: application/json" -d '{"lat":50.47,"lng":30.52}' -o /dev/null
curl -si localhost:8000/couriers/1         | grep -iE "x-db-|lat"   # інший клієнт: replica, СТАРА позиція (Stale Read)
curl -si -b jar localhost:8000/couriers/1  | grep -iE "x-db-|lat"   # автор: primary, read-your-writes, НОВА позиція
sleep 5
curl -si localhost:8000/couriers/1         | grep -iE "x-db-|lat"   # репліка наздогнала: нова позиція
docker compose exec db-replica psql -U globus -d globus -c "ALTER SYSTEM SET recovery_min_apply_delay = '0'" -c "SELECT pg_reload_conf()"
```

### 8. Відмовостійкість

| Збій | Eventual-читання | Strict-читання | Записи | `/health` |
|---|---|---|---|---|
| Replica недоступна | Primary (Primary Fallback), 200 | Primary, 200 | Primary, 200 | 200, `mode: read-write`, `replica: unavailable` |
| Primary недоступний | Replica, 200 | **503** `database_unavailable` | **503** `read_only_mode` | 200, `mode: read-only` |
| Обидва недоступні | 503 | 503 | 503 | 503 (HAProxy виключає вузли) |

Деталі реалізації:

- помилка з'єднання з реплікою вмикає circuit breaker: 5 с цей екземпляр читає лише з Primary, не витрачаючи час на спроби (локальний стан процесу, але не бізнес-стан, як і в кеші ЛР4);
- запит до репліки, скасований через конфлікт з відтворенням WAL (SQLSTATE 40001), повторюється на Primary;
- таймаут з'єднання з будь-яким вузлом 3 с, щоб недоступна БД не «підвішувала» запити;
- пасивна перевірка HAProxy змінена з `observe layer7` на `observe layer4`. З `layer7` кожна контрольована 503 на запис у режимі Read-Only рахувалась як збій вузла, і HAProxy за кілька секунд виключав усі екземпляри (знайдено інтеграційним тестом через HAProxy). Тепер вузол виводиться з пулу лише за збої з'єднання, а готовність на рівні застосунку визначає активна перевірка `/health`;
- `/health` не повертає 503, поки працює хоч один вузол БД. Інакше при падінні Primary HAProxy виключив би всі екземпляри, і читання з репліки теж стали б недоступні;
- після повернення Primary репліка сама відновлює потік WAL, а пули з'єднань застосунку перевіряють з'єднання перед використанням (`pool_pre_ping`).

Відмова Primary тут обробляється як **режим Read-Only**, а не автоматичне перемикання (failover): репліка не стає новим Primary сама. Автоматичний failover потребує механізму вибору лідера (див. теорію), інакше можливий Split-Brain.

#### Аварії під навантаженням (`python3 scripts/exp_db_failover.py`)

Три потоки запитів через HAProxy: eventual-читання, strict-читання і записи. 5 с: stop `db-replica`, 15 с: start; 25 с: stop `db` (Primary), 35 с: start.

<!-- RESULTS:db_failover -->
Пояснення: `replica` / `primary` = HTTP 200 з цього вузла, `503` = контрольована відмова (read_only_mode або strict read без Primary).

#### Підсумок по фазах

| Фаза | Eventual-читання | Strict-читання | Записи |
|---|---|---|---|
| Норма | replica 345 | primary 171 | primary 170 |
| Replica недоступна | primary 572 | primary 301 | primary 300 |
| Обидва вузли працюють | primary 113, replica 343 | primary 228 | primary 225 |
| Primary недоступний | replica 612 | 503 296 | 503 296 |
| Після відновлення Primary | replica 480 | primary 239 | primary 235 |

#### Посекундно

| Секунда | Подія | Eventual-читання | Strict-читання | Записи |
|---|---|---|---|---|
| 0 |  | replica 70 | primary 34 | primary 34 |
| 1 |  | replica 68 | primary 34 | primary 34 |
| 2 |  | replica 68 | primary 34 | primary 34 |
| 3 |  | replica 68 | primary 33 | primary 33 |
| 4 |  | replica 71 | primary 36 | primary 35 |
| 5 | stop db-replica | primary 40, replica 16 | primary 34 | primary 34 |
| 6 |  | primary 51 | primary 34 | primary 34 |
| 7 |  | primary 48 | primary 32 | primary 32 |
| 8 |  | primary 63 | primary 31 | primary 34 |
| 9 |  | primary 72 | primary 36 | primary 34 |
| 10 |  | primary 64 | primary 32 | primary 32 |
| 11 |  | primary 68 | primary 34 | primary 34 |
| 12 |  | primary 72 | primary 36 | primary 35 |
| 13 |  | primary 62 | primary 31 | primary 31 |
| 14 |  | primary 72 | primary 35 | primary 34 |
| 15 | start db-replica | primary 68 | primary 34 | primary 35 |
| 16 |  | primary 69 | primary 34 | primary 34 |
| 17 |  | primary 72 | primary 36 | primary 36 |
| 18 |  | primary 52, replica 16 | primary 34 | primary 34 |
| 19 |  | primary 45, replica 19 | primary 33 | primary 32 |
| 20 |  | primary 16, replica 52 | primary 34 | primary 34 |
| 21 |  | replica 67 | primary 34 | primary 34 |
| 22 |  | replica 66 | primary 32 | primary 32 |
| 23 |  | replica 68 | primary 34 | primary 34 |
| 24 |  | replica 55 | primary 27 | primary 25 |
| 25 | stop db | replica 68 | 503 28, primary 6 | 503 29, primary 5 |
| 26 |  | replica 67 | 503 32 | 503 32 |
| 27 |  | replica 68 | 503 32 | 503 32 |
| 28 |  | replica 64 | 503 32 | 503 32 |
| 29 |  | replica 71 | 503 34 | 503 34 |
| 30 |  | replica 67 | 503 32 | 503 34 |
| 31 |  | replica 68 | 503 34 | 503 34 |
| 32 |  | replica 72 | 503 33 | 503 33 |
| 33 |  | replica 67 | 503 33 | 503 31 |
| 34 |  | replica 68 | 503 34 | 503 34 |
| 35 | start db | replica 65 | 503 19, primary 5 | 503 21, primary 3 |
| 36 |  | replica 72 | primary 23 | primary 22 |
| 37 |  | replica 68 | primary 34 | primary 33 |
| 38 |  | replica 72 | primary 36 | primary 33 |
| 39 |  | replica 68 | primary 34 | primary 33 |
| 40 |  | replica 67 | primary 33 | primary 33 |
| 41 |  | replica 72 | primary 35 | primary 36 |
| 42 |  | replica 64 | primary 33 | primary 32 |
| 43 |  | replica 69 | primary 34 | primary 34 |
| 44 |  | replica 68 | primary 34 | primary 34 |
<!-- /RESULTS:db_failover -->

Ручна демонстрація для захисту:

```bash
docker compose stop db-replica
curl -si localhost:8000/couriers/1 | grep -iE "^HTTP|x-db-"     # 200, primary, replica-down
docker compose start db-replica

docker compose stop db
curl -si localhost:8000/couriers/1 | grep -iE "^HTTP|x-db-"     # 200, replica
curl -si -X PUT localhost:8000/couriers/1/location -H "Content-Type: application/json" -d '{"lat":50.44,"lng":30.52}'   # 503 read_only_mode
curl -s localhost:8000/health                                   # "mode":"read-only"
docker compose start db
```

### 9. Read Scaling Impact: Single Primary vs Primary + Replica

Навантаження генерує k6 зі сценаріями ЛР5 (Scenario A: 50% геопошук, 30% меню, 20% картка ресторану), рівні 10 → 25 → 50 → 100 → 200 VUs. Умови однакові для обох топологій: 3 екземпляри, кеш **вимкнено** (інакше читання обслуговує Redis і БД майже не працює), 1 CPU на екземпляр (щоб обмеженням був шар даних, а не CPU застосунку). У топології Single Primary репліку зупинено й `READ_REPLICA_ENABLED=false`.

```bash
python load-tests/run_suite.py replication          # ~8 хв: обидві топології + таблиця results/replication_perf.md
python3 scripts/update_readme.py                    # вставити таблицю сюди
```

<!-- RESULTS:replication_perf -->
#### scenario_a_read

| VUs | RPS: Single | RPS: +Replica | Приріст | p95, мс: Single / +Replica | p99, мс: Single / +Replica | Помилки, %: Single / +Replica | CPU Primary, %: Single / +Replica | CPU Replica, % | Транзакцій/с на Primary: Single / +Replica |
|---|---|---|---|---|---|---|---|---|---|
| 10 | 2444 | 2405 | -2% | 6 / 6 | 18 / 18 | 0.0 / 0.0 | 126.1 / 2.5 | 127.5 | 4853.1 / 1.3 |
| 25 | 1535 | 1532 | -0% | 49 / 49 | 130 / 130 | 0.0 / 0.0 | 367.0 / 2.6 | 375.7 | 3115.5 / 0.9 |
| 50 | 1413 | 1403 | -1% | 107 / 110 | 236 / 244 | 0.0 / 0.0 | 495.9 / 6.6 | 453.7 | 2907.0 / 1.0 |
| 100 | 1679 | 1546 | -8% | 200 / 225 | 329 / 362 | 0.0 / 0.0 | 385.4 / 3.9 | 452.6 | 3440.0 / 0.9 |
| 200 | 2005 | 1860 | -7% | 387 / 436 | 712 / 843 | 0.0 / 0.0 | 240.7 / 2.5 | 263.3 | 3964.8 / 0.9 |

Точка насичення: Single Primary — 10 VUs (~2444 RPS); Primary + Replica — 10 VUs (~2405 RPS).

#### scenario_c_workflow

| VUs | RPS: Single | RPS: +Replica | Приріст | p95, мс: Single / +Replica | p99, мс: Single / +Replica | Помилки, %: Single / +Replica | CPU Primary, %: Single / +Replica | CPU Replica, % | Транзакцій/с на Primary: Single / +Replica |
|---|---|---|---|---|---|---|---|---|---|
| 10 | 1080 | 1010 | -6% | 16 / 18 | 40 / 42 | 0.0 / 0.0 | 152.6 / 128.9 | 33.8 | 3922.0 / 3268.1 |
| 25 | 810 | 799 | -1% | 90 / 91 | 191 / 183 | 0.0 / 0.0 | 377.9 / 333.9 | 25.1 | 2997.7 / 2596.9 |
| 50 | 787 | 807 | +2% | 180 / 210 | 306 / 354 | 0.0 / 0.0 | 459.2 / 297.8 | 28.7 | 2857.8 / 2628.1 |
| 100 | 894 | 808 | -10% | 362 / 433 | 588 / 762 | 0.0 / 0.0 | 360.5 / 269.9 | 26.5 | 3210.6 / 2624.5 |
| 200 | 940 | 826 | -12% | 823 / 1001 | 1368 / 1719 | 0.0 / 0.0 | 327.6 / 236.6 | 34.4 | 3318.2 / 2589.8 |

Точка насичення: Single Primary — 10 VUs (~1080 RPS); Primary + Replica — 10 VUs (~1010 RPS).
<!-- /RESULTS:replication_perf -->

Колонка «Транзакцій/с на Primary» показує, що в топології з реплікою читання справді пішли з Primary: його лічильник транзакцій падає майже до нуля. Обидва контейнери PostgreSQL працюють на одній фізичній машині, тож приріст обмежений вільними ядрами хоста; у реальній інфраструктурі репліка має власний сервер, і кожна нова репліка додає ресурси для читання. Записи репліка не масштабує: їх приймає лише Primary.

**Висновок.** Ефект розвантаження Primary доведено: у сценарії A транзакцій на Primary стало 4853 → 1 за секунду, його CPU впав з 126–496% до 2–7%, усе читання взяла репліка. Приросту пропускної здатності немає (від −12% до +2%) з трьох причин. (1) Читання перенесено, а не поділено: при одній репліці і 100% читань Primary простоює, а репліка виконує ту саму роботу; приріст дає лише кілька реплік або розподіл читань між Primary і репліками. (2) Обидва вузли PostgreSQL працюють на одній машині (10 CPU у Docker, база в емуляції x86) і ділять ті самі ядра; система насичена вже на 10 VUs, тобто обмеженням є хост, а не окремий вузол БД. У реальній інфраструктурі репліка має власний сервер і додає ресурси. (3) У змішаному сценарії C на репліку можна віддати лише 15–20% роботи Primary: записи і статус замовлення за вимогою Strong Consistency виконуються на Primary, а механізм Read-Your-Own-Writes додає запити за LSN після кожного запису (ціна консистентності: −7…−12% RPS при 100–200 VUs). Отже, реплікація масштабує читання, які допускають Eventual Consistency, і звільняє Primary для записів; вона не прискорює записи і не дає ефекту без окремих апаратних ресурсів.

### 10. Теорія

**Синхронна, асинхронна і напівсинхронна реплікація.**

| Тип | Коли клієнт отримує «OK» на коміт | Плюси | Мінуси |
|---|---|---|---|
| Синхронна | після того, як репліка підтвердила отримання (у PostgreSQL `remote_write` / `on`) або навіть застосування (`remote_apply`) WAL | при втраті Primary жоден підтверджений запис не губиться (RPO = 0); з `remote_apply` немає Stale Read | кожен коміт чекає мережу до репліки; якщо репліка лягла, записи зупиняються |
| **Асинхронна (у нас)** | одразу після запису WAL на диск Primary | найшвидший запис, падіння репліки не впливає на Primary | Replication Lag і Stale Read; при раптовій втраті Primary останні транзакції, що не встигли дійти до репліки, губляться |
| Напівсинхронна | після підтвердження від хоча б однієї (або N) з кількох реплік (`synchronous_standby_names = 'ANY 1 (r1, r2)'`); у MySQL — repliка підтверджує лише отримання, а не застосування | компроміс: дані є щонайменше на двох вузлах, а повільна репліка не блокує запис | складніша конфігурація; Stale Read на репліках залишається |

**Split-Brain.** Ситуація, коли два вузли одночасно вважають себе Primary і приймають записи. Наприклад, мережа між Primary і реплікою розірвалась, систему автоматичного перемикання «підвищила» репліку, а старий Primary живий і продовжує приймати записи від частини клієнтів. Дані розходяться, і злити їх автоматично неможливо. Захист: рішення про нового лідера приймає більшість (кворум), старий лідер, що втратив кворум, примусово вимикається (fencing / STONITH) або сам перестає приймати записи. У нашій конфігурації Split-Brain неможливий, бо автоматичного підвищення репліки немає; ціна — режим Read-Only до повернення Primary.

**CAP-теорема.** Розподілена система при мережевому розділенні (Partition) мусить обрати: Consistency (кожне читання бачить останній запис або отримує помилку) чи Availability (кожен запит отримує відповідь, можливо, застарілу). У нас вибір різний для різних даних: при втраті Primary eventual-читання обирають **A** (відповідають з репліки), а strict-читання і записи обирають **C** (503 замість потенційно неправильної відповіді).

**PACELC.** Розширення CAP: якщо є розділення (P), обираємо A або C; **інакше (E, Else)** — у звичайній роботі — обираємо між затримкою (L, Latency) і консистентністю (C). Асинхронна реплікація з читанням з репліки — це вибір L: швидкі читання і записи ціною можливих Stale Read. Звірка LSN і strict-маршрутизація повертають C саме там, де це потрібно, жертвуючи затримкою лише для цих запитів. Наша система: PA/EL для каталогу, PC/EC для замовлень.

**Вибір нового лідера: консенсус і Raft.** Щоб автоматично зробити репліку новим Primary без Split-Brain, вузли мають домовитися, хто лідер. Raft: кожен вузол — follower, candidate або leader. Лідер періодично надсилає heartbeat. Якщо follower не отримує heartbeat протягом випадкового таймауту, він стає кандидатом, збільшує номер терму (епохи) і просить голоси. Лідером стає той, хто отримав голоси **більшості** вузлів, і кожен вузол голосує лише раз за терм, тож у терміні може бути лише один лідер. Голос не дають кандидату з менш актуальним журналом, тому новий лідер має всі підтверджені записи. Через вимогу більшості потрібна непарна кількість вузлів (3, 5): з 3 вузлів система переживає втрату одного. Для PostgreSQL це роблять зовнішні інструменти: **Patroni** (зберігає стан кластера в etcd / Consul, які самі працюють на Raft) або **pg_auto_failover**. Наступний крок для Globus: три вузли PostgreSQL під Patroni + etcd, а застосунок підключається через HAProxy, який за health check Patroni знає, хто зараз Primary.

### 11. Як відтворити

```bash
docker compose up -d --build                         # Primary, Replica (перший запуск знімає копію), 3 екземпляри, HAProxy, Redis
docker compose exec app1 python -m app.seed
curl -s localhost:8000/db/replication                # state: streaming
python3 scripts/replication_demo.py                  # реплікація, Stale Read, Read-Your-Own-Writes
python3 scripts/exp_replication_lag.py               # природний lag
python3 scripts/exp_db_failover.py                   # відмова Replica і Primary
python load-tests/run_suite.py replication           # Single Primary vs Primary + Replica (k6)
python3 scripts/update_readme.py                     # результати в README
```

На Windows замість `python3` — `python`.

---

## Лабораторна робота № 7: Шардинг замовлень

Мета: масштабувати запис і обсяг даних, які не масштабує реплікація з ЛР6 (кожна репліка зберігає й відтворює **всі** записи). Агрегат «замовлення» розподілено між незалежними шардами, маршрутизацію виконує застосунок.

### 1. Що змінено

| Компонент | Що зроблено |
|---|---|
| `docker-compose.yml` | Шарди **`shard-a`**, **`shard-b`** (`postgres:16-alpine`, 1 CPU кожен, `SHARD_CPUS`), власні volumes; змінні `SHARDING_ENABLED`, `SHARDS`, `SHARD_STRATEGY` для екземплярів |
| `db/shard-init.sql` | Схема шарду: `orders`, `order_items`, локальна послідовність `order_seq`, індекси під shard-local запити |
| `app/core/sharding.py` | **Shard Router**: shard key → віртуальний кошик → шард (Consistent Hashing), глобальні id без центрального генератора |
| `app/modules/orders/router.py` | Маршрутизація кожного запиту, Scatter-Gather для cross-shard запитів, `GET /orders/stats` |
| `app/modules/orders/service.py` | Дві сесії (`catalog` і `store`): одна БД — ACID-транзакція, різні БД — **Saga з компенсацією** |
| `app/core/shard_admin.py` | `GET /shards` (розподіл даних і записів), `GET /shards/locate` (куди потрапить ключ) |
| `migrations/versions/0002_*` | `orders.id` → BIGINT (id містить seq, вузол і кошик) |
| `scripts/`, `load-tests/` | Демонстрація, генерація даних, Hot Shard, Cross-Shard, модель решардингу, k6-сценарій D і експеримент `sharding` |

Режим без шардингу збережено: `SHARDING_ENABLED=false` повертає поведінку ЛР6 (замовлення в основній БД).

### 2. Архітектура

```mermaid
flowchart LR
    client["Клієнти"]
    subgraph net["Внутрішня мережа Docker"]
        lb["HAProxy :8000"]
        subgraph pool["app-1 · app-2 · app-3"]
            sr["Shard Router<br/>customer_id → bucket 0..1023 → шард"]
            rr["Read Router (ЛР6)"]
        end
        subgraph catalog["Основна БД: довідкові дані"]
            primary[("Primary · db<br/>клієнти, ресторани, меню, кур'єри")]
            replica[("Replica · db-replica")]
        end
        subgraph shards["Шарди замовлень"]
            sa[("Shard A · shard-a<br/>orders + order_items<br/>~50% кошиків")]
            sb[("Shard B · shard-b<br/>orders + order_items<br/>~50% кошиків")]
        end
        redis[("Redis · кеш")]
    end
    client --> lb --> pool
    sr -- "shard-local: за customer_id або id" --> sa
    sr -- "shard-local" --> sb
    sr -. "scatter-gather: аналітика, замовлення ресторану" .-> sa
    sr -. "scatter-gather" .-> sb
    rr --> primary
    rr --> replica
    primary == "WAL streaming" ==> replica
    pool --- redis
```

Чому шардуються лише замовлення: це агрегат, що росте необмежено (кожне замовлення назавжди) і отримує більшість записів (створення, 6–7 змін статусу, призначення кур'єра). Довідкові дані малі, читаються значно частіше, ніж змінюються, і вже масштабовані кешем (ЛР4) та реплікою (ЛР6). Кожен шард у продакшені може мати свою репліку (топологія ЛР6); тут шарди без реплік, щоб не подвоювати кількість контейнерів на одній машині.

### 3. Вибір Shard Key

| Кандидат | Cardinality | Query Locality | Рівномірність запису | Висновок |
|---|---|---|---|---|
| `order_id` (сурогатний автоінкремент) | максимальна | **погана**: історія клієнта і замовлення ресторану розкидані по всіх шардах, кожен такий запит — fan-out; послідовні id ще й «гріють» один шард при діапазонному розбитті | рівномірна при хешуванні | ключ «наосліп»: не враховує, як дані читаються |
| `restaurant_id` | **низька**: десятки-сотні ресторанів | замовлення ресторану — 1 шард | **нерівномірна**: популярний ресторан у пік (гарячий тенант) створює Hot Shard, і розбити один ключ на кілька шардів неможливо | відхилено (див. експеримент Hot Shard) |
| **`customer_id`** | висока: тисячі-мільйони клієнтів | історія клієнта і всі його замовлення — 1 шард; замовлення за id — 1 шард (кошик вшитий в id) | рівномірна: навіть найактивніший клієнт робить кілька замовлень на день | **обрано** |

Ціна вибору: запити «за рестораном» і аналітика стають cross-shard (scatter-gather). Для ресторанного кабінету в продакшені додали б окрему проєкцію «замовлення ресторану», шардовану за `restaurant_id` і заповнювану асинхронно (CQRS).

### 4. Shard Router

Маршрутизація програмна (Application-Level Sharding), у два кроки — **Virtual Buckets**:

```
customer_id --md5 % 1024--> bucket --кільце consistent hashing (128 vnodes на шард)--> shard-a | shard-b
```

- 1024 віртуальних кошики — постійна величина. Шард володіє набором кошиків. Додавання шарду — це перенесення частини кошиків, а не перерахунок для кожного ключа.
- Хеш `md5`, а не вбудований `hash()` Python: той рандомізований між процесами, і різні екземпляри розкладали б ключі по-різному. Таблиця «кошик → шард» обчислюється з конфігурації однаково на кожному екземплярі, без спільного стану (stateless, ЛР2).
- **Глобально унікальний id без центрального генератора:** `id = (seq << 16) | (node << 10) | bucket`. `seq` — локальна послідовність шарду, `node` — постійний номер фізичного шарду (пара node + seq унікальна), `bucket` — 10 молодших бітів. Тому `GET /orders/{id}` іде прямо на потрібний шард без пошуку, і навіть після перенесення кошика id залишається правильним.

| Запит | Тип | Шардів |
|---|---|---|
| `POST /orders` | shard-local, за `customer_id` | 1 |
| `GET /orders/{id}`, `PATCH .../status`, `POST .../assign-courier` | shard-local, кошик з id | 1 |
| `GET /orders?customer_id=` | shard-local | 1 |
| `GET /orders?restaurant_id=`, `GET /orders?status=` | **cross-shard**, scatter-gather + злиття відсортованих списків | усі |
| `GET /orders/stats` | **cross-shard**, агрегація в застосунку | усі |

Заголовки відповіді: `X-Shard` (які шарди), `X-Shard-Fanout` (скільки), `X-Shard-Strategy`. Діагностика: `GET /shards`, `GET /shards/locate?customer_id=1&restaurant_id=1`, `GET /shards/locate?order_id=...`.

Стратегії (`SHARD_STRATEGY`) для порівняння: `customer-hash` (обрана), `customer-mod` (`customer_id % N`), `restaurant-mod` (`restaurant_id % N`).

Демонстрація для захисту (маршрутизація, детермінованість, local vs cross-shard, Saga):

```bash
python3 scripts/shard_demo.py
```

Вручну:

```bash
curl -s "localhost:8000/shards/locate?customer_id=1&restaurant_id=1"        # кошик і шард, без звернення до БД
curl -si -X POST localhost:8000/orders -H "Content-Type: application/json" \
  -d '{"customer_id":1,"restaurant_id":1,"delivery_address":"x","delivery_lat":50.44,"delivery_lng":30.51,"items":[{"menu_item_id":1,"quantity":1}]}' | grep -i x-shard
docker compose exec shard-a psql -U globus -d globus -c "SELECT id, customer_id, id & 1023 AS bucket FROM orders ORDER BY created_at DESC LIMIT 3"
docker compose exec shard-b psql -U globus -d globus -c "SELECT id, customer_id, id & 1023 AS bucket FROM orders ORDER BY created_at DESC LIMIT 3"
```

### 5. Розподіл даних (Dataset Distribution Baseline)

`python3 scripts/exp_shard_distribution.py`: 300 нових клієнтів, 3000 замовлень через API (16 потоків), стратегія `customer-hash`.

<!-- RESULTS:shard_distribution -->
Стратегія `customer-hash`, ключ `customer_id`. Згенеровано 3000 замовлень від 300 клієнтів за 10 с (помилок: 0).

| Шард / Вузол | Кошиків | Кількість записів (orders) | Частка даних (%) | Нових замовлень у тесті | Частка Write Operations (%) | Розмір БД, МБ |
|---|---|---|---|---|---|---|
| shard-a (вузол 1) | 534 | 1457 | 48.6 | 1457 (48.6%) | 48.4 | 8.4 |
| shard-b (вузол 2) | 490 | 1543 | 51.4 | 1543 (51.4%) | 51.6 | 8.5 |

Write Operations = INSERT в orders і order_items + UPDATE в orders за час тесту (pg_stat_user_tables).
<!-- /RESULTS:shard_distribution -->

Розподіл визначається кількістю **ключів**, а не записів: якщо клієнтів мало, кожен «важить» багато, і відхилення помітне; з ростом кількості клієнтів частки наближаються до часток кошиків.

### 6. Hot Shard і вирівнювання

`python3 scripts/exp_hot_shard.py`: однакове навантаження записом для трьох стратегій; 80% замовлень іде в один популярний ресторан (гарячий тенант), клієнти випадкові. Кожен шард обмежено 1 CPU.

<!-- RESULTS:hot_shard -->
Ліміт CPU кожного шарду на час тесту: 0.2. Навантаження: 24 потоків × 25 с, лише `POST /orders`; 80% замовлень у ресторан 1 «Pizza Napoli», решта рівномірно в інші 1.

| Стратегія | Шард | Частка записів (%) | p50, мс | p95, мс | p99, мс | CPU шарду | Замовлень/с (усього) | p99 усього, мс |
|---|---|---|---|---|---|---|---|---|
| restaurant-mod | shard-a | 19.5 | 18 | 170 | 293 | 3.29% | 207 | 614 |
|  | shard-b | 80.5 | 98 | 344 | 706 | 20.43% |  |  |
| customer-mod | shard-a | 49.0 | 48 | 279 | 492 | 14.34% | 288 | 551 |
|  | shard-b | 51.0 | 38 | 226 | 672 | 14.64% |  |  |
| customer-hash | shard-a | 47.1 | 58 | 265 | 524 | 15.68% | 297 | 402 |
|  | shard-b | 52.9 | 36 | 214 | 362 | 17.06% |  |  |

![Частка записів по шардах](docs/hot_shard.svg)

![p99 по шардах](docs/hot_shard_p99.svg)
<!-- /RESULTS:hot_shard -->

З ключем `restaurant_id` гарячий тенант = гарячий шард: майже всі записи йдуть на один вузол, його CPU в стелі, а другий простоює; хешування тут не допомагає, бо гарячий **один ключ**. Перехід на ключ з високою кардинальністю (`customer_id`) розбиває навантаження ресторану між шардами. `customer-mod` теж рівномірний, але при зміні кількості шардів переносить майже всі дані (наступний пункт), тому обрано `customer-hash` з віртуальними кошиками.

### 7. Cross-Shard запити

`python3 scripts/exp_cross_shard.py`: послідовні запити, по 100 кожного типу.

<!-- RESULTS:cross_shard -->
100 послідовних запитів на тип; шардів у кластері: 2.

| Запит | Шардів опитано | Рядків з шардів (макс.) | p50, мс | p95, мс |
|---|---|---|---|---|
| Shard-local: замовлення за id | 1 | 1 | 2.4 | 4.3 |
| Shard-local: історія клієнта (limit 20) | 1 | 20 | 3.9 | 5.6 |
| Cross-shard: замовлення ресторану (limit 20) | 2 | 40 | 3.6 | 4.4 |
| Cross-shard: глибока сторінка (offset 80, limit 20) | 2 | 200 | 6.4 | 19.7 |
| Cross-shard: аналітика по всіх шардах | 2 | агрегати | 2.2 | 4.1 |
<!-- /RESULTS:cross_shard -->

Ціна scatter-gather:

- затримка = найповільніший шард + злиття (хвостова затримка росте з кількістю шардів: ймовірність, що хоч один шард повільний, збільшується);
- ресурси: кожен fan-out займає з'єднання і CPU на **кожному** шарді, тож cross-shard запити не масштабуються додаванням шардів, а навпаки дорожчають;
- пагінація: для сторінки `offset + limit` кожен шард віддає `offset + limit` рядків, глибокі сторінки дорожчають лінійно (у продакшені — keyset-пагінація за `created_at`);
- часткова відмова: якщо шард лежить, `GET /orders/stats` повертає часткову відповідь з `"partial": true` і `missing_shards`, а shard-local запити до живих шардів працюють як завжди (на кожному екземплярі `/health` показує стан шардів, але недоступний шард не робить екземпляр «хворим»).

### 8. Cross-Shard транзакції: Saga

Призначення кур'єра змінює дві БД: кур'єр (основна БД) і замовлення (шард). Локальна ACID-транзакція охоплює лише одне з'єднання з однією БД, тож атомарно змінити обидва рядки неможливо.

| Підхід | Як | Плюси | Мінуси |
|---|---|---|---|
| 2PC (`PREPARE TRANSACTION` / `COMMIT PREPARED` у PostgreSQL) | координатор просить усіх учасників підготуватися, і лише якщо всі «готові» — фіксує | атомарність між БД | блокуючий: якщо координатор впаде після PREPARE, учасники тримають блокування до його повернення; потребує `max_prepared_transactions`, журналу координатора; повільно (2 мережеві раунди) |
| **Saga (обрано)** | послідовність локальних транзакцій; на кожен крок — компенсуюча дія | без глобальних блокувань, кожен крок — звичайна транзакція | проміжні стани видимі ззовні (немає ізоляції), компенсація має бути ідемпотентною |
| Перепроєктувати агрегат | тримати все, що змінюється разом, на одному шарді | справжня ACID | не завжди можливо: кур'єр обслуговує клієнтів з різних шардів |

Saga призначення кур'єра (`service.assign_courier`, оркестрація):

```
замовлення: SELECT ... FOR UPDATE на шарді (тримається до кінця)
T1  основна БД: найближчий вільний кур'єр -> BUSY, COMMIT          C1: кур'єр -> AVAILABLE, COMMIT
T2  шард:      order.courier_id = кур'єр, COMMIT
T2 впала -> ROLLBACK шарду, виконати C1 -> 503 saga_aborted (стан узгоджений, запит можна повторити)
```

Завершення замовлення (`DELIVERED` / `CANCELLED`): T1 — статус на шарді (джерело істини), T2 — звільнення кур'єра. Якщо T2 не вдалася, відкотити T1 вже не можна (замовлення доставлене), тож кур'єр лишається BUSY до повторної спроби. Вузьке місце Saga — збій **процесу** між кроками: тоді компенсація не виконається. Повне рішення — Transactional Outbox: кроки Saga записуються в таблицю подій тієї самої транзакції, а окремий процес гарантовано доводить або компенсує незавершені Saga.

Без шардингу (`SHARDING_ENABLED=false`) обидві сесії — це одна сесія, і ці операції виконуються однією ACID-транзакцією, як у ЛР1–ЛР6.

Демонстрація компенсації: `scripts/shard_demo.py`, крок 4. Заголовок `X-Saga-Fault: after-reserve` (працює лише при `SAGA_FAULT_INJECTION=true`, навчальний стенд) імітує збій між T1 і T2.

### 9. Решардинг і Consistent Hashing

`python3 scripts/resharding_model.py`: 100 000 ключів, яка частка змінює шард при розширенні кластера.

<!-- RESULTS:resharding -->
| Перехід | Modulo `key % N`, % ключів переїжджає | Consistent hashing, 1 vnode | 16 vnodes | 128 vnodes | Virtual buckets 1024 + кільце 128 vnodes (наша схема) | Теоретичний мінімум k/(N+k) |
|---|---|---|---|---|---|---|
| 2 -> 3 | 66.7 | 67.0 | 25.6 | 32.5 | 30.0 (309 з 1024 кошиків) | 33.3 |
| 2 -> 4 | 50.0 | 67.0 | 42.9 | 50.9 | 48.2 (495 з 1024 кошиків) | 50.0 |
| 3 -> 4 | 75.0 | 40.1 | 25.8 | 27.1 | 27.2 (280 з 1024 кошиків) | 25.0 |
| 4 -> 5 | 80.0 | 24.7 | 11.3 | 20.0 | 19.0 (195 з 1024 кошиків) | 20.0 |

Рівномірність (наскільки найбільший шард перевищує ідеальну частку), 4 шарди:

| Віртуальних вузлів на шард | Перевищення ідеалу, % |
|---|---|
| 1 | 60.5 |
| 4 | 45.2 |
| 16 | 16.3 |
| 64 | 17.0 |
| 128 | 8.6 |
| 256 | 8.8 |

![Решардинг](docs/resharding.svg)
<!-- /RESULTS:resharding -->

**Модель.** При переході з N до N + k шардів, щоб кожен мав рівну частку, мінімум ключів, які мусять переїхати, дорівнює частці нових шардів: k / (N + k). Для 2 → 3 це 1/3.

**Наївне modulo.** Ключ лишається на місці, лише якщо `key % N == key % (N + k)`. Для N → N + 1 це виконується для частки 1/(N + 1) ключів, тобто переїжджає N/(N + 1): 67% при 2 → 3, 75% при 3 → 4, 80% при 4 → 5, і далі прямує до 100%. Під час такої міграції майже весь набір даних копіюється між вузлами. Виняток — подвоєння (2 → 4): `key % 4` завжди дорівнює `key % 2` або `key % 2 + 2`, тож переїжджає рівно половина; але кластер не завжди зручно саме подвоювати.

**Consistent hashing.** Ключі й шарди розміщено на одному кільці хешів, ключ належить першому шарду за годинниковою стрілкою. Новий шард забирає лише сусідні ділянки кільця — частку близько 1/(N + 1). З одним вузлом на шард ділянки дуже нерівні (у моделі найбільший шард перевантажений на десятки відсотків); **віртуальні вузли** (128 точок на шард) усереднюють розміри ділянок.

**Virtual buckets поверх кільця (наша схема).** Ключ → один з 1024 кошиків; на кільці розміщено кошики. Решардинг переносить цілі кошики (у моделі 2 → 3: близько 30% кошиків), а дані кошика вибираються одним запитом `WHERE (id & 1023) = :bucket` (індекс `ix_orders_bucket`). Порядок решардингу без простою: новий шард підключено → кошики копіюються → для кошика, що переїжджає, запис коротко призупиняється, дописується різниця → таблиця «кошик → шард» оновлюється на всіх екземплярах → старі копії видаляються.

### 10. Single Node vs Sharded Cluster (k6)

Сценарії k6 з ЛР5: **B** (запис: 70% `POST /orders`, 30% геопозиція кур'єрів) і новий **D** (`load-tests/scenario_d_orders.js`: shard-local `GET /orders?customer_id` і fan-out `GET /orders?restaurant_id`). Обидві топології мають однакові вузли (`postgres:16-alpine`, 1 CPU), щоб порівнювати саме кількість шардів: Single Database Node = 1 шард, Sharded Cluster = 2 шарди. 3 екземпляри по 1 CPU.

```bash
python3 load-tests/run_suite.py sharding      # ~20 хв, таблиця results/sharding_perf.md
python3 scripts/update_readme.py
```

<!-- RESULTS:sharding_perf -->
#### запис: 70% POST /orders + 30% геопозиція (`scenario_b_write`)

| VUs | RPS: 1 шард | RPS: 2 шарди | Приріст | p95, мс: 1 / 2 | p99, мс: 1 / 2 | Помилки, %: 1 / 2 | CPU shard-a: 1 / 2 | CPU shard-b | CPU основної БД: 1 / 2 |
|---|---|---|---|---|---|---|---|---|---|
| 10 | 785 | 777 | -1% | 21 / 21 | 43 / 43 | 0.0 / 0.0 | 44.6 / 25.9 | 21.8 | 75.3 / 80.5 |
| 25 | 671 | 664 | -1% | 106 / 106 | 177 / 177 | 0.0 / 0.0 | 46.1 / 28.8 | 23.9 | 201.4 / 202.4 |
| 50 | 695 | 682 | -2% | 207 / 223 | 301 / 322 | 0.0 / 0.0 | 47.2 / 27.2 | 24.4 | 164.1 / 196.3 |
| 100 | 698 | 652 | -7% | 439 / 498 | 664 / 867 | 0.0 / 0.0 | 53.8 / 30.4 | 24.5 | 156.2 / 143.5 |
| 200 | 694 | 707 | +2% | 951 / 1026 | 1447 / 1555 | 0.0 / 0.0 | 48.5 / 28.8 | 25.1 | 102.4 / 159.7 |

Точка насичення: 1 шард — 10 VUs (~785 RPS); 2 шарди — 10 VUs (~777 RPS).

#### shard-local: GET /orders?customer_id (`scenario_d_orders`, QUERY=local)

| VUs | RPS: 1 шард | RPS: 2 шарди | Приріст | p95, мс: 1 / 2 | p99, мс: 1 / 2 | Помилки, %: 1 / 2 | CPU shard-a: 1 / 2 | CPU shard-b | CPU основної БД: 1 / 2 |
|---|---|---|---|---|---|---|---|---|---|
| 10 | 1899 | 1859 | -2% | 8 / 8 | 28 / 30 | 0.0 / 0.0 | 74.6 / 45.4 | 35.5 | 5.8 / 3.7 |
| 25 | 1607 | 1754 | +9% | 53 / 37 | 105 / 84 | 0.0 / 0.0 | 84.8 / 40.1 | 30.9 | 0.5 / 2.2 |
| 50 | 1611 | 1496 | -7% | 106 / 109 | 168 / 240 | 0.0 / 0.0 | 82.7 / 40.9 | 31.2 | 2.3 / 2.2 |
| 100 | 1558 | 1614 | +4% | 191 / 258 | 329 / 439 | 0.0 / 0.0 | 88.0 / 36.8 | 30.0 | 2.4 / 0.4 |
| 200 | 1657 | 1591 | -4% | 472 / 451 | 993 / 1051 | 0.0 / 0.0 | 82.8 / 36.6 | 34.2 | 7.1 / 3.9 |

Точка насичення: 1 шард — 10 VUs (~1899 RPS); 2 шарди — 10 VUs (~1859 RPS).

#### cross-shard: GET /orders?restaurant_id (`scenario_d_orders`, QUERY=fanout)

| VUs | RPS: 1 шард | RPS: 2 шарди | Приріст | p95, мс: 1 / 2 | p99, мс: 1 / 2 | Помилки, %: 1 / 2 | CPU shard-a: 1 / 2 | CPU shard-b | CPU основної БД: 1 / 2 |
|---|---|---|---|---|---|---|---|---|---|
| 10 | 1433 | 892 | -38% | 12 / 35 | 36 / 49 | 0.0 / 0.0 | 68.7 / 38.6 | 32.6 | 2.7 / 0.6 |
| 25 | 1219 | 813 | -33% | 66 / 87 | 118 / 198 | 0.0 / 0.0 | 77.8 / 41.7 | 37.2 | 4.1 / 2.6 |
| 50 | 1302 | 809 | -38% | 129 / 225 | 203 / 319 | 0.0 / 0.0 | 69.0 / 36.2 | 33.5 | 4.0 / 1.9 |
| 100 | 1273 | 769 | -40% | 234 / 543 | 550 / 974 | 0.0 / 0.0 | 72.5 / 36.7 | 33.5 | 7.3 / 7.1 |
| 200 | 1250 | 700 | -44% | 853 / 1697 | 2128 / 3267 | 0.0 / 0.0 | 63.5 / 28.3 | 27.8 | 2.4 / 2.2 |

Точка насичення: 1 шард — 10 VUs (~1433 RPS); 2 шарди — 10 VUs (~892 RPS).
<!-- /RESULTS:sharding_perf -->

**Висновок.** Розподіл навантаження доведено: з одним шардом `shard-a` обробляє все (CPU 45–88%), з двома навантаження ділиться майже порівну (26–45% і 22–37%). Пропускна здатність запису і shard-local читань при цьому не змінилась (від −7% до +9%), бо шард не був вузьким місцем: навіть один шард на запису використовував близько половини свого 1 CPU. Межею були основна БД (кожне замовлення спершу перевіряє клієнта, ресторан і меню в ній; CPU 75–200% в емуляції x86) і сам хост (3 екземпляри по 1 CPU, k6, усі бази на 10 ядрах, насичення вже на 10 VUs). Ефект шардингу на запис з'являється, коли вузьким місцем стає сама БД замовлень: в експерименті Hot Shard з лімітом 0.2 CPU на шард рівномірний розподіл (`customer-hash`) дав на 43% більше замовлень/с, ніж гарячий шард (`restaurant-mod`). Натомість ціна cross-shard запитів виміряна однозначно: fan-out на 2 шарди дав на 33–44% менше RPS, ніж на одному вузлі, а p99 при 200 VUs зріс з 2.1 до 3.3 с, бо кожен такий запит займає з'єднання на всіх шардах, а застосунок зливає результати. Тому ключ шардингу обирають так, щоб найчастіші запити були shard-local, а fan-out лишався для рідкісної аналітики.

### 11. Теорія

**Партиціювання, шардинг, реплікація.**

| | Що ділиться | Де | Що масштабує |
|---|---|---|---|
| Партиціювання | таблиця на частини (за діапазоном дат, списком, хешем) | **в межах одного сервера** (`PARTITION BY` у PostgreSQL) | швидкість запитів і обслуговування великих таблиць (відсікання партицій, швидке видалення старих даних), але не ресурси сервера |
| Шардинг | набір даних на частини | **на різних серверах**, кожен має лише свою частину | запис, обсяг даних, ресурси: кожен новий шард додає CPU, пам'ять і диск |
| Реплікація (ЛР6) | нічого: **копія** всіх даних | на різних серверах | читання і відмовостійкість; запис не масштабує |

Їх поєднують: кожен шард має репліки, а великі таблиці на шарді партиціюються за часом.

**Distributed JOINs.** JOIN між таблицями на різних шардах база виконати не може. Варіанти: розташувати разом те, що з'єднується (co-location: замовлення і його позиції на одному шарді — тому `order_items` шардуються разом з `orders`), денормалізувати (позиція замовлення зберігає назву й ціну страви, ЛР1), або з'єднувати в застосунку (дані ресторану беремо з основної БД / кешу). Броадкаст-JOIN з усіма шардами дорогий і погано масштабується.

**Unique constraints.** Унікальність діє лише в межах шарду. Глобально унікальне поле (наприклад, номер телефону) або стає ключем шардингу, або перевіряється в окремому глобальному сервісі / таблиці. Тому телефони клієнтів лишились в основній БД з `UNIQUE`, а id замовлень зроблено унікальними за побудовою (номер вузла + локальна послідовність), без звернення до інших шардів.

**2PC і Saga** — див. розділ 8.

**Consistent Hashing** — див. розділ 9.

### 12. Як відтворити

```bash
docker compose up -d --build                     # + shard-a, shard-b (схема створюється автоматично)
docker compose exec app1 python -m app.seed
python3 scripts/shard_demo.py                    # маршрутизація, local vs cross-shard, Saga
python3 scripts/exp_shard_distribution.py        # Data Distribution Matrix
python3 scripts/exp_hot_shard.py                 # Hot Shard: restaurant-mod / customer-mod / customer-hash
python3 scripts/exp_cross_shard.py               # Shard-local vs Cross-shard
python3 scripts/resharding_model.py              # modulo vs consistent hashing
python3 load-tests/run_suite.py sharding         # 1 шард vs 2 шарди (k6)
python3 scripts/update_readme.py
```

Замовлення, створені до ЛР7, лишились в основній БД і з увімкненим шардингом не видні (це тестові дані); `SHARDING_ENABLED=false` показує їх знову. Скрипти `exp_hot_shard.py` і `run_suite.py sharding` очищають шарди перед кожним прогоном.
