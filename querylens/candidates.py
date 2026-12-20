"""Candidate index generation: equality -> sort -> range column ordering."""
from __future__ import annotations

from dataclasses import dataclass

from .catalog import Catalog, ExistingIndex, IndexKey
from .sql_analysis import LiteralPred, QueryAnalysis, TableAccess
from .util import qualified, quote_ident, short_hash

PARTIAL_MAX_FREQ = 0.05       # value must cover <=5% of rows to justify a partial index
PARTIAL_MAX_DISTINCT = 20     # ...and the column must look enum-like


@dataclass(frozen=True)
class IndexCandidate:
    schema: str
    table: str
    keys: tuple[IndexKey, ...]
    include: tuple[str, ...] = ()
    where: str | None = None
    kind: str = "composite"       # single | composite | join | partial | covering
    reason: str = ""

    @property
    def signature(self) -> tuple:
        return (self.schema, self.table, tuple(k.sig for k in self.keys), self.include, self.where)

    def ddl(self, name: str | None = None, concurrently: bool = False, if_not_exists: bool = False) -> str:
        parts = ["CREATE INDEX"]
        if concurrently:
            parts.append("CONCURRENTLY")
        if if_not_exists:
            parts.append("IF NOT EXISTS")
        if name:
            parts.append(quote_ident(name))
        parts.append(f"ON {qualified(self.schema, self.table)} ({', '.join(k.sql() for k in self.keys)})")
        if self.include:
            parts.append(f"INCLUDE ({', '.join(quote_ident(c) for c in self.include)})")
        if self.where:
            parts.append(f"WHERE {self.where}")
        return " ".join(parts)

    @property
    def name(self) -> str:
        cols = "_".join(_slug(k.expr) + ("_desc" if k.desc else "") for k in self.keys)
        suffix = short_hash(repr(self.signature), 6)
        base = f"ql_{self.table}_{cols}"
        if self.where:
            base += "_p"
        return base[: 63 - len(suffix) - 1] + "_" + suffix


def _slug(s: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in s).strip("_")


# ---------------------------------------------------------------------------

def _rank(cols: list[str], table: tuple[str, str], catalog: Catalog | None) -> list[str]:
    """Most selective first when stats exist (stable otherwise)."""
    if not catalog:
        return cols
    def score(c: str) -> float:
        nd = catalog.n_distinct(table, c)
        return -(nd if nd is not None else 0.0)
    return sorted(cols, key=score)


def _has_unique_lead(catalog: Catalog | None, table: tuple[str, str], col: str) -> bool:
    return bool(catalog) and any(i.unique and len(i.keys) == 1 and i.keys[0].expr == col
                                 for i in catalog.indexes_on(table))  # type: ignore[union-attr]


def _partial_friendly(p: LiteralPred, table: tuple[str, str], catalog: Catalog | None) -> bool:
    stats = catalog.stats.get((*table, p.expr)) if catalog else None
    if p.kind == "is_null":
        return stats is None or stats.null_frac <= 0.2
    if p.kind == "not_null":
        return stats is not None and stats.null_frac >= 0.8
    if p.value_sql is None:
        return False
    if p.value_sql.lower() in ("true", "false"):
        if stats is None:
            return p.value_sql.lower() == "true"
        freq = catalog.mcv_freq(table, p.expr, p.value_sql)  # type: ignore[union-attr]
        return freq is not None and freq <= 0.2
    if stats is None or stats.n_distinct > PARTIAL_MAX_DISTINCT:
        return False
    freq = catalog.mcv_freq(table, p.expr, p.value_sql)  # type: ignore[union-attr]
    return freq is not None and freq <= PARTIAL_MAX_FREQ


def _partial_sql(p: LiteralPred) -> str:
    e = IndexKey(p.expr).sql()
    if p.kind == "is_null":
        return f"{e} IS NULL"
    if p.kind == "not_null":
        return f"{e} IS NOT NULL"
    return f"{e} = {p.value_sql}"


