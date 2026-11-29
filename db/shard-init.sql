-- ЛР7: схема шарду замовлень. Виконується один раз при створенні volume шарду.
-- Тут лише агрегат «замовлення». Зовнішніх ключів на клієнтів, ресторани, страви та кур'єрів немає:
-- ці таблиці живуть в іншій БД, а FOREIGN KEY між базами неможливий. Цілісність перевіряє застосунок
-- (create_order читає клієнта, ресторан і страви з основної БД перед записом).

CREATE TYPE order_status AS ENUM ('CREATED', 'ACCEPTED', 'COOKING', 'READY', 'PICKED_UP', 'DELIVERED', 'CANCELLED');

-- Локальна послідовність шарду. Глобальну унікальність id дає номер вузла, вшитий у id.
CREATE SEQUENCE order_seq AS BIGINT;

CREATE TABLE orders (
    id               BIGINT PRIMARY KEY,           -- (seq << 16) | (node << 10) | bucket
    customer_id      INTEGER NOT NULL,
    restaurant_id    INTEGER NOT NULL,
    courier_id       INTEGER,
    status           order_status NOT NULL DEFAULT 'CREATED',
    delivery_address VARCHAR(255) NOT NULL,
    delivery_lat     DOUBLE PRECISION NOT NULL,
    delivery_lng     DOUBLE PRECISION NOT NULL,
    total_amount     NUMERIC(10, 2) NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_orders_customer_created ON orders (customer_id, created_at DESC);
CREATE INDEX ix_orders_restaurant_created ON orders (restaurant_id, created_at DESC);
CREATE INDEX ix_orders_status ON orders (status);
CREATE INDEX ix_orders_courier_id ON orders (courier_id);
CREATE INDEX ix_orders_created ON orders (created_at DESC);
-- Віртуальний кошик зберігається в id: при решардингу кошик вибирається як WHERE (id & 1023) = :bucket.
CREATE INDEX ix_orders_bucket ON orders ((id & 1023));

CREATE TABLE order_items (
    id           BIGSERIAL PRIMARY KEY,
    order_id     BIGINT NOT NULL REFERENCES orders (id) ON DELETE CASCADE,  -- той самий шард: FK можливий
    menu_item_id INTEGER NOT NULL,
    name         VARCHAR(150) NOT NULL,
    unit_price   NUMERIC(10, 2) NOT NULL,
    quantity     INTEGER NOT NULL CHECK (quantity > 0)
);
CREATE INDEX ix_order_items_order_id ON order_items (order_id);
