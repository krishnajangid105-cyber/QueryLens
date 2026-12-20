"""Extract filter / join / sort predicates per table from a SQL query using sqlglot."""
from __future__ import annotations

from dataclasses import dataclass, field

import sqlglot
from sqlglot import expressions as exp

from .catalog import Catalog

_FUNC_WRAPPERS = {exp.Lower: "lower", exp.Upper: "upper"}


@dataclass
class SortKey:
    expr: str
    desc: bool
    nulls_first: bool | None


@dataclass
class LiteralPred:
    expr: str
    kind: str                 # eq | is_null | not_null
    value_sql: str | None     # SQL text of the literal for eq


@dataclass
class TableAccess:
    schema: str | None
    table: str
    alias: str
    eq: list[str] = field(default_factory=list)
    ranges: list[str] = field(default_factory=list)   # <, >, BETWEEN, IN (...)
    join: list[str] = field(default_factory=list)
    sort: list[SortKey] = field(default_factory=list)
    literal: list[LiteralPred] = field(default_factory=list)
    referenced: set[str] = field(default_factory=set)
    star: bool = False

    def _add(self, lst: list[str], v: str) -> None:
        if v not in lst:
            lst.append(v)


@dataclass
class QueryAnalysis:
    sql: str
    accesses: list[TableAccess] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------

def _ident(i: exp.Identifier | None) -> str:
    if i is None:
        return ""
    return i.name if i.args.get("quoted") else i.name.lower()


def _is_const(e: exp.Expression) -> bool:
    return not (e.find(exp.Column) or e.find(exp.Subquery) or e.find(exp.Select))


def _unparen(e: exp.Expression) -> exp.Expression:
    while isinstance(e, exp.Paren):
        e = e.this
    return e


def _conjuncts(e: exp.Expression) -> list[exp.Expression]:
    e = _unparen(e)
    if isinstance(e, exp.And):
        return _conjuncts(e.this) + _conjuncts(e.expression)
    return [e]


def _colref(e: exp.Expression) -> tuple[exp.Column, str] | None:
    """(column node, index-key expression text) for `col`, `lower(col)`, `upper(col)`."""
    e = _unparen(e)
    if isinstance(e, exp.Column) and not isinstance(e.this, exp.Star):
        return e, _ident(e.this)
    for cls, fn in _FUNC_WRAPPERS.items():
        if isinstance(e, cls) and isinstance(e.this, exp.Column):
            return e.this, f"{fn}({_ident(e.this.this)})"
    return None


def _literal_sql(e: exp.Expression) -> str | None:
    e = _unparen(e)
    if isinstance(e, exp.Cast) and isinstance(e.this, exp.Literal):
        e = e.this
    if isinstance(e, (exp.Literal, exp.Boolean)):
        return e.sql(dialect="postgres")
    if isinstance(e, exp.Neg) and isinstance(e.this, exp.Literal):
        return e.sql(dialect="postgres")
    return None


class _Scope:
    def __init__(self, select: exp.Select, ctes: set[str], catalog: Catalog | None, warnings: list[str]):
        self.catalog, self.warnings = catalog, warnings
        self.by_alias: dict[str, TableAccess] = {}
        self.order: list[TableAccess] = []
        self.select = select
        sources = []
        frm = select.args.get("from") or select.args.get("from_")
        if frm is not None:
            sources.append(frm.this)
        sources += [j.this for j in select.args.get("joins") or []]
        for s in sources:
            if not isinstance(s, exp.Table) or not isinstance(s.this, exp.Identifier):
                continue
            name = _ident(s.this)
            if name in ctes and not s.args.get("db"):
                continue
            schema = _ident(s.args.get("db")) if s.args.get("db") else None
            if catalog:
                res = catalog.resolve_table(name, schema)
                if res is None:
                    continue
                schema = res[0]
            alias = _ident(s.args["alias"].this) if s.args.get("alias") else name
            acc = TableAccess(schema, name, alias)
            self.by_alias[alias] = acc
            self.order.append(acc)

    def owner(self, col: exp.Column) -> TableAccess | None:
        if col.table:
            return self.by_alias.get(_ident(col.args["table"]))
        if len(self.order) == 1:
            return self.order[0]
        if self.catalog:
            name = _ident(col.this)
            hits = [a for a in self.order if self.catalog.has_column((a.schema or "public", a.table), name)]
            if len(hits) == 1:
                return hits[0]
        self.warnings.append(f"Ambiguous column '{col.sql()}' skipped (qualify it with a table alias).")
        return None


def analyze_query(sql: str, catalog: Catalog | None = None) -> QueryAnalysis:
    result = QueryAnalysis(sql=sql)
    try:
        tree = sqlglot.parse_one(sql.strip().rstrip(";"), dialect="postgres")
    except sqlglot.errors.ParseError as e:
        result.warnings.append(f"sqlglot could not parse the query: {e}")
        return result
    ctes = {c.alias for c in tree.find_all(exp.CTE)}
    for select in tree.find_all(exp.Select):
        scope = _Scope(select, ctes, catalog, result.warnings)
        if not scope.order:
            continue
        _collect_references(select, scope)
        conds: list[exp.Expression] = []
        if select.args.get("where") is not None:
            conds += _conjuncts(select.args["where"].this)
        for j in select.args.get("joins") or []:
            if j.args.get("on") is not None:
                conds += _conjuncts(j.args["on"])
            for u in j.args.get("using") or []:
                _using(scope, j, _ident(u.this if isinstance(u, exp.Column) else u))
        for c in conds:
            _classify(c, scope)
        _collect_sort(select, scope)
        result.accesses += scope.order
    return result


