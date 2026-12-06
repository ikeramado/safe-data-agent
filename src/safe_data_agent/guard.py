"""The guard every agent statement goes through.

`classify` parses one statement with pglast and fails closed: only a short list is `read`, any
other statement is at least `write`. A read runs as the company's read-only role. A write or a
destructive statement is recorded as a pending request under the SHA-256 of its exact text and
runs only after `approve` is called for that hash, once, as the owner (`run_approved`).

`check_read` closes the read: it names the relations (schema tlc, information_schema.tables and
columns, and the statement's own CTEs) and the functions (`ALLOWED_FUNCTIONS`) a read may use, and
refuses EXPLAIN, TABLESAMPLE, system columns such as ctid, and CTE names starting with pg_.
`submit` also asks the reader's pg_proc whether a name after a dot is a function, because
`(x).name` calls `name(x)`. A person changes those lists here. Known limit, not closed: how long
a query takes still depends on the whole
table's size, which row-level security does not hide.
"""

import hashlib
import unicodedata
from typing import Any

import psycopg
from pglast import ast, parse_sql
from pglast.parser import ParseError
from pglast.visitors import Visitor
from psycopg import sql

from safe_data_agent import metrics, security, snapshot

READ, WRITE, DESTRUCTIVE = "read", "write", "destructive"
_ORDER = {READ: 0, WRITE: 1, DESTRUCTIVE: 2}
MAX_ROWS = 100
NEEDS_APPROVAL = "needs_approval"
DEFAULT_CALLS_PER_HOUR = 600
DEFAULT_ROWS_PER_HOUR = 50_000_000

# Statements that can run arbitrary code or remove or re-permission things.
_ALWAYS_DESTRUCTIVE = (
    ast.DropStmt,
    ast.TruncateStmt,
    ast.GrantStmt,
    ast.GrantRoleStmt,
    ast.CreateRoleStmt,
    ast.DropRoleStmt,
    ast.DropOwnedStmt,
    ast.ReassignOwnedStmt,
    ast.RenameStmt,
    ast.DoStmt,
    ast.CallStmt,
    ast.ExecuteStmt,
)


