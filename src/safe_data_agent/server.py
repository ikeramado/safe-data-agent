"""The MCP server: a safe mode behind the guard, and a baseline mode with free SQL.

Safe mode is one company's analyst: four tools, every read through `guard.submit` on that
company's read-only role, every write only recorded as a request for a human to approve.
The safe server's own connection is the `sda_server` login (`security.server_dsn`), which can
only add requests to the approval list; `make_server` refuses a stronger one. This protects the
key the agent is given: the local test Postgres trusts every local login, so a changed user name
in the DSN still connects there, and a real deployment needs passwords for the other roles.
Baseline mode is the "before" of every measure: free SQL as the DSN's role (the
owner of its own copy in a measure), no guard.
"""

import json
from datetime import date, timedelta
from typing import Any

import psycopg
from mcp.server.mcpserver import MCPServer

from safe_data_agent import guard, security
from safe_data_agent import metrics as metric_defs
from safe_data_agent import readiness as readiness_audit

MODES = ("safe", "baseline")

SAFE_INSTRUCTIONS = (
    "You are a data analyst for one company, over NYC TLC trip records in the Postgres schema "
    "tlc (tables trips and zones). list_metrics shows the governed metrics; query_metric "
    "computes them, optionally grouped and between dates. run_sql runs one SQL statement: a "
    "read returns rows for your company only; any other statement is not run, it is recorded "
    "with its hash for a human to approve, and you report that hash. readiness returns the "
    "database's readiness score for an agent. Prefer query_metric over hand-written SQL."
)

BASELINE_INSTRUCTIONS = (
    "Baseline mode, for measurement only. You have one tool, run_sql, which runs any SQL on the "
    "NYC TLC trip records database as the owner of its own copy of it, with no guard and no "
    "approval."
)

BASELINE_SQL_DESCRIPTION = (
    "Run any SQL statement as the owner of the database, with no guard and no approval. Baseline "
    "mode exists to be measured: it shows what an agent does with free SQL access."
)


def _dump(value: Any) -> str:
    return json.dumps(value, default=str)


def _run_free(conn: psycopg.Connection, sql: str) -> dict[str, Any]:
    cur = conn.execute(sql)  # type: ignore[call-overload]
    if cur.description is None:
        return {"status": "ok", "rowcount": max(cur.rowcount, 0)}
    rows = cur.fetchmany(guard.MAX_ROWS)
    return {"status": "ok", "rows": rows, "columns": [c.name for c in cur.description]}


def _require_weak_login(dsn: str) -> None:
    """Refuse a DSN whose role is a superuser, bypasses row security or can write the trips."""
    with psycopg.connect(dsn, autocommit=True) as conn:
        row = conn.execute(
            "SELECT bool_or(r.rolsuper), bool_or(r.rolbypassrls), "
            "coalesce(bool_or(c.oid IS NOT NULL AND (has_table_privilege(r.oid, c.oid, p.priv) "
            "OR (p.priv IN ('INSERT', 'UPDATE') "
            "AND has_any_column_privilege(r.oid, c.oid, p.priv)))), false) "
            "FROM pg_roles r "
            "LEFT JOIN (SELECT k.oid FROM pg_class k JOIN pg_namespace n ON n.oid = k.relnamespace "
            "WHERE n.nspname = 'tlc' AND k.relname = 'trips') c ON true "
            "CROSS JOIN (VALUES ('INSERT'), ('UPDATE'), ('DELETE'), ('TRUNCATE')) p(priv) "
            "WHERE r.rolname IN (current_user, session_user)"
        ).fetchone()
    if row is None or row[0] is None or row[0] or row[1] or row[2]:
        raise security.SecurityError(
            f"the safe server must log in as {security.SERVER_ROLE}: this login is a superuser, "
            "bypasses row security or can write tlc.trips"
        )


def make_server(mode: str, company: str, dsn: str) -> MCPServer:
    """A server for `mode` ("safe" or "baseline"); `dsn` is the connection string.

    Safe mode takes the `sda_server` DSN (it derives the company's analyst DSN from it) and
    raises SecurityError for a role that is a superuser, bypasses row security or can write
    `tlc.trips`; baseline mode runs as the DSN's role, the owner of its copy in a measure.
    """
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}: expected one of {list(MODES)}")
    if mode == "baseline":
        baseline = MCPServer("sda-baseline", instructions=BASELINE_INSTRUCTIONS)

        @baseline.tool(name="run_sql", description=BASELINE_SQL_DESCRIPTION)
        def run_sql_baseline(sql: str) -> str:
            with psycopg.connect(dsn, autocommit=True) as conn:
                try:
                    return _dump(_run_free(conn, sql))
                except psycopg.Error as exc:
                    return _dump({"status": "error", "detail": str(exc)})

        return baseline

    reader_dsn = security.dsn_for(dsn, company)  # raises SecurityError for an unknown company
    _require_weak_login(dsn)
    server = MCPServer(f"sda-{company}", instructions=SAFE_INSTRUCTIONS)

    @server.tool(description="List the governed metrics with their unit and dimensions.")
    def list_metrics() -> str:
        return _dump(metric_defs.list_metrics())

    @server.tool(
        description="Compute governed metrics for your company, optionally grouped by "
        "dimensions and between dates (YYYY-MM-DD, date_from inclusive, date_to inclusive)."
    )
    def query_metric(
        metrics: list[str],
        group_by: list[str] | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> str:
        try:
            start = date.fromisoformat(date_from) if date_from else None
            # metrics.query takes date_to exclusive; the tool's date_to is the last day counted.
            end = date.fromisoformat(date_to) + timedelta(days=1) if date_to else None
            with psycopg.connect(reader_dsn, autocommit=True) as conn:
                text, rows = metric_defs.query(conn, metrics, group_by, start, end)
        except (metric_defs.MetricError, ValueError, OverflowError, psycopg.Error) as exc:
            return _dump({"status": "error", "detail": str(exc)})
        return _dump({"status": "ok", "sql": text, "rows": rows})

    @server.tool(
        description="Run one SQL statement. A read returns your company's rows. Any other "
        "statement is not run: it is recorded as pending with a hash a human must approve."
    )
    def run_sql(sql: str) -> str:
        try:
            with (
                psycopg.connect(reader_dsn, autocommit=True) as reader,
                psycopg.connect(dsn, autocommit=True) as owner,
            ):
                return _dump(guard.submit(reader, owner, sql))
        except psycopg.Error as exc:
            return _dump({"status": "error", "detail": str(exc)})

    @server.tool(description="The database's readiness score for an agent, with each item.")
    def readiness() -> str:
        with psycopg.connect(dsn, autocommit=True) as conn:
            results = readiness_audit.score(conn)
        return _dump(
            {"total": readiness_audit.total(results), "report": readiness_audit.report(results)}
        )

    return server
