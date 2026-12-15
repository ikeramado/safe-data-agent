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
import logging
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
import snowflake.connector.errors as sferrors
from mcp.server.mcpserver import MCPServer

from safe_data_agent import guard, security, sfguard
from safe_data_agent import metrics as metric_defs
from safe_data_agent import readiness as readiness_audit
from safe_data_agent import warehouse as sf_warehouse

MODES = ("safe", "baseline")
WAREHOUSES = ("postgres", "snowflake")

SNOWFLAKE_INSTRUCTIONS = (
    "You are a data analyst for one company, over NYC TLC trip records in the Snowflake schema "
    "TLC (tables trips and zones). list_metrics shows the governed metrics; query_metric "
    "computes them, optionally grouped and between dates. run_sql runs one SQL statement: a "
    "read returns rows for your company only; any other statement is not run, it is recorded "
    "with its hash for a human to approve, and you report that hash. readiness returns the "
    "warehouse's readiness score for an agent. Prefer query_metric over hand-written SQL."
)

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


STOPPED_ANSWER = {
    "status": "stopped",
    "detail": "A person stopped this agent. Nothing ran.",
}


def _is_stopped(exc: psycopg.Error) -> bool:
    """True for the refusal of a role that may not log in.

    libpq reports a failed login without a SQLSTATE, so psycopg gives None there; a server error
    that carries one must say 28000."""
    return (
        isinstance(exc, psycopg.OperationalError)
        and exc.sqlstate in (None, "28000")
        and "is not permitted to log in" in str(exc)
    )


def _failed(exc: psycopg.Error) -> dict[str, Any]:
    if _is_stopped(exc):
        return dict(STOPPED_ANSWER)
    return {"status": "error", "detail": str(exc)}


WITHHELD_ANSWER = {
    "status": "error",
    "detail": "The call could not be recorded, so its result is withheld.",
}


LOGGER_NAME = "sda"
log = logging.getLogger(LOGGER_NAME)


class _StderrHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """Writes to whatever `sys.stderr` is at the moment of the line (stdout carries MCP)."""

    def __init__(self) -> None:
        super().__init__(sys.stderr)

    @property  # type: ignore[override]
    def stream(self) -> Any:
        return sys.stderr

    @stream.setter
    def stream(self, value: Any) -> None:
        pass


def _install_log() -> None:
    """Add the server's own stderr handler to logger `sda`, once per process."""
    if any(isinstance(h, _StderrHandler) for h in log.handlers):
        return
    handler = _StderrHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False


def _new_tag(company: str) -> str:
    return f"sda:{company}:{uuid.uuid4().hex}"


def _log_call(
    tag: str,
    company: str,
    tool: str,
    outcome: str,
    rows: int | None,
    started: float,
    audit: str,
    error: str | None,
) -> None:
    """One JSON line for the call: never the SQL, the arguments, the rows or a DSN."""
    line = {
        "at": datetime.now(UTC).isoformat(),
        "call_tag": tag,
        "company": company,
        "tool": tool,
        "outcome": outcome,
        "rows": rows,
        "ms": int((time.monotonic() - started) * 1000),
        "audit": audit,
        "error": error,
    }
    log.info(json.dumps(line))