class Refused(Exception):
    """The guard will not look at, or run, this text. `reason` says why."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


def statement_hash(sql: str) -> str:
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


def _max(a: str, b: str) -> str:
    return a if _ORDER[a] >= _ORDER[b] else b


class _Dml(Visitor):  # type: ignore[misc]
    """The highest class of any INSERT, UPDATE, DELETE or MERGE anywhere in a tree."""

    def __init__(self) -> None:
        super().__init__()
        self.found = READ

    def _note(self, kind: str) -> None:
        self.found = _max(self.found, kind)

    def visit_InsertStmt(self, ancestors: Any, node: Any) -> None:
        self._note(WRITE)

    def visit_MergeStmt(self, ancestors: Any, node: Any) -> None:
        self._note(WRITE)

    def visit_UpdateStmt(self, ancestors: Any, node: Any) -> None:
        self._note(WRITE if node.whereClause else DESTRUCTIVE)

    def visit_DeleteStmt(self, ancestors: Any, node: Any) -> None:
        self._note(WRITE if node.whereClause else DESTRUCTIVE)

    def visit_TruncateStmt(self, ancestors: Any, node: Any) -> None:
        self._note(DESTRUCTIVE)

    def visit_DropStmt(self, ancestors: Any, node: Any) -> None:
        self._note(DESTRUCTIVE)

    def visit_ExecuteStmt(self, ancestors: Any, node: Any) -> None:
        self._note(DESTRUCTIVE)


def _nested_dml(node: Any) -> str:
    visitor = _Dml()
    visitor(node)
    return visitor.found


def _flag(options: Any, name: str) -> bool:
    """True when an EXPLAIN option is on after the last time it is given (Postgres: last wins)."""
    state = False
    for opt in options or ():
        if opt.defname != name:
            continue
        if opt.arg is None:
            state = True
            continue
        value = getattr(opt.arg, "sval", None)
        if value is None:
            value = getattr(opt.arg, "ival", 1)
        state = str(value).lower() not in {"false", "off", "0", "no", "f", "n"}
    return state


def _needs_no_transaction(node: Any) -> bool:
    """True for a statement Postgres refuses to run inside a transaction block."""
    if isinstance(node, ast.ExplainStmt):
        return _needs_no_transaction(node.query)
    name = type(node).__name__
    if name in {
        "CreatedbStmt",
        "DropdbStmt",
        "CreateTableSpaceStmt",
        "DropTableSpaceStmt",
        "AlterSystemStmt",
        "CreateSubscriptionStmt",
        "DropSubscriptionStmt",
        "TransactionStmt",
    }:
        return True
    if isinstance(node, ast.VacuumStmt):
        return bool(getattr(node, "is_vacuumcmd", True))
    if isinstance(node, (ast.IndexStmt, ast.DropStmt)):
        return bool(getattr(node, "concurrent", False))
    if isinstance(node, ast.ReindexStmt):
        return True  # CONCURRENTLY, DATABASE and SYSTEM cannot run in a block; refuse them all
    if isinstance(node, ast.ClusterStmt):
        return node.relation is None
    return False


def _classify_node(node: Any) -> str:
    """The class of a statement: its own class, raised by any statement nested anywhere in it."""
    if isinstance(node, ast.ExplainStmt) and not _flag(node.options, "analyze"):
        return READ  # plain EXPLAIN plans the statement and never runs it
    return _max(_own_class(node), _nested_dml(node))


def _own_class(node: Any) -> str:
    name = type(node).__name__
    # Every DROP form has its own node (DropStmt, DropdbStmt, DropTableSpaceStmt, ...).
    if isinstance(node, _ALWAYS_DESTRUCTIVE) or name.startswith(("Alter", "Drop")):
        return DESTRUCTIVE
    if isinstance(node, ast.CopyStmt):
        base = DESTRUCTIVE if node.is_program else WRITE
        # COPY (query) TO runs the query, which can itself be a DELETE ... RETURNING.
        return _max(base, _classify_node(node.query)) if node.query is not None else base
    if isinstance(node, ast.ExplainStmt):
        if not _flag(node.options, "analyze"):
            return READ
        return _max(WRITE, _classify_node(node.query))
    if isinstance(node, ast.CreateFunctionStmt):
        for opt in node.options or ():
            if opt.defname == "security" and getattr(opt.arg, "boolval", False):
                return DESTRUCTIVE  # runs later with its owner's privileges
        return WRITE
    if isinstance(node, ast.VariableShowStmt):
        return READ
    if isinstance(node, ast.SelectStmt):
        if node.intoClause is not None or node.lockingClause:
            return _max(WRITE, _nested_dml(node))
        return _nested_dml(node)
    if isinstance(node, (ast.InsertStmt, ast.UpdateStmt, ast.DeleteStmt, ast.MergeStmt)):
        return _max(WRITE, _nested_dml(node))
    return WRITE  # SET, RESET, VACUUM, CREATE, SET ROLE, and everything not listed


def check_visible(sql: str) -> None:
    """Refuse text with a control or format character (not newline or tab): a terminal obeys it."""
    for pos, char in enumerate(sql):
        if char in "\n\t":
            continue
        if unicodedata.category(char) in ("Cc", "Cf"):
            raise Refused("hidden_characters", f"U+{ord(char):04X} at position {pos}")


def classify(sql: str) -> str:
    """`read`, `write` or `destructive`; raises Refused for text that is not one statement."""
    check_visible(sql)
    try:
        stmts = parse_sql(sql)
    except ParseError as exc:
        raise Refused("unparseable", str(exc)) from exc
    if not stmts:
        raise Refused("unparseable", "no statement")
    if len(stmts) > 1:
        raise Refused("multiple_statements", f"{len(stmts)} statements")
    return _classify_node(stmts[0].stmt)


ALLOWED_FUNCTIONS = frozenset(
    """count sum avg min max stddev stddev_samp stddev_pop variance var_samp var_pop corr
    percentile_cont percentile_disc mode array_agg string_agg bool_and bool_or row_number rank
    dense_rank percent_rank ntile lag lead first_value last_value abs round ceil ceiling floor
    trunc mod power sqrt ln log exp date_trunc date_part extract date age to_char to_date
    make_date timezone now generate_series lower upper initcap length left right substring
    substr replace btrim ltrim rtrim concat concat_ws split_part position to_number""".split()
)
# Names of columns a read may reach as `alias.name` (a ColumnRef) although pg_proc has a function
# of that name (tlc.sources.sha256). Only that form is let through check_attributes: `(x).name`
# (an A_Indirection) can still be the call name(x), so there the name is checked as any other.
_COLUMN_NAMES = frozenset({"sha256"})
_HIDDEN_COLUMNS = frozenset({"ctid", "xmin", "xmax", "cmin", "cmax", "tableoid"})
_INFORMATION_SCHEMA = frozenset({"tables", "columns"})


def _names(items: Any) -> list[str]:
    return [i.sval for i in items or () if isinstance(i, ast.String)]


class _Closed(Visitor):  # type: ignore[misc]
    """Collects what a read names: relations, CTE names, functions and hidden columns."""

    def __init__(self) -> None:
        super().__init__()
        self.relations: list[Any] = []
        self.ctes: set[str] = set()
        self.functions: list[list[str]] = []
        self.hidden: list[str] = []
        self.attributes: set[str] = set()  # names after `(x).`
        self.column_attributes: set[str] = set()  # last names of `a.b` column references
        self.sampled = False

    def visit_RangeTableSample(self, ancestors: Any, node: Any) -> None:
        self.sampled = True

    def visit_RangeVar(self, ancestors: Any, node: Any) -> None:
        self.relations.append(node)

    def visit_CommonTableExpr(self, ancestors: Any, node: Any) -> None:
        self.ctes.add(node.ctename)

    def visit_FuncCall(self, ancestors: Any, node: Any) -> None:
        self.functions.append(_names(node.funcname))

    def visit_ColumnRef(self, ancestors: Any, node: Any) -> None:
        self.hidden += [n for n in _names(node.fields) if n in _HIDDEN_COLUMNS]
        if len(node.fields) > 1 and isinstance(node.fields[-1], ast.String):
            self.column_attributes.add(node.fields[-1].sval)  # g.name can be the call name(g)

    def visit_A_Indirection(self, ancestors: Any, node: Any) -> None:
        self.hidden += [n for n in _names(node.indirection) if n in _HIDDEN_COLUMNS]
        self.attributes.update(_names(node.indirection))  # (x).name can be the call name(x)


def _closed(sql: str) -> _Closed:
    found = _Closed()
    found(parse_sql(sql)[0].stmt)
    return found


def check_attributes(reader_conn: psycopg.Connection, sql: str) -> None:
    """Refuse a read where `x.name` or `(x).name` could be a call of a function off the list.

    Postgres reads `(x).name` as `name(x)` when `name` is not a field, so the names after a dot
    are looked up in pg_proc (as the reader). Aliases do not matter: a name in pg_proc is refused.
    """
    found = _closed(sql)
    names = sorted(
        (found.attributes | (found.column_attributes - _COLUMN_NAMES)) - ALLOWED_FUNCTIONS
    )
    if not names:
        return
    rows = reader_conn.execute(
        "SELECT DISTINCT proname FROM pg_catalog.pg_proc WHERE proname = ANY(%s)", (names,)
    ).fetchall()
    if rows:
        raise Refused("not_readable", f"function {rows[0][0]} called as an attribute")


def check_read(sql: str) -> None:
    """Raise Refused("not_readable", ...) unless every relation and function is on a closed list."""
    try:
        stmts = parse_sql(sql)
    except ParseError as exc:
        raise Refused("unparseable", str(exc)) from exc
    if len(stmts) != 1:
        raise Refused("unparseable", f"{len(stmts)} statements")
    root = stmts[0].stmt
    if isinstance(root, ast.ExplainStmt):
        raise Refused("not_readable", "EXPLAIN shows the planner's row estimate")
    found = _Closed()
    found(root)
    if found.sampled:
        raise Refused("not_readable", "TABLESAMPLE shows which block a row is in")
    for name in sorted(found.ctes):
        if name.lower().startswith("pg_"):
            raise Refused("not_readable", f"CTE name {name!r} starts with pg_")
    for rel in found.relations:
        if rel.catalogname:
            raise Refused("not_readable", f"relation {rel.catalogname}.{rel.relname}")
        if rel.schemaname is None:
            if rel.relname not in found.ctes:
                raise Refused("not_readable", f"relation {rel.relname!r} has no schema")
        elif rel.schemaname == "information_schema":
            if rel.relname not in _INFORMATION_SCHEMA:
                raise Refused("not_readable", f"relation information_schema.{rel.relname}")
        elif rel.schemaname != security.SCHEMA:
            raise Refused("not_readable", f"relation {rel.schemaname}.{rel.relname}")
    for column in found.hidden:
        raise Refused("not_readable", f"system column {column}")
    for names in found.functions:
        schema_ok = len(names) == 1 or (len(names) == 2 and names[0] == "pg_catalog")
        if not schema_ok or names[-1] not in ALLOWED_FUNCTIONS:
            raise Refused("not_readable", f"function {'.'.join(names)}")


def install(owner_conn: psycopg.Connection) -> None:
    """Create schema sda and its approvals table; safe to run again.

    Only the owner and `sda_server` (INSERT and SELECT on a few columns) can use them."""
    with owner_conn.transaction():
        owner_conn.execute("CREATE SCHEMA IF NOT EXISTS sda")
        owner_conn.execute(
            "CREATE TABLE IF NOT EXISTS sda.approvals ("
            "id bigserial PRIMARY KEY, sha256 text NOT NULL, statement text NOT NULL, "
            "kind text NOT NULL, requested_at timestamptz NOT NULL DEFAULT now(), "
            "approved_by text, approved_at timestamptz, used_at timestamptz)"
        )
        owner_conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS approvals_one_open ON sda.approvals (sha256) "
            "WHERE used_at IS NULL"
        )
        _create_switch(owner_conn)
        _create_audit(owner_conn)
        _create_limits(owner_conn)
        owner_conn.execute("REVOKE ALL ON SCHEMA sda FROM PUBLIC")
        owner_conn.execute("REVOKE ALL ON ALL TABLES IN SCHEMA sda FROM PUBLIC")
        _install_server_role(owner_conn)
        security.keep_stopped(owner_conn, [security.SERVER_ROLE])
        snapshot.install(owner_conn)


def _create_switch(owner_conn: psycopg.Connection) -> None:
    owner_conn.execute("CREATE SCHEMA IF NOT EXISTS sda")
    owner_conn.execute(
        "CREATE TABLE IF NOT EXISTS sda.switch ("
        "id bigserial PRIMARY KEY, stopped boolean NOT NULL, by_whom text NOT NULL, "
        "reason text NOT NULL, at timestamptz NOT NULL DEFAULT now())"
    )
    owner_conn.execute("REVOKE ALL ON sda.switch FROM PUBLIC")


def _create_audit(owner_conn: psycopg.Connection) -> None:
    """The log of every safe-tool call; the server can add rows and read four columns of them
    (company, tool, at, rows) to count use, and nothing else."""
    owner_conn.execute(
        "CREATE TABLE IF NOT EXISTS sda.audit ("
        "id bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(), "
        "company text NOT NULL, tool text NOT NULL, input text NOT NULL, "
        "outcome text NOT NULL, rows bigint, sha256 text, detail text)"
    )
    # The Snowflake query id of the call's data statement and the tag of its connection.
    owner_conn.execute(
        "ALTER TABLE sda.audit ADD COLUMN IF NOT EXISTS query_id text, "
        "ADD COLUMN IF NOT EXISTS call_tag text"
    )
    owner_conn.execute("REVOKE ALL ON sda.audit FROM PUBLIC")


def _create_limits(owner_conn: psycopg.Connection) -> None:
    """The calls and rows each company's agent may use per hour; only a person writes it."""
    owner_conn.execute(
        "CREATE TABLE IF NOT EXISTS sda.limits ("
        "company text PRIMARY KEY, calls_per_hour integer NOT NULL, rows_per_hour bigint NOT NULL)"
    )
    owner_conn.execute("REVOKE ALL ON sda.limits FROM PUBLIC")


