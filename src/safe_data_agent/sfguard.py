"""The guard on Snowflake: it classifies one statement, runs a closed read as the company, and
records everything else for a person to approve.

`classify` parses with sqlglot's Snowflake dialect and fails closed: only a query is `read`, any
statement not listed is at least `write`. `check_read` closes the read the way `guard.check_read`
does on Postgres: a closed list of relations, no time travel, sampling, stage or table function,
no `METADATA$` column, and only the functions of `ALLOWED_FUNCTIONS`. `submit` runs a read once,
as is, on the company's connection; a write or a destructive statement goes to the local Postgres
approval list under the same hash (`guard.request_approval`) and is never sent to Snowflake.

Known limit, not closed: a statement the Snowflake parser reads differently from sqlglot. The
company role's grants and its row access policy are what hold then.
"""

import re
from typing import Any

import snowflake.connector.errors as sferrors
import sqlglot
from sqlglot import exp

from safe_data_agent import guard, warehouse
from safe_data_agent.guard import DESTRUCTIVE, READ, WRITE, Refused

TIMEOUT_ERRNO = 630
FETCH_SIZE = 1000
LIMIT_DETAIL = "The query ran past the warehouse's time limit and was stopped."

# The Snowflake spellings, then what sqlglot 30 names the node of those that differ.
ALLOWED_FUNCTIONS = frozenset(
    """count sum avg min max median mode stddev stddev_samp stddev_pop variance var_samp var_pop
    corr count_if any_value listagg array_agg row_number rank dense_rank percent_rank cume_dist
    ntile lag lead first_value last_value abs round ceil floor trunc mod power sqrt ln log exp
    sign div0 date_trunc date_part extract to_date to_timestamp dateadd datediff year month day
    dayofweek dayofmonth hour minute quarter week last_day lower upper initcap length len left
    right substr substring replace trim ltrim rtrim concat concat_ws split_part position contains
    startswith endswith cast try_cast to_number to_varchar to_char coalesce nullif iff case nvl
    ifnull zeroifnull greatest least current_date current_timestamp
    date_add day_of_month day_of_week ends_with group_concat if starts_with str_position
    timestamp_trunc ts_or_ds_to_date variance_pop""".split()
)

_RELATIONS = frozenset(
    {("tlc", "trips"), ("tlc", "zones"), ("tlc", "daily"), ("information_schema", "columns")}
)
_PARAMETER = re.compile(r"(?<![%\w])%s(?!\w)")
_OWN_DATABASE = "sda"
_CURRENT_OK = frozenset({"current_date", "current_timestamp"})
# Syntax that sqlglot models as a function: AND, OR, EXISTS(...).
_SYNTAX = (exp.Connector, exp.Exists)
_STATEMENTS = (
    exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter, exp.Copy,
    exp.TruncateTable, exp.Command, exp.Grant, exp.Revoke, exp.Use, exp.Set,
)  # fmt: skip


def _parse(sql: str) -> list[Any]:
    # The connector's `%s` parameter marks (what `metrics.build_snowflake` writes) read as
    # placeholders; the agent's text is sent with no parameters, so Snowflake refuses one.
    try:
        statements = sqlglot.parse(_PARAMETER.sub("?", sql), read="snowflake")
    except Exception as exc:  # sqlglot raises ParseError, TokenError and, rarely, others
        raise Refused("unparseable", str(exc)) from exc
    return [s for s in statements if s is not None]


def _own(node: Any) -> str:
    name = type(node).__name__
    if isinstance(
        node,
        (exp.Drop, exp.TruncateTable, exp.Alter, exp.Grant, exp.Revoke, exp.Use, exp.Set,
         exp.Command),
    ) or name.startswith("Alter"):  # fmt: skip
        return DESTRUCTIVE
    if isinstance(node, (exp.Update, exp.Delete)):
        return WRITE if node.args.get("where") else DESTRUCTIVE
    if isinstance(node, exp.Query):
        return WRITE if node.args.get("into") else READ
    return WRITE  # INSERT, MERGE, CREATE, COPY, SHOW, DESCRIBE and everything not listed


def classify(sql: str) -> str:
    """`read`, `write` or `destructive`; raises Refused for text that is not one statement."""
    guard.check_visible(sql)
    statements = _parse(sql)
    if not statements:
        raise Refused("unparseable", "no statement")
    if len(statements) > 1:
        raise Refused("multiple_statements", f"{len(statements)} statements")
    root = statements[0]
    kind = _own(root)
    if isinstance(root, exp.Query):
        for node in root.find_all(*_STATEMENTS):
            kind = guard._max(kind, _own(node))
    return kind


def _function_name(node: Any) -> str:
    return (node.name if isinstance(node, exp.Anonymous) else node.sql_name()).lower()