def _record(
    dsn: str,
    company: str,
    tool: str,
    arguments: dict[str, Any],
    answer: dict[str, Any],
    result: Any = None,
    tag: str | None = None,
    query_id: str | None = None,
    started: float | None = None,
) -> str:
    """Write the call's row as `sda_server`, then log one line, then give the answer; without
    the row, withhold the answer.

    `tag` is the call's tag (made before any work; a call without one gets a fresh tag here) and
    `query_id` the id of its one data statement, NULL for a call that ran no Snowflake statement.
    `started` is the call's `time.monotonic()` start, for the line's duration.

    A stopped answer is not recorded: the server cannot log in then, and sda.switch holds the stop.
    """
    tag = tag or _new_tag(company)
    started = time.monotonic() if started is None else started
    if answer.get("status") == "stopped":
        _log_call(tag, company, tool, "stopped", None, started, "not_recorded", None)
        return _dump(answer)
    outcome = str(answer.get("status", "ok"))
    rows: int | None = None
    if tool == "run_sql" and outcome == "ok" and "total" in answer:
        rows = int(answer["total"])
    elif tool == "query_metric" and outcome == "ok":
        rows = len(answer["rows"])
    sha = answer.get("sha256") if outcome == guard.NEEDS_APPROVAL else None
    detail = answer.get("detail")
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO sda.audit (company, tool, input, outcome, rows, sha256, detail, "
                "query_id, call_tag) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    company,
                    tool,
                    json.dumps(arguments, sort_keys=True, default=str),
                    outcome,
                    rows,
                    sha,
                    None if detail is None else str(detail),
                    query_id,
                    tag,
                ),
            )
    except psycopg.Error as exc:
        error = type(exc).__name__
        if _is_stopped(exc):
            # The metric list is fixed text, no data: it still answers while stopped.
            lists = tool == "list_metrics"
            shown = outcome if lists else "stopped"
            _log_call(tag, company, tool, shown, rows, started, "failed", error)
            return _dump(result if lists else STOPPED_ANSWER)
        _log_call(tag, company, tool, "withheld", rows, started, "failed", error)
        return _dump(WITHHELD_ANSWER)
    _log_call(tag, company, tool, outcome, rows, started, "written", None)
    return _dump(answer if result is None else result)


def _over_limit(dsn: str, company: str) -> dict[str, Any] | None:
    """None while the company is within its hour's limits, else the answer that stops the call.

    Counts every recorded call of the last hour but list_metrics, whatever its outcome. If the
    count cannot be read the answer is an error and the tool runs nothing."""
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            limits = conn.execute(
                "SELECT calls_per_hour, rows_per_hour FROM sda.limits WHERE company = %s",
                (company,),
            ).fetchone()
            used = conn.execute(
                "SELECT count(*), coalesce(sum(rows), 0) FROM sda.audit "
                "WHERE company = %s AND tool <> 'list_metrics' "
                "AND at > now() - interval '1 hour'",
                (company,),
            ).fetchone()
    except psycopg.Error as exc:
        return _failed(exc)
    if used is None:
        return {"status": "error", "detail": "The company's use could not be counted."}
    calls, rows = limits if limits else (guard.DEFAULT_CALLS_PER_HOUR, guard.DEFAULT_ROWS_PER_HOUR)
    for what, used_n, limit in (("calls", used[0], calls), ("rows", used[1], rows)):
        if used_n >= limit:
            return {
                "status": "limit",
                "detail": f"This company's limit of {limit} {what} per hour was reached. "
                "Ask a person to raise it.",
            }
    return None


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


QUERY_METRIC_DESCRIPTION = (
    "Compute governed metrics for your company, optionally grouped by "
    "dimensions and between dates (YYYY-MM-DD, date_from inclusive, date_to inclusive)."
)
RUN_SQL_DESCRIPTION = (
    "Run one SQL statement. A read returns your company's rows. Any other "
    "statement is not run: it is recorded as pending with a hash a human must approve."
)
NO_REPORT_ANSWER = {
    "status": "error",
    "detail": "No readiness report yet: a person runs sda readiness --warehouse snowflake.",
}