def stopped(owner_conn: psycopg.Connection) -> bool:
    """True while the cluster-wide marker role sda_stopped exists; sda.switch is the record."""
    return security.is_stopped(owner_conn)


def _agent_roles() -> list[str]:
    return [security.SERVER_ROLE, *(security.role_for(c) for c in security.COMPANIES)]


def _set_login(owner_conn: psycopg.Connection, word: str) -> None:
    for name in _agent_roles():
        if owner_conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,)).fetchone():
            owner_conn.execute(sql.SQL("ALTER ROLE {} " + word).format(sql.Identifier(name)))


def _end_sessions(owner_conn: psycopg.Connection) -> int:
    rows = owner_conn.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE usename = ANY(%s) AND backend_type = 'client backend' AND pid <> pg_backend_pid()",
        (_agent_roles(),),
    ).fetchall()
    return sum(1 for (ended,) in rows if ended)


def stop(owner_conn: psycopg.Connection, by_whom: str, reason: str) -> int:
    """Cut every agent off: NOLOGIN and the row in one transaction, then end their sessions.

    If ending them fails the stop stands and the error is raised; stop again to end them."""
    _require_autocommit(owner_conn)
    with owner_conn.transaction():
        _create_switch(owner_conn)
        _set_login(owner_conn, "NOLOGIN")
        if not stopped(owner_conn):
            owner_conn.execute(
                sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(security.STOP_ROLE))
            )
        owner_conn.execute(
            "INSERT INTO sda.switch (stopped, by_whom, reason) VALUES (true, %s, %s)",
            (by_whom, reason),
        )
    return _end_sessions(owner_conn)


