from __future__ import annotations

import os
import re
from typing import Any

import psycopg

DEFAULT_DSN = "postgresql://querylens:querylens@localhost:5433/shop"


def get_dsn() -> str:
    return os.environ.get("QUERYLENS_DSN", DEFAULT_DSN)


def connect(dsn: str | None = None) -> psycopg.Connection:
    return psycopg.connect(dsn or get_dsn(), autocommit=True)


_PARAM = re.compile(r"\$(\d+)")


def bind_params(sql: str, params: list[Any] | None, conn: psycopg.Connection) -> str:
    """Inline $1..$n as safely-quoted literals (needed for plain EXPLAIN / HypoPG)."""
    if not params:
        return sql
    from psycopg import sql as psql

    def repl(m: re.Match) -> str:
        i = int(m.group(1)) - 1
        return psql.Literal(params[i]).as_string(conn)

    return _PARAM.sub(repl, sql)


def has_placeholders(sql: str) -> bool:
    return bool(_PARAM.search(sql))


def explain_analyze(conn: psycopg.Connection, sql: str, params: list[Any] | None = None,
                    allow_dml: bool = False, timeout_ms: int = 60_000) -> Any:
    """Run EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON). The statement really executes, so it always
    runs inside a transaction that is rolled back; non-SELECT statements need allow_dml=True."""
    sql = bind_params(sql.strip().rstrip(";"), params, conn)
    if not allow_dml and not re.match(r"^\s*(with|select|values|table)\b", sql, re.I):
        raise ValueError("EXPLAIN ANALYZE executes the statement; pass allow_dml=True for non-SELECT queries.")
    with conn.transaction(force_rollback=True):
        conn.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
        row = conn.execute(f"EXPLAIN (ANALYZE, BUFFERS, VERBOSE false, FORMAT JSON) {sql}").fetchone()
    return row[0]