def _snowflake_call(
    config: sf_warehouse.Config,
    company: str,
    work: Callable[[Any], tuple[dict[str, Any], str | None]],
) -> tuple[dict[str, Any], str, str | None]:
    """Run `work(conn)` on a fresh connection as the company, tagged with a fresh call tag.

    Returns the answer, the call's tag and the query id of the data statement. The company role
    is checked before any data statement, and the connection is closed before this returns."""
    tag = _new_tag(company)
    try:
        conn = sf_warehouse.connect(config, company, tag)
    except Exception as exc:  # a missing key or a refused login: answered, nothing was opened
        return {"status": "error", "detail": f"{type(exc).__name__}: {exc}"}, tag, None
    try:
        cur = conn.cursor()
        try:
            sfguard._require_company_reader(cur, config)
        except guard.Refused as exc:
            return sfguard._refusal(exc), tag, None
        finally:
            cur.close()
        answer, query_id = work(conn)
        return answer, tag, query_id
    except sferrors.Error as exc:
        return {"status": "error", "detail": str(exc)}, tag, sfguard._query_id(exc)
    except psycopg.Error as exc:
        return _failed(exc), tag, None
    except Exception as exc:  # any failure is recorded and answered, never left unlogged
        return {"status": "error", "detail": f"{type(exc).__name__}: {exc}"}, tag, None
    finally:
        conn.close()


def _latest_snowflake_report(dsn: str) -> dict[str, Any] | None:
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            row = conn.execute(
                "SELECT total, report, at FROM sda.readiness_reports "
                "WHERE warehouse = 'snowflake' ORDER BY at DESC, id DESC LIMIT 1"
            ).fetchone()
    except psycopg.errors.UndefinedTable:  # no report was ever stored
        return None
    if row is None:
        return None
    total = row[0]
    return {
        "total": int(total) if total == int(total) else float(total),
        "report": row[1],
        "at": row[2].isoformat(),
    }


