"""Redundant / unused index detection across a schema."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .catalog import ExistingIndex, load_indexes
from .util import fmt_bytes


@dataclass
class IndexIssue:
    kind: str                 # DUPLICATE | REDUNDANT_PREFIX | UNUSED | INVALID
    index: ExistingIndex
    detail: str
    covered_by: ExistingIndex | None = None
    safe_to_drop: bool = True

    @property
    def drop_sql(self) -> str:
        return f'DROP INDEX CONCURRENTLY IF EXISTS "{self.index.schema}"."{self.index.name}";'


def _sig(i: ExistingIndex) -> tuple:
    return (i.schema, i.table, i.method, tuple(k.sig for k in i.keys), tuple(i.include), i.predicate, i.unique)


def analyze_indexes(indexes: list[ExistingIndex], min_unused_size: int = 0) -> list[IndexIssue]:
    issues: list[IndexIssue] = []
    flagged: set[str] = set()
    by_table: dict[tuple[str, str], list[ExistingIndex]] = {}
    for ix in indexes:
        by_table.setdefault((ix.schema, ix.table), []).append(ix)

    for ix in indexes:
        if not ix.valid:
            issues.append(IndexIssue("INVALID", ix, "Left INVALID by a failed CREATE INDEX CONCURRENTLY; it costs writes and serves no reads."))
            flagged.add(ix.qname)

    for group in by_table.values():
        # exact duplicates: keep the one that backs a constraint (or the oldest by name)
        seen: dict[tuple, ExistingIndex] = {}
        for ix in sorted(group, key=lambda i: (not (i.primary or i.backs_constraint), i.name)):
            s = _sig(ix)
            if s in seen and ix.qname not in flagged and not (ix.primary or ix.backs_constraint):
                issues.append(IndexIssue("DUPLICATE", ix, f"Identical to {seen[s].name}.", seen[s]))
                flagged.add(ix.qname)
            else:
                seen.setdefault(s, ix)
        # strict prefixes of a wider btree with same predicate
        for a in group:
            if a.qname in flagged or a.method != "btree" or a.primary or a.backs_constraint or not a.valid:
                continue
            for b in group:
                if a is b or b.qname in flagged or b.method != "btree" or not b.valid or a.predicate != b.predicate:
                    continue
                ak, bk = [k.sig for k in a.keys], [k.sig for k in b.keys]
                if len(ak) < len(bk) and bk[: len(ak)] == ak and set(a.include) <= ({k.expr for k in b.keys} | set(b.include)):
                    issues.append(IndexIssue("REDUNDANT_PREFIX", a,
                                             f"Keys ({', '.join(k.expr for k in a.keys)}) are a leading prefix of {b.name} "
                                             f"({', '.join(k.expr for k in b.keys)}); the wider index serves the same lookups.", b))
                    flagged.add(a.qname)
                    break

    for ix in indexes:
        if ix.qname in flagged or ix.idx_scan > 0 or ix.primary or ix.unique or ix.backs_constraint:
            continue
        if ix.size_bytes < min_unused_size:
            continue
        issues.append(IndexIssue("UNUSED", ix,
                                 f"0 scans since statistics were last reset; wastes {fmt_bytes(ix.size_bytes)} and slows every write. "
                                 "Verify on replicas and over a full business cycle before dropping.",
                                 safe_to_drop=False))
    return issues


def scan_schema(conn: Any, schemas: tuple[str, ...] = ("public",), min_unused_size: int = 0) -> tuple[list[IndexIssue], list[ExistingIndex], str | None]:
    idx = load_indexes(conn, schemas)
    row = conn.execute("SELECT stats_reset FROM pg_stat_database WHERE datname = current_database()").fetchone()
    return analyze_indexes(idx, min_unused_size), idx, (row[0].isoformat() if row and row[0] else None)
