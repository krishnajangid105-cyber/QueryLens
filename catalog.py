"""Schema catalog: tables, columns, planner statistics and existing indexes."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .util import quote_ident

_SIMPLE = re.compile(r"^[a-z_][a-z0-9_$]*$")


@dataclass(frozen=True)
class IndexKey:
    expr: str
    desc: bool = False
    nulls_first: bool | None = None  # None = Postgres default (NULLS LAST for ASC, FIRST for DESC)

    def sql(self) -> str:
        s = quote_ident(self.expr) if _SIMPLE.match(self.expr) else f"({self.expr})"
        if self.desc:
            s += " DESC"
        if self.nulls_first is not None and self.nulls_first != self.desc:
            s += " NULLS FIRST" if self.nulls_first else " NULLS LAST"
        return s

    @property
    def sig(self) -> tuple[str, bool]:
        return (self.expr, self.desc)


@dataclass
class ColumnStats:
    n_distinct: float = 0.0          # absolute count (negative pg values are already converted)
    null_frac: float = 0.0
    mcv: dict[str, float] = field(default_factory=dict)


@dataclass
class ExistingIndex:
    schema: str
    table: str
    name: str
    keys: list[IndexKey]
    include: list[str] = field(default_factory=list)
    predicate: str | None = None
    unique: bool = False
    primary: bool = False
    valid: bool = True
    method: str = "btree"
    idx_scan: int = 0
    size_bytes: int = 0
    backs_constraint: bool = False
    definition: str = ""

    @property
    def qname(self) -> str:
        return f"{self.schema}.{self.name}"


class Catalog:
    def __init__(self) -> None:
        self.columns: dict[tuple[str, str], dict[str, str]] = {}   # (schema, table) -> {col: type}
        self.reltuples: dict[tuple[str, str], float] = {}
        self.stats: dict[tuple[str, str, str], ColumnStats] = {}
        self.indexes: list[ExistingIndex] = []
        self.schemas: tuple[str, ...] = ("public",)

    # -- construction -----------------------------------------------------
    @classmethod
    def from_dict(cls, tables: dict[str, list[str]], schema: str = "public") -> "Catalog":
        c = cls()
        for t, cols in tables.items():
            c.columns[(schema, t)] = {col: "unknown" for col in cols}
        return c

    @classmethod
    def load(cls, conn: Any, schemas: tuple[str, ...] = ("public",)) -> "Catalog":
        c = cls()
        c.schemas = tuple(schemas)
        sch = list(schemas)
        for nsp, rel, col, typ, tuples in conn.execute(
            """SELECT n.nspname::text, c.relname::text, a.attname::text, format_type(a.atttypid, a.atttypmod), c.reltuples::float8
               FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
               JOIN pg_namespace n ON n.oid = c.relnamespace
               WHERE c.relkind IN ('r','p') AND a.attnum > 0 AND NOT a.attisdropped AND n.nspname = ANY(%s)""",
            (sch,),
        ):
            c.columns.setdefault((nsp, rel), {})[col] = typ
            c.reltuples[(nsp, rel)] = max(float(tuples), 0.0)
        for nsp, rel, col, nf, nd, vals, freqs in conn.execute(
            """SELECT schemaname::text, tablename::text, attname::text, null_frac, n_distinct,
                      most_common_vals::text::text[], most_common_freqs
               FROM pg_stats WHERE schemaname = ANY(%s)""",
            (sch,),
        ):
            rows = c.reltuples.get((nsp, rel), 0.0)
            nd_abs = nd if nd >= 0 else -nd * rows
            c.stats[(nsp, rel, col)] = ColumnStats(
                n_distinct=float(nd_abs), null_frac=float(nf),
                mcv=dict(zip(vals or [], [float(x) for x in (freqs or [])])),
            )
        c.indexes = load_indexes(conn, schemas)
        return c

    # -- lookups ------------------------------------------------------------
    def resolve_table(self, name: str, schema: str | None = None) -> tuple[str, str] | None:
        if schema:
            return (schema, name) if (schema, name) in self.columns else None
        for s in self.schemas:
            if (s, name) in self.columns:
                return (s, name)
        return next((k for k in self.columns if k[1] == name), None)

    def has_column(self, table: tuple[str, str], col: str) -> bool:
        return col in self.columns.get(table, {})

    def n_distinct(self, table: tuple[str, str], col: str) -> float | None:
        s = self.stats.get((*table, col))
        return s.n_distinct if s else None

    def mcv_freq(self, table: tuple[str, str], col: str, literal_sql: str) -> float | None:
        s = self.stats.get((*table, col))
        if not s:
            return None
        v = literal_sql.strip()
        m = re.match(r"^'(.*)'(::\w+)?$", v, re.S)
        if m:
            v = m.group(1).replace("''", "'")
        v = {"true": "t", "false": "f"}.get(v.lower(), v)
        return s.mcv.get(v)

    def indexes_on(self, table: tuple[str, str]) -> list[ExistingIndex]:
        return [i for i in self.indexes if (i.schema, i.table) == table]


_INDEX_SQL = """
SELECT n.nspname::text, t.relname::text, c.relname::text, i.indisunique, i.indisprimary, i.indisvalid, am.amname::text,
       ARRAY(SELECT pg_get_indexdef(i.indexrelid, k + 1, true) FROM generate_subscripts(i.indkey, 1) AS k ORDER BY k),
       i.indnkeyatts, i.indoption::int2[], pg_get_expr(i.indpred, i.indrelid),
       COALESCE(s.idx_scan, 0), pg_relation_size(i.indexrelid),
       EXISTS (SELECT 1 FROM pg_constraint con WHERE con.conindid = i.indexrelid AND con.contype IN ('p','u','x')),
       pg_get_indexdef(i.indexrelid)
FROM pg_index i
JOIN pg_class c ON c.oid = i.indexrelid
JOIN pg_class t ON t.oid = i.indrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
JOIN pg_am am ON am.oid = c.relam
LEFT JOIN pg_stat_user_indexes s ON s.indexrelid = i.indexrelid
WHERE n.nspname = ANY(%s) AND t.relkind IN ('r','p')
ORDER BY n.nspname, t.relname, c.relname
"""


def load_indexes(conn: Any, schemas: tuple[str, ...] = ("public",)) -> list[ExistingIndex]:
    out: list[ExistingIndex] = []
    for (nsp, tbl, idx, uniq, prim, valid, am, cols, nkey, opts, pred, scans, size, backs, ddl) in conn.execute(
        _INDEX_SQL, (list(schemas),)
    ):
        opts = list(opts or [])
        keys = []
        for pos in range(nkey):
            o = opts[pos] if pos < len(opts) else 0
            desc = bool(o & 1)
            nulls_first = bool(o & 2)
            keys.append(IndexKey(cols[pos], desc, nulls_first if nulls_first != desc else None))
        out.append(ExistingIndex(nsp, tbl, idx, keys, list(cols[nkey:]), pred, uniq, prim, valid, am,
                                 int(scans), int(size), bool(backs), ddl))
    return out