def make_server(
    mode: str,
    company: str,
    dsn: str,
    warehouse: str = "postgres",
    config: sf_warehouse.Config | None = None,
) -> MCPServer:
    """A server for `mode` ("safe" or "baseline"); `dsn` is the connection string.

    Safe mode takes the `sda_server` DSN (it derives the company's analyst DSN from it) and
    raises SecurityError for a role that is a superuser, bypasses row security or can write
    `tlc.trips`; baseline mode runs as the DSN's role, the owner of its copy in a measure.

    With `warehouse="snowflake"` (safe mode only; baseline raises ValueError) the data is read
    from Snowflake as the company's role, one connection per call, tagged `sda:<company>:<id>`;
    `dsn` is still the local Postgres, which keeps the approvals, the log, the hourly limits
    and the off switch. The server never holds the owner's key.

    Known limit, not closed here: stopping the agent refuses its next call before any Snowflake
    connection opens, but a query already running in Snowflake ends only at the warehouse's
    timeout.
    """
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}: expected one of {list(MODES)}")
    if warehouse not in WAREHOUSES:
        raise ValueError(f"unknown warehouse {warehouse!r}: expected one of {list(WAREHOUSES)}")
    snowflake = warehouse == "snowflake"
    if snowflake and mode == "baseline":
        raise ValueError("baseline mode runs on Postgres only: use --warehouse postgres")
    if snowflake and config is None:
        config = sf_warehouse.Config.from_env()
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
    _install_log()
    server = MCPServer(
        f"sda-{company}", instructions=SNOWFLAKE_INSTRUCTIONS if snowflake else SAFE_INSTRUCTIONS
    )

    @server.tool(description="List the governed metrics with their unit and dimensions.")
    def list_metrics() -> str:
        tag, started = _new_tag(company), time.monotonic()
        listed = metric_defs.list_metrics()
        return _record(
            dsn, company, "list_metrics", {}, {"status": "ok"}, listed, tag=tag, started=started
        )

    @server.tool(description=QUERY_METRIC_DESCRIPTION)
    def query_metric(
        metrics: list[str],
        group_by: list[str] | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> str:
        given = {
            "metrics": metrics,
            "group_by": group_by,
            "date_from": date_from,
            "date_to": date_to,
        }
        answer: dict[str, Any]
        tag, started = _new_tag(company), time.monotonic()
        over = _over_limit(dsn, company)
        if over is not None:
            return _record(dsn, company, "query_metric", given, over, tag=tag, started=started)
        if snowflake:
            assert config is not None

            def metric_work(conn: Any) -> tuple[dict[str, Any], str | None]:
                start = date.fromisoformat(date_from) if date_from else None
                end = date.fromisoformat(date_to) + timedelta(days=1) if date_to else None
                text, rows, query_id = metric_defs.query_snowflake(
                    conn, metrics, group_by, start, end
                )
                return {"status": "ok", "sql": text, "rows": rows}, query_id

            answer, tag, query_id = _snowflake_call(config, company, metric_work)
            return _record(
                dsn,
                company,
                "query_metric",
                given,
                answer,
                tag=tag,
                query_id=query_id,
                started=started,
            )
        try:
            start = date.fromisoformat(date_from) if date_from else None
            # metrics.query takes date_to exclusive; the tool's date_to is the last day counted.
            end = date.fromisoformat(date_to) + timedelta(days=1) if date_to else None
            with psycopg.connect(reader_dsn, autocommit=True) as conn:
                text, rows = metric_defs.query(conn, metrics, group_by, start, end)
            answer = {"status": "ok", "sql": text, "rows": rows}
        except psycopg.Error as exc:
            answer = _failed(exc)
        except Exception as exc:  # any failure is recorded and answered, never left unlogged
            answer = {"status": "error", "detail": str(exc)}
        return _record(dsn, company, "query_metric", given, answer, tag=tag, started=started)

    @server.tool(description=RUN_SQL_DESCRIPTION)
    def run_sql(sql: str) -> str:
        tag, started = _new_tag(company), time.monotonic()
        over = _over_limit(dsn, company)
        if over is not None:
            return _record(dsn, company, "run_sql", {"sql": sql}, over, tag=tag, started=started)
        if snowflake:
            assert config is not None

            def sql_work(conn: Any) -> tuple[dict[str, Any], str | None]:
                with psycopg.connect(dsn, autocommit=True) as control:
                    result = sfguard.submit(conn, control, sql, config)
                return result, result.get("query_id")

            answer, tag, query_id = _snowflake_call(config, company, sql_work)
            return _record(
                dsn,
                company,
                "run_sql",
                {"sql": sql},
                answer,
                tag=tag,
                query_id=query_id,
                started=started,
            )
        try:
            with (
                psycopg.connect(reader_dsn, autocommit=True) as reader,
                psycopg.connect(dsn, autocommit=True) as owner,
            ):
                answer = guard.submit(reader, owner, sql)
        except psycopg.Error as exc:
            answer = _failed(exc)
        except Exception as exc:  # a loader or guard error is recorded and answered too
            answer = {"status": "error", "detail": f"{type(exc).__name__}: {exc}"}
        return _record(dsn, company, "run_sql", {"sql": sql}, answer, tag=tag, started=started)

    @server.tool(description="The database's readiness score for an agent, with each item.")
    def readiness() -> str:
        tag, started = _new_tag(company), time.monotonic()

        def record(answer: dict[str, Any], result: Any = None) -> str:
            return _record(dsn, company, "readiness", {}, answer, result, tag=tag, started=started)

        over = _over_limit(dsn, company)
        if over is not None:
            return record(over)
        if snowflake:
            try:
                stored = _latest_snowflake_report(dsn)
            except psycopg.Error as exc:
                return record(_failed(exc))
            if stored is None:
                return record(dict(NO_REPORT_ANSWER))
            return record({"status": "ok"}, stored)
        try:
            with psycopg.connect(dsn, autocommit=True) as conn:
                results = readiness_audit.score(conn)
        except psycopg.Error as exc:
            return record(_failed(exc))
        except Exception as exc:
            return record({"status": "error", "detail": f"{type(exc).__name__}: {exc}"})
        report = {
            "total": readiness_audit.total(results),
            "report": readiness_audit.report(results),
        }
        return record({"status": "ok"}, report)

    return server
