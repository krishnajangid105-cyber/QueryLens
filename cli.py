from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .util import fmt_bytes, split_statements


def _table(rows: list[list[str]], header: list[str]) -> str:
    w = [max(len(str(r[i])) for r in [header] + rows) for i in range(len(header))]
    line = lambda r: "  ".join(str(c).ljust(w[i]) for i, c in enumerate(r))
    return "\n".join([line(header), line(["-" * x for x in w])] + [line(r) for r in rows])


def _read_sql(args) -> list[str]:
    if args.sql:
        return split_statements(args.sql)
    if args.sql_file:
        return split_statements(Path(args.sql_file).read_text())
    if args.demo:
        from .demo_workload import DEMO_QUERIES
        return [q.sql.strip() for q in DEMO_QUERIES]
    sys.exit("Provide --sql, --sql-file or --demo")


def cmd_profile(args) -> int:
    from .db import connect, explain_analyze
    from .plan_parser import analyze_plan, parse_plan

    if args.plan:
        plans = [json.loads(Path(args.plan).read_text())]
    else:
        conn = connect(args.dsn)
        params = json.loads(args.params) if args.params else None
        plans = [explain_analyze(conn, s, params, allow_dml=args.allow_dml) for s in _read_sql(args)]
    code = 0
    out = []
    for plan in plans:
        rep = parse_plan(plan)
        analyze_plan(rep)
        out.append(rep)
        if args.json:
            continue
        print(f"Execution {rep.execution_ms} ms | planning {rep.planning_ms} ms | cost {rep.total_cost:,.1f} | buffers {rep.buffers}")
        for n in rep.nodes:
            depth = n.path.count(".")
            mark = ",".join(rep.flagged.get(n.path, []))
            print(f"{'  ' * depth}-> {n.label}  rows est={n.plan_rows:,.0f} act={n.actual_rows if n.actual_rows is not None else '-'} "
                  f"loops={n.loops} excl={n.exclusive_ms:,.1f}ms" + (f"   <== {mark}" if mark else ""))
        for f in rep.findings:
            print(f"\n[{f.severity.upper()}] {f.kind}: {f.message}\n    fix: {f.suggestion}")
        if not rep.findings:
            print("\nNo bottlenecks flagged.")
        print()
        code = max(code, 2 if any(f.severity == "critical" for f in rep.findings) else 0)
    if args.json:
        print(json.dumps([{"execution_ms": r.execution_ms, "findings": [f.to_dict() for f in r.findings]} for r in out], indent=2, default=str))
    return code


def cmd_advise(args) -> int:
    from .advisor import advise_workload
    from .db import connect
    from .hypopg_eval import WorkloadQuery
    from .migration import export_alembic, export_sql

    conn = connect(args.dsn)
    wl = [WorkloadQuery(s, name=f"q{i + 1}") for i, s in enumerate(_read_sql(args))]
    res = advise_workload(conn, wl, max_indexes=args.max_indexes, min_gain_pct=args.min_gain,
                          schemas=tuple(args.schema))
    print(f"Evaluated {res.evaluated} hypothetical indexes over {len(wl)} queries (HypoPG, nothing was built).")
    print(f"Workload planner cost: {res.baseline_cost:,.0f} -> {res.final_cost:,.0f}  (-{res.total_gain_pct:.1f}%)\n")
    for i, r in enumerate(res.recommendations, 1):
        print(f"{i}. {r.ddl};\n   {r.candidate.kind}: {r.candidate.reason}\n   gain -{r.gain_pct:.1f}% of workload cost, ~{fmt_bytes(r.size_bytes)} on disk")
    if not res.recommendations:
        print("No candidate index cut workload cost by the minimum threshold.")
    print("\n" + _table([[e.name, f"{e.before:,.0f}", f"{e.after:,.0f}", f"-{e.gain_pct:.0f}%"] for e in res.per_query],
                        ["query", "cost before", "cost after", "change"]))
    for s, by in res.skipped_existing[:5]:
        print(f"skipped (already served by {by}): {s.ddl()}")
    for w in res.warnings:
        print("warning:", w)
    if args.export:
        cands = [r.candidate for r in res.recommendations]
        text = export_alembic(cands) if args.format == "alembic" else export_sql(cands)
        Path(args.export).write_text(text)
        print(f"\nMigration written to {args.export}")
    return 0


