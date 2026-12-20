"""Needs a seeded demo database with HypoPG: docker compose up -d db  (skipped otherwise)."""
import pytest

from querylens.db import connect

try:
    conn = connect()
    conn.execute("SELECT 1 FROM pg_extension WHERE extname='hypopg'").fetchone() or pytest.skip("no hypopg", allow_module_level=True)
except Exception:
    pytest.skip("demo database not reachable", allow_module_level=True)

from querylens.advisor import advise_workload
from querylens.hypopg_eval import WorkloadQuery


def test_hypopg_recommends_and_never_creates_real_indexes():
    before = conn.execute("SELECT count(*) FROM pg_indexes WHERE schemaname='public'").fetchone()[0]
    res = advise_workload(conn, [WorkloadQuery("SELECT id FROM orders WHERE customer_id = 5 ORDER BY created_at DESC LIMIT 10")])
    assert res.recommendations and res.total_gain_pct > 50
    assert conn.execute("SELECT count(*) FROM pg_indexes WHERE schemaname='public'").fetchone()[0] == before
