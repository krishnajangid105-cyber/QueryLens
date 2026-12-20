#!/bin/bash
set -euo pipefail
echo "Seeding ${SEED_ORDERS:-3000000} orders / ${SEED_ITEMS:-6000000} order_items (this takes a few minutes)..."
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v customers="${SEED_CUSTOMERS:-200000}" -v products="${SEED_PRODUCTS:-20000}" \
  -v orders="${SEED_ORDERS:-3000000}" -v items="${SEED_ITEMS:-6000000}" \
  -f /docker-entrypoint-initdb.d/seed.sql
