-- Run via 03_seed.sh; sizes come from psql variables (:customers, :orders, :items, :products)
SELECT setseed(0.42);

INSERT INTO customers
SELECT g, 'user' || g || '@example.com', country,
       CASE WHEN country = 'DE' THEN 'platinum' WHEN g % 10 = 0 THEN 'gold' ELSE 'standard' END,  -- tier correlated with country
       now() - random() * interval '1500 days', random() < 0.9
FROM (SELECT g, (ARRAY['US','IN','GB','DE','FR','CA','AU','AE','BR','JP'])[1 + floor(random() * 10)::int] AS country
      FROM generate_series(1, :customers) g) s;

INSERT INTO products
SELECT g, 'SKU-' || lpad(g::text, 7, '0'), 'cat' || (g % 40), round((random() * 500 + 1)::numeric, 2)
FROM generate_series(1, :products) g;

INSERT INTO orders
SELECT g, 1 + floor(:customers * power(random(), 2))::bigint,           -- skewed: low customer ids are hot
       CASE WHEN r < 0.80 THEN 'delivered' WHEN r < 0.92 THEN 'shipped' WHEN r < 0.97 THEN 'processing'
            WHEN r < 0.99 THEN 'pending' ELSE 'cancelled' END,
       round((random() * 1000)::numeric, 2), created,
       CASE WHEN r < 0.92 THEN created + interval '2 days' END,
       CASE WHEN random() < 0.05 THEN md5(g::text) END
FROM (SELECT g, random() AS r, now() - random() * interval '730 days' AS created
      FROM generate_series(1, :orders) g) s;

INSERT INTO order_items
SELECT g, 1 + floor(random() * :orders)::bigint, 1 + floor(random() * :products)::bigint,
       1 + floor(random() * 5)::int, round((random() * 200 + 1)::numeric, 2)
FROM generate_series(1, :items) g;

ALTER TABLE customers ADD PRIMARY KEY (id);
ALTER TABLE products ADD PRIMARY KEY (id);
ALTER TABLE orders ADD PRIMARY KEY (id);
ALTER TABLE order_items ADD PRIMARY KEY (id);

-- Deliberately imperfect indexes so the hygiene scanner has something to find
CREATE INDEX idx_customers_email ON customers (email);
CREATE INDEX idx_customers_email_dup ON customers (email);            -- exact duplicate
CREATE INDEX idx_customers_country ON customers (country);            -- prefix of the next one
CREATE INDEX idx_customers_country_tier ON customers (country, tier);
CREATE INDEX idx_orders_notes ON orders (notes);                       -- never queried
CREATE INDEX idx_orders_status ON orders (status);                     -- low selectivity

ANALYZE;
