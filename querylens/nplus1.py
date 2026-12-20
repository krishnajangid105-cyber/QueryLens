"""N+1 detection from PostgreSQL server logs (log_statement=all or log_min_duration_statement=0)."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime

import sqlglot
from sqlglot import expressions as exp

_LINE = re.compile(
    r"^(?P<ts>\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:\.\d+)?)(?:\s+\S+)?\s*(?:\[(?P<pid>\d+)\])?.*?"
    r"(?:duration:\s*(?P<dur>[\d.]+)\s*ms\s+)?(?:statement|execute\s+[^:]*|execute <unnamed>):\s*(?P<sql>.*)$")
_PARAMS = re.compile(r"DETAIL:\s+parameters?:\s*(.*)$")


@dataclass
class LogEvent:
    ts: float | None
    pid: str
    sql: str
    duration_ms: float = 0.0
    params: str = ""


@dataclass
class NPlusOne:
    fingerprint: str
    count: int
    distinct_params: int
    pid: str
    total_ms: float
    parent: str | None
    filter_column: str | None
    table: str | None
    suggestion: str
    sample: str = ""

    def to_dict(self) -> dict:
        return self.__dict__.copy()


def fingerprint(sql: str) -> str:
    try:
        tree = sqlglot.parse_one(sql.strip().rstrip(";"), dialect="postgres")

        def norm(n: exp.Expression) -> exp.Expression:
            if isinstance(n, (exp.Literal, exp.Boolean)):
                return exp.Placeholder()
            if isinstance(n, exp.In) and n.expressions and not n.args.get("query"):
                n.set("expressions", [exp.Placeholder()])
            return n

        return tree.transform(norm).sql(dialect="postgres").replace("%s", "?")
    except Exception:
        s = re.sub(r"'(?:[^']|'')*'", "?", sql)
        s = re.sub(r"\b\d+(?:\.\d+)?\b", "?", s)
        return re.sub(r"\s+", " ", re.sub(r"\(\s*\?(?:\s*,\s*\?)+\s*\)", "(?)", s)).strip()


def parse_log(text: str) -> list[LogEvent]:
    events: list[LogEvent] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        m = _LINE.match(line)
        if m:
            ts = None
            try:
                ts = datetime.fromisoformat(m["ts"].replace(" ", "T")).timestamp()
            except ValueError:
                pass
            events.append(LogEvent(ts, m["pid"] or "0", m["sql"].strip(), float(m["dur"] or 0)))
        elif events and (pm := _PARAMS.search(line)):
            events[-1].params = pm.group(1)
        elif events and line[:1] in ("\t", " "):
            events[-1].sql += " " + line.strip()
        elif re.match(r"^\s*(select|with|insert|update|delete)\b", line, re.I):  # plain "one statement per line" file
            events.append(LogEvent(None, "0", line.strip()))
    return events


def _target(fp: str) -> tuple[str | None, str | None]:
    try:
        t = sqlglot.parse_one(fp, dialect="postgres")
        tbl = t.find(exp.Table)
        w = t.find(exp.Where)
        col = None
        if w:
            eq = w.find(exp.EQ)
            if eq and isinstance(eq.this, exp.Column):
                col = eq.this.name
        return (tbl.name if tbl else None), col
    except Exception:
        return None, None


def detect_n_plus_one(events: list[LogEvent], threshold: int = 5, window_ms: float = 2000.0,
                      window_events: int = 200) -> list[NPlusOne]:
    by_pid: dict[str, list[LogEvent]] = defaultdict(list)
    for e in events:
        by_pid[e.pid].append(e)
    found: dict[tuple[str, str], NPlusOne] = {}
    for pid, evs in by_pid.items():
        fps = [fingerprint(e.sql) for e in evs]
        i = 0
        while i < len(evs):
            j = i + 1
            while j < len(evs):
                if evs[i].ts is not None and evs[j].ts is not None:
                    if (evs[j].ts - evs[i].ts) * 1000 > window_ms:
                        break
                elif j - i >= window_events:
                    break
                j += 1
            counts = Counter(fps[i:j])
            hit = False
            for fp, n in counts.items():
                if n < threshold or not fp.lstrip("( ").upper().startswith(("SELECT", "WITH")):
                    continue
                idx = [k for k in range(i, j) if fps[k] == fp]
                params = {evs[k].params or evs[k].sql for k in idx}
                if len(params) < max(2, threshold // 2):
                    continue  # identical statement repeated: caching issue, not N+1
                parent = next((fps[k] for k in range(i, idx[0]) if fps[k] != fp), None)
                table, col = _target(fp)
                key = (pid, fp)
                total = sum(evs[k].duration_ms for k in idx)
                if key in found:
                    found[key].count += n
                    found[key].total_ms += total
                else:
                    found[key] = NPlusOne(fp, n, len(params), pid, total, parent, col, table,
                                          _suggest(table, col), evs[idx[0]].sql)
                hit = True
            i = j if hit else i + 1
    return sorted(found.values(), key=lambda x: (-x.count, -x.total_ms))


def _suggest(table: str | None, col: str | None) -> str:
    if table and col:
        return (f"Batch the lookups: `SELECT ... FROM {table} WHERE {col} = ANY($1)` (or JOIN the parent query). "
                f"ORM fix: eager-load / selectinload the {table} relation. Ensure an index exists on {table}({col}).")
    return "Replace the per-row query with one set-based query (JOIN or `= ANY(array)`), or eager-load the relation in the ORM."