def check_read(sql: str) -> None:
    """Raise Refused("not_readable", ...) unless every relation and function is on a closed list."""
    statements = _parse(sql)
    if len(statements) != 1:
        raise Refused("unparseable", f"{len(statements)} statements")
    root = statements[0]
    if not isinstance(root, exp.Query):
        raise Refused("not_readable", "not a query")
    for call in root.find_all(exp.TableFromRows):
        inner = call.this
        if isinstance(inner, exp.Func) and not isinstance(inner, exp.Anonymous):
            fn = inner.sql_name()
        else:
            fn = inner.name or inner.sql(dialect="snowflake")
        raise Refused("not_readable", f"table function {str(fn).upper()} is not allowed")
    for kind, what in (
        (exp.Changes, "CHANGES"),
        (exp.HistoricalData, "time travel"),
        (exp.TableSample, "SAMPLE shows which rows are stored together"),
        (exp.Lateral, "a table function"),
        (exp.Parameter, "a session variable"),
        (exp.SessionParameter, "a session parameter"),
    ):
        if next(root.find_all(kind), None) is not None:
            raise Refused("not_readable", what)
    for table in root.find_all(exp.Table):
        _check_table(table)
    for ident in root.find_all(exp.Identifier):
        if str(ident.this).upper().startswith("METADATA$"):
            raise Refused("not_readable", f"system column {ident.this}")
    for column in root.find_all(exp.Column):
        name = column.name.lower()
        if name.startswith("current_") and name not in _CURRENT_OK:
            raise Refused("not_readable", f"function {name}")
    for node in root.find_all(exp.Func):
        if isinstance(node, _SYNTAX):
            continue
        name = _function_name(node)
        if isinstance(node.parent, exp.Dot):
            raise Refused("not_readable", f"qualified function {name}")
        if name not in ALLOWED_FUNCTIONS:
            raise Refused("not_readable", f"function {name}")


def _cte_in_scope(table: Any, name: str) -> bool:
    """True when a CTE called `name` is visible where `table` stands.

    A WITH is visible in the body of the query that holds it and in the CTEs after it (the
    CTE itself only when the WITH is RECURSIVE); a WITH inside a subquery is not visible outside.
    """
    child, node = table, table.parent
    while node is not None:
        with_ = node.args.get("with") or node.args.get("with_")
        if isinstance(with_, exp.With):
            ctes = list(with_.expressions)
            names = [c.alias_or_name.lower() for c in ctes]
            if name in names:
                if child is not with_:
                    return True  # in the body of the query that holds the WITH
                # inside the WITH itself: find which CTE holds the table
                part = table
                while part.parent is not with_:
                    part = part.parent
                at = ctes.index(part)
                last = len(names) - 1 - names[::-1].index(name)
                if at > last or (at == last and with_.args.get("recursive")):
                    return True
        child, node = node, node.parent
    return False


def _check_table(table: Any) -> None:
    this = table.this
    if not isinstance(this, exp.Identifier):
        raise Refused("not_readable", f"relation {table.sql(dialect='snowflake')}")
    name, schema, database = this.name.lower(), table.db.lower(), table.catalog.lower()
    shown = ".".join(p for p in (database, schema, name) if p)
    if not schema and not database:
        if _cte_in_scope(table, name):
            return
        raise Refused("not_readable", f"relation {shown!r} has no schema")
    if database not in ("", _OWN_DATABASE) or (schema, name) not in _RELATIONS:
        raise Refused("not_readable", f"relation {shown}")


def _refusal(exc: Refused) -> dict[str, Any]:
    return {"status": "refused", "reason": exc.reason, "detail": str(exc)}


def _require_company_reader(cur: Any, config: warehouse.Config) -> None:
    cur.execute("SELECT CURRENT_ROLE()")
    row = cur.fetchone()
    role = str(row[0]).lower() if row and row[0] is not None else ""
    if role not in {config.roles["uber"].lower(), config.roles["lyft"].lower()}:
        raise Refused("not_company_reader", "the reader must log in as a company role")


def _query_id(exc: Any) -> Any:
    return getattr(exc, "sfqid", None)


def submit(
    reader_conn: Any, control_conn: Any, sql: str, config: warehouse.Config
) -> dict[str, Any]:
    """Run a read as the company; record any other statement as pending in the local Postgres."""
    try:
        kind = classify(sql)
    except Refused as exc:
        return _refusal(exc)
    if kind != READ:
        return guard.request_approval(control_conn, sql, kind)
    try:
        check_read(sql)
    except Refused as exc:
        return _refusal(exc)
    cur = reader_conn.cursor()
    try:
        try:
            _require_company_reader(cur, config)
        except Refused as exc:
            return _refusal(exc)
        rows: list[Any] = []
        total = 0
        cur.execute(sql)
        while True:
            batch = cur.fetchmany(FETCH_SIZE)
            if not batch:
                break
            room = guard.MAX_ROWS - len(rows)
            if room > 0:
                rows.extend(batch[:room])
            total += len(batch)
        return {"status": "ok", "kind": kind, "rows": rows, "total": total, "query_id": cur.sfqid}
    except sferrors.ProgrammingError as exc:
        if exc.errno == TIMEOUT_ERRNO:
            return {"status": "limit", "detail": LIMIT_DETAIL, "query_id": _query_id(exc)}
        return {"status": "error", "detail": str(exc), "query_id": _query_id(exc)}
    except sferrors.Error as exc:
        return {"status": "error", "detail": str(exc), "query_id": _query_id(exc)}
    finally:
        cur.close()