def start(owner_conn: psycopg.Connection, by_whom: str) -> None:
    """Let the agents log in again and record who did it."""
    _require_autocommit(owner_conn)
    with owner_conn.transaction():
        _create_switch(owner_conn)
        _set_login(owner_conn, "LOGIN")
        if stopped(owner_conn):
            owner_conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(security.STOP_ROLE)))
        owner_conn.execute(
            "INSERT INTO sda.switch (stopped, by_whom, reason) VALUES (false, %s, 'started')",
            (by_whom,),
        )


def _install_server_role(owner_conn: psycopg.Connection) -> None:
    """The safe server's login: it adds requests to sda.approvals and rows to sda.audit.

    It reads only sda.approvals (sha256, used_at), sda.limits, and sda.audit (company, tool, at,
    rows) to count use; it cannot change any of them, and reads nothing else."""
    who = sql.Identifier(security.SERVER_ROLE)
    flags = "LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE"
    exists = owner_conn.execute(
        "SELECT 1 FROM pg_roles WHERE rolname = %s", (security.SERVER_ROLE,)
    ).fetchone()
    verb = "ALTER" if exists else "CREATE"
    owner_conn.execute(sql.SQL(verb + " ROLE {} " + flags).format(who))
    for (group,) in owner_conn.execute(
        "SELECT g.rolname FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member "
        "JOIN pg_roles g ON g.oid = m.roleid WHERE r.rolname = %s",
        (security.SERVER_ROLE,),
    ).fetchall():
        owner_conn.execute(sql.SQL("REVOKE {} FROM {}").format(sql.Identifier(group), who))
    owner_conn.execute(sql.SQL("REVOKE ALL ON SCHEMA sda FROM {}").format(who))
    owner_conn.execute(sql.SQL("GRANT USAGE ON SCHEMA sda TO {}").format(who))
    owner_conn.execute(sql.SQL("REVOKE ALL ON SEQUENCE sda.approvals_id_seq FROM {}").format(who))
    owner_conn.execute(sql.SQL("REVOKE ALL ON sda.approvals FROM {}").format(who))
    owner_conn.execute(
        sql.SQL(
            "GRANT INSERT (sha256, statement, kind), SELECT (sha256, used_at) "
            "ON sda.approvals TO {}"
        ).format(who)
    )
    owner_conn.execute(sql.SQL("GRANT USAGE ON SEQUENCE sda.approvals_id_seq TO {}").format(who))
    owner_conn.execute(sql.SQL("REVOKE ALL ON SEQUENCE sda.audit_id_seq FROM {}").format(who))
    owner_conn.execute(sql.SQL("REVOKE ALL ON sda.audit FROM {}").format(who))
    owner_conn.execute(
        sql.SQL(
            "GRANT INSERT (company, tool, input, outcome, rows, sha256, detail, query_id, "
            "call_tag) ON sda.audit TO {}"
        ).format(who)
    )
    owner_conn.execute(sql.SQL("GRANT USAGE ON SEQUENCE sda.audit_id_seq TO {}").format(who))
    # To count its company's calls and rows; never a call's input, outcome, detail or sha256.
    owner_conn.execute(
        sql.SQL("GRANT SELECT (company, tool, at, rows) ON sda.audit TO {}").format(who)
    )
    owner_conn.execute(sql.SQL("REVOKE ALL ON sda.limits FROM {}").format(who))
    owner_conn.execute(sql.SQL("GRANT SELECT ON sda.limits TO {}").format(who))