def _collect_references(select: exp.Select, scope: _Scope) -> None:
    for item in select.expressions:
        for star in ([item] if isinstance(item, exp.Star) else []) + list(item.find_all(exp.Star)):
            q = star.parent.table if isinstance(star.parent, exp.Column) else ""
            targets = [scope.by_alias[_ident(star.parent.args["table"])]] if q and _ident(star.parent.args["table"]) in scope.by_alias \
                else scope.order
            for t in targets:
                t.star = True
    for col in select.find_all(exp.Column):
        if col.find_ancestor(exp.Select) is not select or isinstance(col.this, exp.Star):
            continue
        acc = _Scope.owner(scope, col) if (col.table or len(scope.order) == 1) else _quiet_owner(scope, col)
        if acc:
            acc.referenced.add(_ident(col.this))


def _quiet_owner(scope: _Scope, col: exp.Column) -> TableAccess | None:
    if scope.catalog:
        name = _ident(col.this)
        hits = [a for a in scope.order if scope.catalog.has_column((a.schema or "public", a.table), name)]
        if len(hits) == 1:
            return hits[0]
    return None


def _using(scope: _Scope, join: exp.Join, col: str) -> None:
    j = join.this
    if isinstance(j, exp.Table):
        alias = _ident(j.args["alias"].this) if j.args.get("alias") else _ident(j.this)
        if alias in scope.by_alias:
            scope.by_alias[alias]._add(scope.by_alias[alias].join, col)
    for a in scope.order:
        if scope.catalog and scope.catalog.has_column((a.schema or "public", a.table), col):
            a._add(a.join, col)


def _classify(c: exp.Expression, scope: _Scope) -> None:
    c = _unparen(c)
    # boolean column used directly: WHERE active / WHERE NOT active
    if isinstance(c, exp.Column):
        _literal_eq(scope, c, "true")
        return
    if isinstance(c, exp.Not):
        inner = _unparen(c.this)
        if isinstance(inner, exp.Column):
            _literal_eq(scope, inner, "false")
        elif isinstance(inner, exp.Is) and isinstance(inner.expression, exp.Null):
            ref = _colref(inner.this)
            if ref and (acc := scope.owner(ref[0])):
                acc.literal.append(LiteralPred(ref[1], "not_null", None))
        return
    if isinstance(c, exp.EQ):
        l, r = _colref(c.this), _colref(c.expression)
        if l and r:
            la, ra = scope.owner(l[0]), scope.owner(r[0])
            if la and ra and la is not ra:
                la._add(la.join, l[1])
                ra._add(ra.join, r[1])
            return
        for ref, other in ((l, c.expression), (r, c.this)):
            if ref and _is_const(other):
                if acc := scope.owner(ref[0]):
                    acc._add(acc.eq, ref[1])
                    lit = _literal_sql(other)
                    if lit is not None:
                        acc.literal.append(LiteralPred(ref[1], "eq", lit))
                return
        return
    if isinstance(c, (exp.GT, exp.GTE, exp.LT, exp.LTE)):
        l, r = _colref(c.this), _colref(c.expression)
        for ref, other in ((l, c.expression), (r, c.this)):
            if ref and _is_const(other):
                if acc := scope.owner(ref[0]):
                    acc._add(acc.ranges, ref[1])
                return
        return
    if isinstance(c, exp.Between):
        ref = _colref(c.this)
        if ref and _is_const(c.args["low"]) and _is_const(c.args["high"]) and (acc := scope.owner(ref[0])):
            acc._add(acc.ranges, ref[1])
        return
    if isinstance(c, exp.In) and not c.args.get("query"):
        ref = _colref(c.this)
        if ref and all(_is_const(x) for x in c.expressions) and (acc := scope.owner(ref[0])):
            acc._add(acc.ranges, ref[1])  # IN-lists break sort order, so they rank like ranges
        return
    if isinstance(c, exp.Is) and isinstance(c.expression, exp.Null):
        ref = _colref(c.this)
        if ref and (acc := scope.owner(ref[0])):
            acc._add(acc.eq, ref[1])
            acc.literal.append(LiteralPred(ref[1], "is_null", None))


def _literal_eq(scope: _Scope, col: exp.Column, value: str) -> None:
    if (acc := scope.owner(col)):
        name = _ident(col.this)
        acc._add(acc.eq, name)
        acc.literal.append(LiteralPred(name, "eq", value))


def _collect_sort(select: exp.Select, scope: _Scope) -> None:
    order = select.args.get("order")
    if order is None:
        return
    owner: TableAccess | None = None
    keys: list[SortKey] = []
    out_aliases = {e.alias for e in select.expressions if e.alias}
    for o in order.expressions:
        ref = _colref(o.this) if isinstance(o, exp.Ordered) else None
        if not ref or (not ref[0].table and ref[1] in out_aliases):
            break
        acc = scope.owner(ref[0])
        if acc is None or (owner is not None and acc is not owner):
            break
        owner = acc
        keys.append(SortKey(ref[1], bool(o.args.get("desc")), o.args.get("nulls_first")))
    if owner and keys:
        owner.sort = keys
