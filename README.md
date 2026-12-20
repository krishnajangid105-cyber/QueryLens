# QueryLens

PostgreSQL execution-plan profiler + hypothetical index advisor. Everything the advisor recommends is costed with
**HypoPG** (planner cost only, no real index is ever built during advising).

| Capability | Module |
|---|---|
| Parse `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`; flag Seq Scans, Nested Loop blowups, sort/hash/agg disk spills, row-estimate errors, index-filter waste | `plan_parser.py` |
| `sqlglot` extraction of equality / range / IN / join / sort / IS NULL predicates (incl. `lower(col)`, `$1`/`%s` params, aliases, CTEs, subqueries) | `sql_analysis.py` |
| Candidate B-Trees: composite (**equality → sort → range**), join-first, single, **partial**, **covering (INCLUDE)**, expression | `candidates.py` |
| HypoPG costing + greedy multi-query selection (each pick re-costed on top of earlier picks; unused candidates rejected) | `hypopg_eval.py`, `advisor.py` |
| Duplicate / redundant-prefix / unused / INVALID index detection | `redundant.py` |
| N+1 detection from Postgres logs | `nplus1.py` |
| `CREATE INDEX CONCURRENTLY` migration export (SQL/Flyway or Alembic) | `migration.py` |
| Before/after latency benchmark | `benchmark.py` |
| FastAPI + HTMX UI, CLI | `web/`, `cli.py` |

## Quick start (Docker)

```bash
docker compose up -d --build        # first start seeds ~3M orders / 6M order_items: allow a few minutes
docker compose logs -f db           # wait for "database system is ready to accept connections"
open http://localhost:8000          # UI (pick a demo query -> Profile plan / Advise indexes)

docker compose run --rm app querylens benchmark      # real before/after latency
docker compose run --rm app querylens advise --demo --export /tmp/m.sql
docker compose run --rm app querylens indexes
docker compose run --rm app querylens nplus1 demo/nplus1_sample.log
```
Smaller seed for a laptop: `SEED_ORDERS=500000 SEED_ITEMS=1000000 docker compose up -d --build`.
Postgres is also exposed on `localhost:5433` (user/pass `querylens`, db `shop`).

## Without Docker
`pip install -e .[dev]`, a PostgreSQL 14+ with `CREATE EXTENSION hypopg;`, then
`export QUERYLENS_DSN=postgresql://user:pw@host/db` and use the CLI (`querylens --help`).
`querylens profile --plan saved_plan.json` works offline with no database at all.

## The demo workload (each query has a different bottleneck)
| Query | Bottleneck | What QueryLens finds |
|---|---|---|
| recent orders for a customer | Seq Scan / wrong index + sort | `(customer_id, status, created_at DESC)` |
| pending orders, last 2 days | low-selectivity index, filter in heap | `INDEX_FILTER_WASTE`, index on `created_at` / partial candidate |
| customer top products (join) | Hash Join over a 6M-row Seq Scan | `order_items(order_id)` |
| orders last 30 days sorted by total | sort spills at `work_mem=2MB` | `SORT_SPILL` + work_mem hint |
| platinum customers in DE × orders | correlated columns → 10× misestimate | `ROW_MISESTIMATE` → `CREATE STATISTICS` |

The seed also plants a duplicate index, a prefix-redundant index and never-used indexes for `querylens indexes`.

## Design notes and limits
- **Ordering rule**: equality columns (most selective first when `pg_stats` exist) → ORDER BY columns (direction/NULLS preserved) → first range column. `IN (...)` lists rank as ranges because they break index order.
- **Partial indexes** are proposed only for `IS NULL`, booleans, and enum-like columns (≤20 distinct) whose value has ≤5% frequency in `pg_stats` MCVs.
- **Costs are planner estimates**, not wall time. Benchmark before shipping; indexes also cost writes and disk (sizes come from `hypopg_relation_size`).
- Queries with `$n` placeholders: pass `--params '[...]'`, otherwise PostgreSQL 16+ `GENERIC_PLAN` is used (generic-plan costs can differ from custom plans).
- `EXPLAIN ANALYZE` really executes the statement, so it runs in a rolled-back transaction and non-SELECTs need `--allow-dml`.
- Predicate extraction covers SELECT (incl. CTEs/subqueries). UPDATE/DELETE can be *profiled* but are not yet mined for candidates. LIKE-prefix, OR-branches and expression predicates other than `lower/upper` are ignored.
- "Unused" indexes are only a hint: check `stats_reset`, replicas and rare batch jobs. Their drops are emitted commented-out.
- Migrations must run outside a transaction (`CONCURRENTLY`); the export sets `lock_timeout`, uses `IF NOT EXISTS`, ends with an INVALID-index check and a rollback section.

## Tests
`pytest` — 15 unit tests (no DB) + an integration test that auto-skips unless the demo DB is reachable.