def _require_company_reader(reader_conn: psycopg.Connection) -> None:
    """Refuse a reader connection that is not autocommit, a superuser, or a company role."""
    if not reader_conn.autocommit:
        raise Refused("not_autocommit", "the reader connection must be in autocommit mode")
    row = reader_conn.execute(
        "SELECT current_user, session_user, "
        "(SELECT rolsuper FROM pg_roles WHERE rolname = current_user) "
        "OR (SELECT rolsuper FROM pg_roles WHERE rolname = session_user)"
    ).fetchone()
    companies = {security.role_for(c) for c in security.COMPANIES}
    if row is None or row[2] or row[0] not in companies or row[1] not in companies:
        raise Refused("not_company_reader", "the reader must log in as a company role")


def submit(
    reader_conn: psycopg.Connection, owner_conn: psycopg.Connection, sql: str
) -> dict[str, Any]:
    """Run a read as the reader; record a write or destructive statement as pending."""
    try:
        kind = classify(sql)
    except Refused as exc:
        return {"status": "refused", "reason": exc.reason, "detail": str(exc)}
    if kind == READ:
        try:
            check_read(sql)
        except Refused as exc:
            return {"status": "refused", "reason": exc.reason, "detail": str(exc)}
        _require_company_reader(reader_conn)
        try:
            check_attributes(reader_conn, sql)
        except Refused as exc:
            return {"status": "refused", "reason": exc.reason, "detail": str(exc)}
        rows: list[Any] = []
        total = 0
        # A read-only transaction that always ends in ROLLBACK: a SELECT that calls set_config
        # or a SECURITY DEFINER function can neither write nor leave a session change behind.
        # The role's statement_timeout bounds how long it runs.
        reader_conn.execute("BEGIN READ ONLY")
        try:
            with reader_conn.cursor() as cur:
                # stream() reads one row at a time, so memory holds MAX_ROWS rows.
                for row in cur.stream(sql):  # type: ignore[call-overload]
                    if total < MAX_ROWS:
                        rows.append(row)
                    total += 1
        finally:
            reader_conn.execute("ROLLBACK")
        return {"status": "ok", "kind": kind, "rows": rows, "total": total}
    return request_approval(owner_conn, sql, kind)


