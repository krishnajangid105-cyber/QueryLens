CREATE TABLE customers (
  id bigint NOT NULL, email text NOT NULL, country text NOT NULL, tier text NOT NULL,
  created_at timestamptz NOT NULL, is_active boolean NOT NULL);
CREATE TABLE products (
  id bigint NOT NULL, sku text NOT NULL, category text NOT NULL, price numeric(10,2) NOT NULL);
CREATE TABLE orders (
  id bigint NOT NULL, customer_id bigint NOT NULL, status text NOT NULL, total numeric(12,2) NOT NULL,
  created_at timestamptz NOT NULL, shipped_at timestamptz, notes text);
CREATE TABLE order_items (
  id bigint NOT NULL, order_id bigint NOT NULL, product_id bigint NOT NULL,
  quantity int NOT NULL, unit_price numeric(10,2) NOT NULL);
