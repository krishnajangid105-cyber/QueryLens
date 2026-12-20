import json

from querylens.candidates import IndexCandidate, generate_candidates, drop_existing
from querylens.catalog import Catalog, ColumnStats, ExistingIndex, IndexKey
from querylens.migration import export_alembic, export_sql
from querylens.nplus1 import detect_n_plus_one, fingerprint, parse_log
from querylens.plan_parser import analyze_plan, parse_plan
from querylens.redundant import analyze_indexes
from querylens.sql_analysis import analyze_query
from querylens.util import split_statements

CAT = Catalog.from_dict({"orders": ["id", "customer_id", "status", "created_at", "total", "shipped_at"],
                         "order_items": ["id", "order_id", "quantity"]})


def node(t, rows, act, ms, loops=1, children=(), **kw):
    d = {"Node Type": t, "Plan Rows": rows, "Actual Rows": act, "Actual Total Time": ms, "Actual Loops": loops,
         "Total Cost": 100.0, **kw}
    if children:
        d["Plans"] = list(children)
    return d


def wrap(plan, ex=100.0):
    return [{"Plan": plan, "Planning Time": 0.1, "Execution Time": ex}]


# ---- plan parser -----------------------------------------------------------
def test_seq_scan_flagged():
    p = node("Seq Scan", 10, 10, 90.0, **{"Relation Name": "orders", "Filter": "((status)::text = 'x'::text)",
                                          "Rows Removed by Filter": 999_990})
    r = parse_plan(wrap(p)); f = analyze_plan(r)
    assert f[0].kind == "SEQ_SCAN" and f[0].severity == "critical" and f[0].columns == ["status"]


def test_sort_spill_and_exclusive_time():
    scan = node("Seq Scan", 5000, 5000, 20.0, **{"Relation Name": "t"})
    srt = node("Sort", 5000, 5000, 60.0, children=[scan], **{"Sort Method": "external merge", "Sort Space Used": 9000,
                                                             "Sort Space Type": "Disk", "Sort Key": ["t.total DESC"]})
    r = parse_plan(wrap(srt)); f = analyze_plan(r)
    assert any(x.kind == "SORT_SPILL" for x in f)
    assert abs(r.root.exclusive_ms - 40.0) < 1e-9
    assert [x for x in f if x.kind == "SORT_SPILL"][0].columns == ["total"]


def test_nested_loop_blowup_and_misestimate_origin_only():
    outer = node("Seq Scan", 10, 50_000, 30.0, **{"Relation Name": "a", "Filter": "((x = 1) AND (y = 2))"})
    inner = node("Seq Scan", 1, 1, 0.01, loops=50_000, **{"Relation Name": "b", "Filter": "(a_id = a.id)",
                                                          "Rows Removed by Filter": 1000})
    nl = node("Nested Loop", 10, 50_000, 900.0, children=[outer, inner])
    f = analyze_plan(parse_plan(wrap(nl, 900.0)))
    kinds = [x.kind for x in f]
    assert "NESTED_LOOP_BLOWUP" in kinds
    mis = [x for x in f if x.kind == "ROW_MISESTIMATE"]
    assert len(mis) == 1 and mis[0].node_path == "0.0"           # origin, not the inherited join error
    assert "CREATE STATISTICS" in mis[0].suggestion


def test_limit_overestimate_not_flagged():
    scan = node("Seq Scan", 100_000, 10, 0.1, **{"Relation Name": "t"})
    lim = node("Limit", 10, 10, 0.2, children=[scan])
    assert not [x for x in analyze_plan(parse_plan(wrap(lim))) if x.kind == "ROW_MISESTIMATE"]


# ---- sql analysis + candidates ----------------------------------------------
def test_esr_ordering():
    a = analyze_query("SELECT id FROM orders WHERE created_at >= now() - interval '1 day' AND customer_id = 1 "
                      "AND status = 'x' ORDER BY total DESC", CAT)
    c = generate_candidates(a, CAT)[0]
    assert [k.sql() for k in c.keys] == ["customer_id", "status", "total DESC", "created_at"]  # equality -> sort -> range


def test_join_and_pk_probe():
    a = analyze_query("SELECT 1 FROM orders o JOIN order_items i ON i.order_id = o.id WHERE o.customer_id = 3", CAT)
    by_table = {x.table: x for x in a.accesses}
    assert by_table["order_items"].join == ["order_id"] and by_table["orders"].eq == ["customer_id"]
    ddls = [c.ddl() for c in generate_candidates(a, CAT)]
    assert "CREATE INDEX ON public.order_items (order_id)" in ddls