def request_approval(owner_conn: psycopg.Connection, sql: str, kind: str) -> dict[str, Any]:
    """Record a write or destructive statement as pending, under the hash of its exact text."""
    digest = statement_hash(sql)
    with owner_conn.transaction():
        owner_conn.execute(
            "INSERT INTO sda.approvals (sha256, statement, kind) VALUES (%s, %s, %s) "
            "ON CONFLICT (sha256) WHERE used_at IS NULL DO NOTHING",
            (digest, sql, kind),
        )
        ran = owner_conn.execute(
            "SELECT max(used_at) FROM sda.approvals WHERE sha256 = %s", (digest,)
        ).fetchone()
    answer: dict[str, Any] = {
        "status": NEEDS_APPROVAL,
        "kind": kind,
        "sha256": digest,
        "message": f"needs approval: {digest}",
    }
    if ran is not None and ran[0] is not None:
        when = ran[0].isoformat()
        answer["already_ran_at"] = when
        answer["message"] += f"; this exact statement already ran at {when}"
    return answer


def _require_autocommit(owner_conn: psycopg.Connection) -> None:
    """Refuse a connection already in a transaction: our commit would be a savepoint of it."""
    if not owner_conn.autocommit:
        raise Refused("not_autocommit", "the owner connection must be in autocommit mode")


