"""Before/after latency benchmark: build the recommended indexes for real (CONCURRENTLY), re-run, clean up."""
from __future__ import annotations

import statistics
import time
from dataclasses import dataclass, field
from typing import Any

from .advisor import advise_workload
from .hypopg_eval import AdviceResult, WorkloadQuery
from .plan_parser import parse_plan


@dataclass
class Latency:
    p50: float
    p95: float
    server_ms: float  # median Execution Time from EXPLAIN ANALYZE


@dataclass
class BenchRow:
    name: str
    before: Latency
    after: Latency

    @property
    def speedup(self) -> float:
        return self.before.p50 / self.after.p50 if self.after.p50 else float("inf")


@dataclass
class BenchResult:
    rows: list[BenchRow]
    advice: AdviceResult
    build_seconds: dict[str, float] = field(default_factory=dict)
    kept: bool = False


def _pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))]


def measure(conn: Any, q: WorkloadQuery, runs: int, warmup: int = 2) -> Latency:
    sql = q.sql.strip().rstrip(";")
    for _ in range(warmup):
        conn.execute(sql).fetchall()
    wall, server = [], []
    for i in range(runs):
        t = time.perf_counter()
        conn.execute(sql).fetchall()
        wall.append((time.perf_counter() - t) * 1000)
        if i < min(runs, 5):
            plan = conn.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}").fetchone()[0]
            server.append(parse_plan(plan).execution_ms or 0.0)
    return Latency(_pct(wall, 0.5), _pct(wall, 0.95), statistics.median(server) if server else 0.0)


def run_benchmark(conn: Any, workload: list[WorkloadQuery], runs: int = 15, keep: bool = False,
                  max_indexes: int = 5, progress=print) -> BenchResult:
    progress("Costing candidates with HypoPG (no real indexes yet)...")
    advice = advise_workload(conn, workload, max_indexes=max_indexes)
    progress("Measuring BEFORE latency...")
    before = {q.name: measure(conn, q, runs) for q in workload}
    created: list[str] = []
    build: dict[str, float] = {}
    try:
        for rec in advice.recommendations:
            c = rec.candidate
            progress(f"CREATE INDEX CONCURRENTLY {c.name} ...")
            t = time.perf_counter()
            conn.execute(c.ddl(name=c.name, concurrently=True, if_not_exists=True))
            build[c.name] = time.perf_counter() - t
            created.append(f'"{c.schema}"."{c.name}"')
        for t in {(r.candidate.schema, r.candidate.table) for r in advice.recommendations}:
            conn.execute(f'ANALYZE "{t[0]}"."{t[1]}"')
        progress("Measuring AFTER latency...")
        after = {q.name: measure(conn, q, runs) for q in workload}
    finally:
        if not keep:
            for n in created:
                conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {n}")
    return BenchResult([BenchRow(q.name, before[q.name], after[q.name]) for q in workload], advice, build, keep)