def cmd_indexes(args) -> int:
    from .db import connect
    from .migration import export_sql
    from .redundant import scan_schema

    issues, idx, reset = scan_schema(connect(args.dsn), tuple(args.schema))
    print(f"{len(idx)} indexes scanned; stats last reset: {reset or 'never'}")
    for i in issues:
        print(f"[{i.kind}] {i.index.qname} ({fmt_bytes(i.index.size_bytes)}): {i.detail}")
    if not issues:
        print("No redundant or unused indexes found.")
    if args.export:
        Path(args.export).write_text(export_sql([], issues))
        print(f"Drop script written to {args.export} (unused drops are commented out for review)")
    return 0


def cmd_nplus1(args) -> int:
    from .nplus1 import detect_n_plus_one, parse_log

    ev = parse_log(Path(args.logfile).read_text())
    hits = detect_n_plus_one(ev, args.threshold, args.window_ms)
    print(f"{len(ev)} statements parsed, {len(hits)} N+1 patterns")
    for h in hits:
        print(f"\n{h.count}x {h.fingerprint}\n   pid {h.pid}, {h.distinct_params} distinct params, {h.total_ms:,.0f} ms total"
              f"\n   parent: {h.parent or 'n/a'}\n   fix: {h.suggestion}")
    return 1 if hits and args.fail_on_found else 0


def cmd_benchmark(args) -> int:
    from .benchmark import run_benchmark
    from .db import connect
    from .demo_workload import DEMO_QUERIES

    res = run_benchmark(connect(args.dsn), DEMO_QUERIES, runs=args.runs, keep=args.keep_indexes)
    rows = [[r.name, f"{r.before.p50:,.1f}", f"{r.after.p50:,.1f}", f"{r.before.p95:,.1f}", f"{r.after.p95:,.1f}", f"{r.speedup:,.1f}x"] for r in res.rows]
    print("\n" + _table(rows, ["query", "p50 before ms", "p50 after ms", "p95 before", "p95 after", "speedup"]))
    print("\nIndexes built:")
    for r in res.advice.recommendations:
        print(f"  {r.candidate.ddl(name=r.candidate.name)}  ({res.build_seconds.get(r.candidate.name, 0):.1f}s)")
    return 0


def cmd_serve(args) -> int:
    import uvicorn
    uvicorn.run("querylens.web.app:app", host=args.host, port=args.port)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="querylens", description="PostgreSQL plan profiler + HypoPG index advisor")
    ap.add_argument("--dsn", help="PostgreSQL DSN (default: $QUERYLENS_DSN)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def src(p):
        p.add_argument("--sql"); p.add_argument("--sql-file"); p.add_argument("--demo", action="store_true", help="use the demo workload")

    p = sub.add_parser("profile", help="EXPLAIN ANALYZE a query (or parse a saved plan) and flag bottlenecks")
    src(p); p.add_argument("--plan", help="saved EXPLAIN (FORMAT JSON) file; no database needed")
    p.add_argument("--params", help="JSON list for $1..$n"); p.add_argument("--allow-dml", action="store_true")
    p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_profile)

    p = sub.add_parser("advise", help="recommend indexes via HypoPG")
    src(p); p.add_argument("--max-indexes", type=int, default=5); p.add_argument("--min-gain", type=float, default=5.0)
    p.add_argument("--schema", nargs="+", default=["public"]); p.add_argument("--export")
    p.add_argument("--format", choices=["sql", "alembic"], default="sql"); p.set_defaults(fn=cmd_advise)

    p = sub.add_parser("indexes", help="find duplicate / redundant / unused indexes")
    p.add_argument("--schema", nargs="+", default=["public"]); p.add_argument("--export"); p.set_defaults(fn=cmd_indexes)

    p = sub.add_parser("nplus1", help="detect N+1 patterns in a PostgreSQL log")
    p.add_argument("logfile"); p.add_argument("--threshold", type=int, default=5)
    p.add_argument("--window-ms", type=float, default=2000.0); p.add_argument("--fail-on-found", action="store_true")
    p.set_defaults(fn=cmd_nplus1)

    p = sub.add_parser("benchmark", help="demo: build recommended indexes for real, compare latency")
    p.add_argument("--runs", type=int, default=15); p.add_argument("--keep-indexes", action="store_true"); p.set_defaults(fn=cmd_benchmark)

    p = sub.add_parser("serve", help="start the FastAPI + HTMX UI")
    p.add_argument("--host", default="127.0.0.1"); p.add_argument("--port", type=int, default=8000); p.set_defaults(fn=cmd_serve)

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
