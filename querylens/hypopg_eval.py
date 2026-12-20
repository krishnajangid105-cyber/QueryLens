"""Evaluate candidate indexes with HypoPG: planner cost only, no real index is ever built."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .candidates import IndexCandidate
from .db import bind_params, has_placeholders
from .util import fmt_bytes


class HypoPGMissing(RuntimeError):
    pass


@dataclass
class WorkloadQuery:
    sql: str
    params: list[Any] | None = None
    weight: float = 1.0
    name: str = ""


@dataclass
class QueryEffect:
    name: str
    before: float
    after: float

    @property
    def gain_pct(self) -> float:
        return 100.0 * (self.before - self.after) / self.before if self.before else 0.0


@dataclass
class Recommendation:
    candidate: IndexCandidate
    gain: float                       # weighted planner-cost reduction when added (given earlier picks)
    gain_pct: float                   # relative to the original (no-new-index) workload cost
    size_bytes: int
    effects: list[QueryEffect] = field(default_factory=list)

    @property
    def ddl(self) -> str:
        return self.candidate.ddl()


@dataclass
class AdviceResult:
    recommendations: list[Recommendation]
    baseline_cost: float
    final_cost: float
    per_query: list[QueryEffect]
    evaluated: int
    skipped_existing: list[tuple[IndexCandidate, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def total_gain_pct(self) -> float:
        return 100.0 * (self.baseline_cost - self.final_cost) / self.baseline_cost if self.baseline_cost else 0.0


def _index_names(plan: Any) -> set[str]:
    names: set[str] = set()
    stack = [plan]
    while stack:
        n = stack.pop()
        if isinstance(n, dict):
            if "Index Name" in n:
                names.add(n["Index Name"])
            stack.extend(n.values())
        elif isinstance(n, list):
            stack.extend(n)
    return names


class HypoPGEvaluator:
    def __init__(self, conn: Any):
        self.conn = conn
        if not conn.execute("SELECT 1 FROM pg_extension WHERE extname = 'hypopg'").fetchone():
            raise HypoPGMissing("HypoPG is not installed in this database. Run `CREATE EXTENSION hypopg;` "
                                "(package postgresql-<ver>-hypopg) or use the Docker Compose demo.")
        self.server_version = int(conn.execute("SHOW server_version_num").fetchone()[0])
        self.explain_calls = 0
        self.reset()

    # -- low level -----------------------------------------------------------
    def reset(self) -> None:
        self.conn.execute("SELECT hypopg_reset()")

    def create(self, cand: IndexCandidate) -> tuple[int, str]:
        oid, name = self.conn.execute("SELECT indexrelid, indexname FROM hypopg_create_index(%s)",
                                      (cand.ddl(),)).fetchone()
        return int(oid), name

    def drop(self, oid: int) -> None:
        self.conn.execute("SELECT hypopg_drop_index(%s)", (oid,))

    def size(self, oid: int) -> int:
        return int(self.conn.execute("SELECT hypopg_relation_size(%s)", (oid,)).fetchone()[0])

    def cost(self, q: WorkloadQuery) -> tuple[float, set[str]]:
        sql = bind_params(q.sql.strip().rstrip(";"), q.params, self.conn)
        generic = has_placeholders(sql)
        if generic and self.server_version < 160000:
            raise ValueError("Query has $n placeholders: supply params, or use PostgreSQL 16+ (GENERIC_PLAN).")
        opts = "FORMAT JSON, GENERIC_PLAN" if generic else "FORMAT JSON"
        plan = self.conn.execute(f"EXPLAIN ({opts}) {sql}").fetchone()[0]
        self.explain_calls += 1
        return float(plan[0]["Plan"]["Total Cost"]), _index_names(plan)

    # -- greedy workload advisor ---------------------------------------------
    def advise(self, workload: list[WorkloadQuery], cands: list[tuple[IndexCandidate, set[int]]],
               max_indexes: int = 5, min_gain_pct: float = 5.0) -> AdviceResult:
        """`cands` pairs each candidate with the indexes of workload queries that touch its table."""
        self.reset()
        weights = [q.weight for q in workload]
        base = [self.cost(q)[0] for q in workload]
        current = list(base)
        picked: list[Recommendation] = []
        remaining = list(cands)
        evaluated = 0
        try:
            while remaining and len(picked) < max_indexes:
                total = sum(w * c for w, c in zip(weights, current))
                best: tuple[float, int, list[float], int] | None = None
                for ci, (cand, qidx) in enumerate(remaining):
                    oid, hname = self.create(cand)
                    evaluated += 1
                    new = list(current)
                    used = False
                    for qi in qidx:
                        c, names = self.cost(workload[qi])
                        if hname in names and c < new[qi]:
                            new[qi], used = c, True
                    size = self.size(oid)
                    self.drop(oid)
                    if not used:
                        continue
                    gain = sum(weights[i] * (current[i] - new[i]) for i in qidx)
                    if best is None or gain > best[0]:
                        best = (gain, ci, new, size)
                if best is None or total == 0 or 100.0 * best[0] / total < min_gain_pct:
                    break
                gain, ci, new, size = best
                cand, _ = remaining.pop(ci)
                self.create(cand)  # keep it alive: later rounds are costed on top of it
                picked.append(Recommendation(cand, gain, 100.0 * gain / sum(w * c for w, c in zip(weights, base)), size, [
                    QueryEffect(workload[i].name or f"q{i + 1}", current[i], new[i])
                    for i in range(len(workload)) if new[i] < current[i] * 0.999]))
                current = new
        finally:
            self.reset()
        per_query = [QueryEffect(q.name or f"q{i + 1}", base[i], current[i]) for i, q in enumerate(workload)]
        return AdviceResult(picked, sum(w * c for w, c in zip(weights, base)),
                            sum(w * c for w, c in zip(weights, current)), per_query, evaluated)


def describe(rec: Recommendation) -> str:
    return f"{rec.ddl}\n    -> -{rec.gain_pct:.1f}% workload cost, ~{fmt_bytes(rec.size_bytes)}  [{rec.candidate.reason}]"