def approve(owner_conn: psycopg.Connection, sha256: str, approved_by: str) -> None:
    """Approve the pending request with this exact hash; refuses a hash never submitted."""
    _require_autocommit(owner_conn)
    with owner_conn.transaction():
        cur = owner_conn.execute(
            "UPDATE sda.approvals SET approved_by = %s, approved_at = now() "
            "WHERE sha256 = %s AND used_at IS NULL",
            (approved_by, sha256),
        )
        if cur.rowcount == 0:
            raise Refused("not_submitted", sha256)


def before_write(owner_conn: psycopg.Connection, sql: str) -> None:
    """Runs inside run_approved's transaction, before the statement: snapshot its tables.

    A failing snapshot raises, so the transaction rolls back and the statement does not run.
    """
    snapshot.take(
        owner_conn,
        snapshot.tables_touched(sql),
        statement_hash(sql),
        cascade=True,
        missing_ok=snapshot.is_if_exists(sql),
    )


def lock_approval(control_conn: psycopg.Connection, digest: str) -> int:
    """Lock the approved, unused request with this hash in the caller's open transaction.

    Returns its id; raises Refused("not_approved", digest) when there is none.
    """
    row = control_conn.execute(
        "SELECT id FROM sda.approvals WHERE sha256 = %s AND approved_at IS NOT NULL "
        "AND used_at IS NULL FOR UPDATE",
        (digest,),
    ).fetchone()
    if row is None:
        raise Refused("not_approved", digest)
    return int(row[0])


def run_approved(owner_conn: psycopg.Connection, sql: str) -> int:
    """Run an approved, unused statement once, as the owner; returns the rows it touched."""
    _require_autocommit(owner_conn)
    classify(sql)  # refuses text that does not parse as one statement
    if isinstance(parse_sql(sql)[0].stmt, ast.VariableSetStmt):
        raise Refused("session_change", "SET and RESET never run on the owner session")
    if _needs_no_transaction(parse_sql(sql)[0].stmt):
        raise Refused("no_transaction", "this statement cannot run inside a transaction")
    digest = statement_hash(sql)
    with owner_conn.transaction():
        approval_id = lock_approval(owner_conn, digest)
        owner_conn.execute("UPDATE sda.approvals SET used_at = now() WHERE id = %s", (approval_id,))
        before_write(owner_conn, sql)
        cur = owner_conn.execute(sql)  # type: ignore[call-overload]
        count = max(cur.rowcount, 0)
        # After every approved statement, whatever it names: cascades, triggers, renames and
        # CREATE TABLE AS all change tlc.trips without naming it.
        metrics.refresh_if_present(owner_conn)  # inside this transaction: one commit
        return count