def test_partial_index_from_stats():
    cat = Catalog.from_dict({"orders": ["id", "status", "created_at"]})
    cat.stats[("public", "orders", "status")] = ColumnStats(5, 0.0, {"pending": 0.02, "done": 0.9})
    a = analyze_query("SELECT * FROM orders WHERE status = 'pending' AND created_at > now() - interval '2 days'", cat)
    p = [c for c in generate_candidates(a, cat) if c.kind == "partial"]
    assert p and p[0].where == "status = 'pending'" and p[0].keys[0].expr == "created_at"
    assert "WHERE status = 'pending'" in p[0].ddl()


def test_expression_and_null_partial():
    a = analyze_query("SELECT * FROM orders WHERE shipped_at IS NULL AND lower(status) = 'a'", CAT)
    ddls = [c.ddl() for c in generate_candidates(a, CAT)]
    assert any("(lower(status))" in d for d in ddls) and any("WHERE shipped_at IS NULL" in d for d in ddls)


def test_existing_index_suppresses_candidate():
    cat = Catalog.from_dict({"orders": ["customer_id", "status"]})
    cat.indexes.append(ExistingIndex("public", "orders", "ix", [IndexKey("customer_id"), IndexKey("status")]))
    c = IndexCandidate("public", "orders", (IndexKey("customer_id"),))
    keep, skipped = drop_existing([c], cat)
    assert not keep and skipped[0][1] == "ix"


def test_params_parse():
    a = analyze_query("SELECT * FROM orders WHERE customer_id = $1 AND status = %s ORDER BY created_at", CAT)
    assert a.accesses[0].eq == ["customer_id", "status"] and a.accesses[0].sort[0].expr == "created_at"


# ---- hygiene -----------------------------------------------------------------
def _ix(name, cols, **kw):
    return ExistingIndex("public", "t", name, [IndexKey(c) for c in cols], **kw)


def test_redundant_detection():
    idx = [_ix("pk", ["id"], unique=True, primary=True, backs_constraint=True, idx_scan=9),
           _ix("a", ["x"], idx_scan=5), _ix("a_dup", ["x"], idx_scan=5), _ix("ax", ["x", "y"], idx_scan=5),
           _ix("dead", ["z"], idx_scan=0), _ix("bad", ["w"], valid=False, idx_scan=1)]
    kinds = {i.index.name: i.kind for i in analyze_indexes(idx)}
    assert kinds == {"a_dup": "DUPLICATE", "a": "REDUNDANT_PREFIX", "dead": "UNUSED", "bad": "INVALID"}


# ---- N+1 / migration / util --------------------------------------------------------
def test_n_plus_one():
    log = "2026-12-18 10:00:00.000 UTC [1] LOG:  statement: SELECT id FROM users WHERE org = 1\n"
    log += "".join(f"2026-12-18 10:00:00.{i + 1:03d} UTC [1] LOG:  duration: 0.5 ms  statement: SELECT * FROM posts WHERE user_id = {i}\n"
                   for i in range(12))
    hit = detect_n_plus_one(parse_log(log))[0]
    assert hit.count == 12 and hit.table == "posts" and hit.filter_column == "user_id" and "ANY" in hit.suggestion
    same = "".join(f"2026-12-18 10:00:00.{i:03d} UTC [1] LOG:  statement: SELECT 1 FROM x WHERE a = 1\n" for i in range(9))
    assert not detect_n_plus_one(parse_log(same))        # identical statements are not N+1


def test_fingerprint_collapses_literals():
    assert fingerprint("select * from a where id in (1,2,3) and n = 'x'") == fingerprint("select * from a where id in (9) and n = 'y'")


def test_migration_is_concurrent_and_guarded():
    c = IndexCandidate("public", "orders", (IndexKey("customer_id"), IndexKey("created_at", True)), reason="r")
    sql = export_sql([c])
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS" in sql and "lock_timeout" in sql and "indisvalid" in sql
    assert "DROP INDEX CONCURRENTLY IF EXISTS" in sql and "BEGIN" not in sql
    assert "autocommit_block" in export_alembic([c]) and len(c.name) <= 63


def test_split_statements():
    assert split_statements("select ';' ; -- c;\nselect 2;") == ["select ';'", "select 2"]
