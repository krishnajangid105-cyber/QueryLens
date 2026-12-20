"""End-to-end pipeline: SQL -> predicates -> candidates -> HypoPG costing -> recommendations."""
from __future__ import annotations

from typing import Any

from .candidates import IndexCandidate, drop_existing, generate_candidates
from .catalog import Catalog
from .hypopg_eval import AdviceResult, HypoPGEvaluator, WorkloadQuery
from .sql_analysis import analyze_query


def advise_workload(conn: Any, workload: list[WorkloadQuery], max_indexes: int = 5, min_gain_pct: float = 5.0,
                    catalog: Catalog | None = None, schemas: tuple[str, ...] = ("public",)) -> AdviceResult:
    catalog = catalog or Catalog.load(conn, schemas)
    for i, q in enumerate(workload):
        q.name = q.name or f"q{i + 1}"
    pool: dict[tuple, tuple[IndexCandidate, set[int]]] = {}
    warnings: list[str] = []
    for i, q in enumerate(workload):
        analysis = analyze_query(q.sql, catalog)
        warnings += [f"{q.name}: {w}" for w in analysis.warnings]
        for c in generate_candidates(analysis, catalog):
            cand, qs = pool.setdefault(c.signature, (c, set()))
            qs.add(i)
    # every query on the same table can benefit from a candidate, not just the one that generated it
    tables_of = [{(a.schema or "public", a.table) for a in analyze_query(q.sql, catalog).accesses} for q in workload]
    cands = []
    for cand, _ in pool.values():
        cands.append((cand, {i for i, t in enumerate(tables_of) if (cand.schema, cand.table) in t}))
    kept_c, skipped = drop_existing([c for c, _ in cands], catalog)
    keep_set = {c.signature for c in kept_c}
    cands = [(c, q) for c, q in cands if c.signature in keep_set]
    ev = HypoPGEvaluator(conn)
    result = ev.advise(workload, cands, max_indexes=max_indexes, min_gain_pct=min_gain_pct)
    result.skipped_existing, result.warnings = skipped, warnings
    return result
