-- Synthetic orders with repeated prices. Loaded before every case and excluded from measurement.
CREATE TABLE orders (id INTEGER PRIMARY KEY);
CREATE TABLE items (
    order_id INTEGER PRIMARY KEY REFERENCES orders (id),
    amount_cents INTEGER NOT NULL
);
WITH RECURSIVE sequence (value) AS (SELECT 1 UNION ALL SELECT value + 1 FROM sequence WHERE value < 100)
INSERT INTO orders (id) SELECT value FROM sequence;
INSERT INTO items (order_id, amount_cents) SELECT id, 100 + ((id - 1) % 4) * 25 FROM orders;
