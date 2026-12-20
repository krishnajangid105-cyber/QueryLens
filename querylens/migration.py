"""Safe migration export: CREATE INDEX CONCURRENTLY with guards, plus rollback."""
from __future__ import annotations

import datetime as dt

from .candidates import IndexCandidate
from .redundant import IndexIssue
from .util import qualified, quote_ident

_HEADER = """-- QueryLens migration ({ts})
-- IMPORTANT: CREATE/DROP INDEX CONCURRENTLY cannot run inside a transaction block.
--   psql:      psql -v ON_ERROR_STOP=1 -f this_file.sql      (no --single-transaction)
--   Flyway:    add `-- flyway:executeInTransaction=false` (set below) / executeInTransaction=false
--   Liquibase: runInTransaction="false"
-- A failed concurrent build leaves an INVALID index; the verification query at the end lists them.
"""


def _create_block(c: IndexCandidate) -> str:
    name = c.name
    return (f"-- {c.kind}: {c.reason}\n"
            f"{c.ddl(name=name, concurrently=True, if_not_exists=True)};")


def export_sql(indexes: list[IndexCandidate], drops: list[IndexIssue] | None = None,
               lock_timeout: str = "5s") -> str:
    out = [_HEADER.format(ts=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")),
           "-- flyway:executeInTransaction=false",
           f"SET lock_timeout = '{lock_timeout}';   -- give up instead of queueing behind long transactions",
           "SET statement_timeout = 0;              -- index builds can legitimately take a while",
           "SET maintenance_work_mem = '512MB';     -- adjust to available memory",
           ""]
    out += [_create_block(c) + "\n" for c in indexes]
    tables = sorted({qualified(c.schema, c.table) for c in indexes})
    out += [f"ANALYZE {t};" for t in tables]
    if drops:
        out += ["", "-- Review before running: redundant/unused indexes (drops are not reversible without a rebuild)."]
        for d in drops:
            out.append(f"-- {d.kind}: {d.index.qname} -- {d.detail}")
            out.append(("" if d.safe_to_drop else "-- ") + d.drop_sql)
    out += ["", "-- Verify: must return zero rows",
            "SELECT indexrelid::regclass AS invalid_index FROM pg_index WHERE NOT indisvalid;", "",
            "-- ROLLBACK (separate script):",
            *[f"--   DROP INDEX CONCURRENTLY IF EXISTS {qualified(c.schema, c.name)};" for c in indexes]]
    return "\n".join(out) + "\n"


def export_alembic(indexes: list[IndexCandidate], revision: str = "querylens_0001", down_revision: str | None = None) -> str:
    up = "\n".join(
        f'    with op.get_context().autocommit_block():\n        op.execute("""{c.ddl(name=c.name, concurrently=True, if_not_exists=True)}""")'
        for c in indexes)
    down = "\n".join(
        f'    with op.get_context().autocommit_block():\n        op.execute("DROP INDEX CONCURRENTLY IF EXISTS {qualified(c.schema, c.name)}")'
        for c in indexes)
    return f'''"""QueryLens suggested indexes

Revision ID: {revision}
Revises: {down_revision}
"""
from alembic import op

revision = "{revision}"
down_revision = {down_revision!r}


def upgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
{up}


def downgrade() -> None:
{down}
'''
