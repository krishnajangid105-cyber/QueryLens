"""FastAPI + HTMX UI. Every endpoint returns an HTML fragment that HTMX swaps into the page."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from ..advisor import advise_workload
from ..benchmark import run_benchmark
from ..candidates import IndexCandidate
from ..catalog import IndexKey
from ..db import connect, explain_analyze
from ..demo_workload import DEMO_QUERIES
from ..hypopg_eval import WorkloadQuery
from ..migration import export_alembic, export_sql
from ..nplus1 import detect_n_plus_one, parse_log
from ..plan_parser import analyze_plan, parse_plan
from ..redundant import scan_schema
from ..util import fmt_bytes, split_statements

HERE = Path(__file__).parent
app = FastAPI(title="QueryLens")
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=str(HERE / "templates"))
templates.env.filters["bytes"] = fmt_bytes
templates.env.filters["num"] = lambda v: f"{v:,.0f}"


def _render(request: Request, name: str, **ctx) -> HTMLResponse:
    return templates.TemplateResponse(request, name, ctx)


def _error(request: Request, exc: Exception) -> HTMLResponse:
    return _render(request, "_error.html", message=f"{type(exc).__name__}: {exc}")


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return _render(request, "index.html", demos=[{"name": q.name, "sql": q.sql.strip()} for q in DEMO_QUERIES])


@app.post("/profile", response_class=HTMLResponse)
def profile(request: Request, sql: str = Form(...), params: str = Form("")):
    try:
        stmt = split_statements(sql)[0]
        with connect() as conn:
            plan = explain_analyze(conn, stmt, json.loads(params) if params.strip() else None)
        report = parse_plan(plan)
        analyze_plan(report)
        return _render(request, "_plan.html", report=report, total_ms=report.execution_ms or 1.0,
                       flagged=report.flagged, raw=json.dumps(plan, indent=1))
    except Exception as e:  # surface DB / parse errors in the UI instead of a 500
        return _error(request, e)


@app.post("/advise", response_class=HTMLResponse)
def advise(request: Request, sql: str = Form(...), max_indexes: int = Form(5)):
    try:
        wl = [WorkloadQuery(s, name=f"q{i + 1}") for i, s in enumerate(split_statements(sql))]
        with connect() as conn:
            res = advise_workload(conn, wl, max_indexes=max_indexes)
        cands = [r.candidate for r in res.recommendations]
        payload = json.dumps([_cand_to_dict(c) for c in cands])
        return _render(request, "_advice.html", res=res, payload=payload, queries=wl)
    except Exception as e:
        return _error(request, e)


@app.get("/hygiene", response_class=HTMLResponse)
def hygiene(request: Request):
    try:
        with connect() as conn:
            issues, idx, reset = scan_schema(conn)
        return _render(request, "_hygiene.html", issues=issues, n=len(idx), reset=reset,
                       reclaim=sum(i.index.size_bytes for i in issues))
    except Exception as e:
        return _error(request, e)


@app.post("/nplus1", response_class=HTMLResponse)
def nplus1(request: Request, log: str = Form(...), threshold: int = Form(5)):
    try:
        ev = parse_log(log)
        return _render(request, "_nplus1.html", hits=detect_n_plus_one(ev, threshold), n=len(ev))
    except Exception as e:
        return _error(request, e)


@app.get("/nplus1/sample", response_class=Response)
def nplus1_sample():
    p = Path("demo/nplus1_sample.log")
    return Response(p.read_text() if p.exists() else "", media_type="text/plain")


@app.post("/benchmark", response_class=HTMLResponse)
def benchmark(request: Request, runs: int = Form(10)):
    try:
        with connect() as conn:
            res = run_benchmark(conn, DEMO_QUERIES, runs=runs, progress=lambda *_: None)
        return _render(request, "_benchmark.html", res=res)
    except Exception as e:
        return _error(request, e)


@app.post("/migration")
def migration(indexes: str = Form(...), fmt: str = Form("sql")):
    cands = [_cand_from_dict(d) for d in json.loads(indexes)]
    body = export_alembic(cands) if fmt == "alembic" else export_sql(cands)
    fname = "querylens_migration.py" if fmt == "alembic" else "querylens_migration.sql"
    return Response(body, media_type="text/plain", headers={"Content-Disposition": f'attachment; filename="{fname}"'})


def _cand_to_dict(c: IndexCandidate) -> dict:
    return {"schema": c.schema, "table": c.table, "keys": [[k.expr, k.desc, k.nulls_first] for k in c.keys],
            "include": list(c.include), "where": c.where, "kind": c.kind, "reason": c.reason}


def _cand_from_dict(d: dict) -> IndexCandidate:
    return IndexCandidate(d["schema"], d["table"], tuple(IndexKey(*k) for k in d["keys"]), tuple(d["include"]),
                          d["where"], d["kind"], d["reason"])