def candidates_for_access(acc: TableAccess, catalog: Catalog | None, max_key_cols: int = 4,
                          partial: bool = True, covering: bool = True) -> list[IndexCandidate]:
    schema = acc.schema or "public"
    tkey = (schema, acc.table)
    eq = _rank([c for c in acc.eq], tkey, catalog)
    joins = [c for c in acc.join if c not in eq and not _has_unique_lead(catalog, tkey, c)]
    sort = [s for s in acc.sort if s.expr not in acc.eq]
    sort_keys = [IndexKey(s.expr, s.desc, s.nulls_first) for s in sort]
    rng = [c for c in _rank(acc.ranges, tkey, catalog) if c not in eq and all(c != s.expr for s in sort)]
    range_col = rng[:1]

    def build(lead: list[str], with_sort: bool = True, with_range: bool = True) -> list[IndexKey]:
        keys = [IndexKey(c) for c in lead]
        if with_sort:
            keys += [k for k in sort_keys if all(k.expr != x.expr for x in keys)]
        if with_range:
            keys += [IndexKey(c) for c in range_col if all(c != x.expr for x in keys)]
        return keys[:max_key_cols]

    out: list[IndexCandidate] = []

    def add(keys: list[IndexKey], kind: str, reason: str, where: str | None = None, include: tuple[str, ...] = ()):
        if keys:
            out.append(IndexCandidate(schema, acc.table, tuple(keys), include, where, kind, reason))

    lead = eq if eq else joins          # join keys act as the equality part only when nothing else filters
    main = build(lead)
    if main:
        parts = []
        if lead:
            parts.append(("equality" if eq else "join") + " (" + ", ".join(lead) + ")")
        if sort_keys and any(k in main for k in sort_keys):
            parts.append("sort (" + ", ".join(k.sql() for k in sort_keys) + ")")
        if range_col and any(c == k.expr for k in main for c in range_col):
            parts.append("range (" + range_col[0] + ")")
        add(main, "composite" if len(main) > 1 else "single", " -> ".join(parts))
    if joins and eq:
        add(build(joins + eq), "join", "join keys first (" + ", ".join(joins) + ") so the table can be probed from a Nested Loop")
    if eq and len(eq) > 1:
        add(build(eq, with_sort=False, with_range=False), "composite", "equality columns only")
    first = (eq or joins or rng or [s.expr for s in sort])[:1]
    if first:
        add([IndexKey(first[0])], "single", f"single most selective column ({first[0]})")

    if partial:
        for p in acc.literal:
            if not _partial_friendly(p, tkey, catalog):
                continue
            rest = [c for c in eq if c != p.expr]
            keys = [k for k in build(rest if rest else joins) if k.expr != p.expr]
            if not keys and p.kind != "eq":
                keys = [IndexKey(p.expr)]
            add(keys, "partial", f"partial index: only rows where {_partial_sql(p)} are indexed (rare/skewed value)", _partial_sql(p))

    if covering and not acc.star and main:
        key_exprs = {k.expr for k in main}
        extra = sorted(c for c in acc.referenced if c not in key_exprs)
        if 1 <= len(extra) <= 3:
            add(main, "covering", "covering index (INCLUDE) enables index-only scans", include=tuple(extra))

    seen, uniq = set(), []
    for c in out:
        if c.signature not in seen:
            seen.add(c.signature)
            uniq.append(c)
    return uniq


def generate_candidates(analysis: QueryAnalysis, catalog: Catalog | None = None, **kw) -> list[IndexCandidate]:
    seen, out = set(), []
    for acc in analysis.accesses:
        for c in candidates_for_access(acc, catalog, **kw):
            if c.signature not in seen:
                seen.add(c.signature)
                out.append(c)
    return out


# ---------------------------------------------------------------------------

def covered_by(cand: IndexCandidate, ex: ExistingIndex) -> bool:
    """True if an existing B-Tree already serves `cand` (cand keys are a prefix of its keys)."""
    if ex.method != "btree" or not ex.valid or (ex.schema, ex.table) != (cand.schema, cand.table):
        return False
    if ex.predicate and ex.predicate != cand.where and (cand.where or "").replace("(", "").replace(")", "") != ex.predicate.replace("(", "").replace(")", ""):
        return False
    ck, ek = [k.sig for k in cand.keys], [k.sig for k in ex.keys]
    if ek[: len(ck)] != ck:
        return False
    have = {k.expr for k in ex.keys} | set(ex.include)
    return set(cand.include) <= have


def drop_existing(cands: list[IndexCandidate], catalog: Catalog | None) -> tuple[list[IndexCandidate], list[tuple[IndexCandidate, str]]]:
    if not catalog:
        return cands, []
    keep, skipped = [], []
    for c in cands:
        hit = next((i for i in catalog.indexes if covered_by(c, i)), None)
        (skipped.append((c, hit.name)) if hit else keep.append(c))
    return keep, skipped
