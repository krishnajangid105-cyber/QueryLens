"""Parse ``EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`` output and flag bottlenecks."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterator

import sqlglot
from sqlglot import expressions as exp

SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}
SCAN_NODES = {"Seq Scan", "Parallel Seq Scan"}
# Nodes that consume their whole input before emitting rows (an ancestor LIMIT can't truncate below them)
BLOCKING = {"Sort", "Incremental Sort", "Hash", "Aggregate", "HashAggregate", "Materialize"}
EARLY_STOP = {"Limit", "Merge Join", "Nested Loop"}


@dataclass
class Thresholds:
    seq_scan_min_rows: int = 10_000          # rows read before a Seq Scan is interesting
    seq_scan_filter_ratio: float = 0.90      # share of scanned rows thrown away by the filter
    nested_loop_probes: int = 1_000          # outer rows driving a Nested Loop
    misestimate_factor: float = 10.0         # actual/estimated (or inverse) per loop
    misestimate_min_rows: int = 1_000        # ignore tiny nodes
    index_filter_waste_rows: int = 10_000    # rows removed by filter on an index scan
    significant_time_share: float = 0.05     # a node must matter to be "critical"


@dataclass
class PlanNode:
    node_type: str
    path: str
    raw: dict[str, Any]
    children: list["PlanNode"] = field(default_factory=list)
    parent: "PlanNode | None" = field(default=None, repr=False)

    # --- typed accessors -------------------------------------------------
    def g(self, key: str, default: Any = None) -> Any:
        return self.raw.get(key, default)

    @property
    def relation(self) -> str | None:
        return self.g("Relation Name")

    @property
    def schema(self) -> str | None:
        return self.g("Schema")

    @property
    def alias(self) -> str | None:
        return self.g("Alias")

    @property
    def index_name(self) -> str | None:
        return self.g("Index Name")

    @property
    def plan_rows(self) -> float:
        return float(self.g("Plan Rows", 0))

    @property
    def actual_rows(self) -> float | None:
        v = self.g("Actual Rows")
        return None if v is None else float(v)

    @property
    def loops(self) -> int:
        return int(self.g("Actual Loops", 1) or 0)

    @property
    def total_ms(self) -> float:
        """Inclusive wall time across all loops (ms)."""
        t = self.g("Actual Total Time")
        return 0.0 if t is None else float(t) * self.loops

    @property
    def exclusive_ms(self) -> float:
        return max(0.0, self.total_ms - sum(c.total_ms for c in self.children))

    @property
    def filter(self) -> str | None:
        return self.g("Filter")

    @property
    def rows_removed(self) -> int:
        return int(self.g("Rows Removed by Filter", 0) or 0) * max(self.loops, 1)

    @property
    def total_cost(self) -> float:
        return float(self.g("Total Cost", 0))

    @property
    def label(self) -> str:
        bits = [self.node_type]
        if self.index_name:
            bits.append(f"using {self.index_name}")
        if self.relation:
            bits.append(f"on {self.relation}" + (f" {self.alias}" if self.alias and self.alias != self.relation else ""))
        return " ".join(bits)

    def walk(self) -> Iterator["PlanNode"]:
        yield self
        for c in self.children:
            yield from c.walk()

    def ancestors(self) -> Iterator["PlanNode"]:
        p = self.parent
        while p:
            yield p
            p = p.parent


@dataclass
class Finding:
    kind: str
    severity: str
    node_path: str
    message: str
    suggestion: str = ""
    relation: str | None = None
    columns: list[str] = field(default_factory=list)
    impact_ms: float = 0.0
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


@dataclass
class PlanReport:
    root: PlanNode
    planning_ms: float | None
    execution_ms: float | None
    findings: list[Finding] = field(default_factory=list)
    has_analyze: bool = True

    @property
    def total_cost(self) -> float:
        return self.root.total_cost

    @property
    def nodes(self) -> list[PlanNode]:
        return list(self.root.walk())

    @property
    def buffers(self) -> dict[str, int]:
        keys = ("Shared Hit Blocks", "Shared Read Blocks", "Temp Read Blocks", "Temp Written Blocks")
        return {k: int(self.root.g(k, 0) or 0) for k in keys}

    @property
    def flagged(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for f in self.findings:
            out.setdefault(f.node_path, []).append(f.kind)
        return out


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def _build(raw: dict[str, Any], path: str, parent: PlanNode | None) -> PlanNode:
    node = PlanNode(node_type=raw.get("Node Type", "?"), path=path, raw=raw, parent=parent)
    for i, child in enumerate(raw.get("Plans", []) or []):
        node.children.append(_build(child, f"{path}.{i}", node))
    return node


def parse_plan(data: Any) -> PlanReport:
    """Accept the JSON text, the decoded list/dict, or psql's ``QUERY PLAN`` wrapper."""
    if isinstance(data, (str, bytes)):
        data = json.loads(data)
    while isinstance(data, list) and data and not (isinstance(data[0], dict) and "Plan" in data[0]):
        data = data[0]
    if isinstance(data, list):
        data = data[0]
    if isinstance(data, dict) and "QUERY PLAN" in data:
        return parse_plan(data["QUERY PLAN"])
    if not isinstance(data, dict) or "Plan" not in data:
        raise ValueError("Not an EXPLAIN (FORMAT JSON) document: missing top-level 'Plan'")
    root = _build(data["Plan"], "0", None)
    return PlanReport(
        root=root,
        planning_ms=data.get("Planning Time"),
        execution_ms=data.get("Execution Time"),
        has_analyze="Execution Time" in data or root.actual_rows is not None,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def columns_in_condition(cond: str | None) -> list[str]:
    """Unique column names referenced in a plan condition such as ``((a = 1) AND (b > 2))``."""
    if not cond:
        return []
    try:
        tree = sqlglot.parse_one(cond, dialect="postgres")
        names = [c.name for c in tree.find_all(exp.Column)]
    except Exception:
        names = re.findall(r"\(?([a-z_][a-z0-9_]*)\)?\s*(?:=|<|>|~~|IS|<>|!=)", cond, re.I)
    seen: list[str] = []
    for n in names:
        if n not in seen:
            seen.append(n)
    return seen


def sort_key_columns(keys: list[str] | None) -> list[str]:
    out = []
    for k in keys or []:
        out.append(re.sub(r"\s+(ASC|DESC)(\s+NULLS\s+(FIRST|LAST))?$", "", k, flags=re.I).split(".")[-1])
    return out


def _misestimate_factor(node: PlanNode) -> float:
    if node.actual_rows is None or node.loops == 0:
        return 1.0
    est, act = max(node.plan_rows, 1.0), max(node.actual_rows, 1.0)
    return max(act / est, est / act)


def _under_early_stop(node: PlanNode) -> bool:
    """True if an ancestor can stop pulling rows early without a blocking node in between."""
    for a in node.ancestors():
        if a.node_type in BLOCKING:
            return False
        if a.node_type in EARLY_STOP and a.node_type != "Nested Loop":
            return True
    return False


def _share(node: PlanNode, total_ms: float) -> float:
    return node.total_ms / total_ms if total_ms else 0.0


# ---------------------------------------------------------------------------
# Detectors
# ---------------------------------------------------------------------------

def analyze_plan(report: PlanReport, th: Thresholds | None = None) -> list[Finding]:
    th = th or Thresholds()
    total_ms = report.execution_ms or report.root.total_ms or 0.0
    findings: list[Finding] = []
    for node in report.root.walk():
        findings += _seq_scan(node, th, total_ms, report.has_analyze)
        findings += _nested_loop(node, th, total_ms)
        findings += _spills(node, th, total_ms)
        findings += _misestimate(node, th, total_ms)
        findings += _index_filter_waste(node, th, total_ms)
    findings.sort(key=lambda f: (SEVERITY_ORDER[f.severity], -f.impact_ms))
    report.findings = findings
    return findings


def _seq_scan(n: PlanNode, th: Thresholds, total_ms: float, analyzed: bool) -> list[Finding]:
    if n.node_type not in SCAN_NODES:
        return []
    kept = (n.actual_rows or 0) * max(n.loops, 1) if analyzed else n.plan_rows
    scanned = kept + n.rows_removed
    if scanned < th.seq_scan_min_rows:
        return []
    cols = columns_in_condition(n.filter)
    ratio = n.rows_removed / scanned if scanned else 0.0
    share = _share(n, total_ms)
    m = {"rows_scanned": int(scanned), "rows_removed": n.rows_removed, "filter_ratio": round(ratio, 4),
         "time_share": round(share, 3), "filter": n.filter}
    if n.filter and ratio >= th.seq_scan_filter_ratio:
        sev = "critical" if (share >= 0.3 or not analyzed) else "warning"
        return [Finding("SEQ_SCAN", sev, n.path,
                        f"Seq Scan on {n.relation} read {int(scanned):,} rows and discarded {ratio:.1%} of them"
                        + (f" ({n.total_ms:,.1f} ms, {share:.0%} of runtime)" if analyzed else "") + ".",
                        f"Index {n.relation}({', '.join(cols)}) so the filter becomes an index condition. "
                        "Run `querylens advise` to cost candidates with HypoPG.",
                        n.relation, cols, n.exclusive_ms, m)]
    if n.filter:
        return [Finding("SEQ_SCAN", "info", n.path,
                        f"Seq Scan on {n.relation} reads {int(scanned):,} rows but the filter keeps {1 - ratio:.0%}; "
                        "an index is unlikely to help.", "Consider partitioning or a narrower projection.",
                        n.relation, cols, n.exclusive_ms, m)]
    return [Finding("SEQ_SCAN", "info", n.path,
                    f"Full scan of {n.relation} ({int(scanned):,} rows) with no filter.",
                    "Fine for full-table aggregates; otherwise check for a missing WHERE clause.",
                    n.relation, [], n.exclusive_ms, m)]


def _nested_loop(n: PlanNode, th: Thresholds, total_ms: float) -> list[Finding]:
    if n.node_type != "Nested Loop" or len(n.children) < 2 or n.actual_rows is None:
        return []
    outer, inner = n.children[0], n.children[1]
    probes = (outer.actual_rows or 0) * max(outer.loops, 1)
    if probes < th.nested_loop_probes:
        return []
    share = _share(inner, total_ms)
    inner_scan = next((x for x in inner.walk() if x.relation), inner)
    est_note = ""
    if outer.plan_rows and probes / max(outer.plan_rows, 1) >= th.misestimate_factor:
        est_note = f" The planner expected only {outer.plan_rows:,.0f} outer rows (actual {probes:,.0f})."
    bad_inner = inner_scan.node_type in SCAN_NODES
    if not (share >= th.significant_time_share or bad_inner):
        return []
    cols = columns_in_condition(inner_scan.g("Index Cond") or inner_scan.filter or n.g("Join Filter"))
    sev = "critical" if (share >= 0.3 or bad_inner) else "warning"
    sugg = (f"Index the inner join key on {inner_scan.relation}({', '.join(cols) or '...'})" if bad_inner else
            "Fix the outer row estimate (ANALYZE, CREATE STATISTICS, higher statistics target) so the planner can choose a hash/merge join.")
    return [Finding("NESTED_LOOP_BLOWUP", sev, n.path,
                    f"Nested Loop probed its inner side {probes:,.0f} times ({inner.total_ms:,.1f} ms, {share:.0%} of runtime)."
                    + est_note, sugg, inner_scan.relation, cols, inner.total_ms,
                    {"probes": probes, "inner_ms": round(inner.total_ms, 2), "inner_node": inner_scan.node_type})]


def _spills(n: PlanNode, th: Thresholds, total_ms: float) -> list[Finding]:
    out: list[Finding] = []
    if n.node_type in ("Sort", "Incremental Sort") and (
        str(n.g("Sort Space Type", "")).lower() == "disk" or str(n.g("Sort Method", "")).lower().startswith("external")
    ):
        kb = int(n.g("Sort Space Used", 0) or 0)
        keys = sort_key_columns(n.g("Sort Key"))
        child_rel = next((x.relation for x in n.walk() if x.relation), None)
        out.append(Finding("SORT_SPILL", "critical" if _share(n, total_ms) >= 0.2 else "warning", n.path,
                           f"Sort spilled {kb / 1024:,.1f} MB to disk (method: {n.g('Sort Method')}), keys: {', '.join(n.g('Sort Key', []) or [])}.",
                           f"Raise work_mem for this query (`SET LOCAL work_mem = '{max(8, int(kb * 2 / 1024) + 1)}MB'`) "
                           f"or add an index matching ORDER BY ({', '.join(keys)}) to avoid the sort.",
                           child_rel, keys, n.exclusive_ms, {"sort_space_kb": kb, "method": n.g("Sort Method")}))
    if n.node_type == "Hash" and int(n.g("Hash Batches", 1) or 1) > 1:
        out.append(Finding("HASH_SPILL", "warning", n.path,
                           f"Hash used {n.g('Hash Batches')} batches (peak {n.g('Peak Memory Usage', 0)} kB), so it spilled to temp files.",
                           "Increase work_mem / hash_mem_multiplier, or reduce build-side rows with a tighter filter.",
                           None, [], n.exclusive_ms, {"batches": n.g("Hash Batches")}))
    if n.node_type in ("HashAggregate", "Aggregate") and int(n.g("Disk Usage", 0) or 0) > 0:
        out.append(Finding("AGG_SPILL", "warning", n.path,
                           f"Hash aggregate spilled {int(n.g('Disk Usage')) / 1024:,.1f} MB to disk.",
                           "Increase work_mem or pre-aggregate in a subquery.", None, [], n.exclusive_ms,
                           {"disk_kb": n.g("Disk Usage")}))
    return out


def _misestimate(n: PlanNode, th: Thresholds, total_ms: float) -> list[Finding]:
    if n.actual_rows is None or n.loops == 0:
        return []
    f = _misestimate_factor(n)
    if f < th.misestimate_factor or max(n.plan_rows, n.actual_rows) * max(n.loops, 1) < th.misestimate_min_rows:
        return []
    if any(_misestimate_factor(c) >= th.misestimate_factor for c in n.children):
        return []  # error is inherited from below: report the origin only
    over = n.plan_rows > n.actual_rows
    if over and _under_early_stop(n):
        return []  # LIMIT / merge join stopped early: not a real misestimate
    cols = columns_in_condition(n.filter or n.g("Index Cond") or n.g("Hash Cond") or n.g("Join Filter"))
    rel = n.relation or next((a.relation for a in n.ancestors() if a.relation), None)
    sugg = f"ANALYZE {rel or 'the table'}"
    if rel and len(cols) >= 2:
        sugg += (f"; correlated columns are likely, so try `CREATE STATISTICS ON {', '.join(cols)} FROM {rel}` "
                 "(dependencies, mcv) then ANALYZE")
    elif rel and cols:
        sugg += f"; consider `ALTER TABLE {rel} ALTER COLUMN {cols[0]} SET STATISTICS 1000`"
    sev = "critical" if f >= 100 and _share(n, total_ms) >= th.significant_time_share else "warning"
    return [Finding("ROW_MISESTIMATE", sev, n.path,
                    f"{n.label}: planner estimated {n.plan_rows:,.0f} rows/loop, actual {n.actual_rows:,.0f} "
                    f"({'under' if not over else 'over'}-estimate by {f:,.0f}x).",
                    sugg + ".", rel, cols, n.exclusive_ms,
                    {"estimated": n.plan_rows, "actual": n.actual_rows, "factor": round(f, 1)})]


def _index_filter_waste(n: PlanNode, th: Thresholds, total_ms: float) -> list[Finding]:
    if n.node_type not in ("Index Scan", "Bitmap Heap Scan", "Index Only Scan") or n.actual_rows is None:
        return []
    removed = n.rows_removed
    kept = (n.actual_rows or 0) * max(n.loops, 1)
    if removed < th.index_filter_waste_rows or removed < 10 * max(kept, 1):
        return []
    cols = columns_in_condition(n.filter)
    return [Finding("INDEX_FILTER_WASTE", "warning", n.path,
                    f"{n.label} fetched {removed + kept:,.0f} rows then filtered out {removed:,} in the heap.",
                    f"Extend the index with the filter columns ({', '.join(cols)}) so they become index conditions.",
                    n.relation, cols, n.exclusive_ms, {"rows_removed": removed, "rows_kept": kept})]
