"""The guard every agent statement goes through.

`classify` parses one statement with pglast and fails closed: only a short list is `read`, any
other statement is at least `write`. A read runs as the company's read-only role. A write or a
destructive statement is recorded as a pending request under the SHA-256 of its exact text and
runs only after `approve` is called for that hash, once, as the owner (`run_approved`).
"""

import hashlib
from typing import Any

import psycopg
from pglast import ast, parse_sql
from pglast.parser import ParseError
from pglast.visitors import Visitor

from safe_data_agent import security, snapshot

READ, WRITE, DESTRUCTIVE = "read", "write", "destructive"
_ORDER = {READ: 0, WRITE: 1, DESTRUCTIVE: 2}
MAX_ROWS = 100
NEEDS_APPROVAL = "needs_approval"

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


def classify(sql: str) -> str:
    """`read`, `write` or `destructive`; raises Refused for text that is not one statement."""
    try:
        stmts = parse_sql(sql)
    except ParseError as exc:
        raise Refused("unparseable", str(exc)) from exc
    if not stmts:
        raise Refused("unparseable", "no statement")
    if len(stmts) > 1:
        raise Refused("multiple_statements", f"{len(stmts)} statements")
    return _classify_node(stmts[0].stmt)


def install(owner_conn: psycopg.Connection) -> None:
    """Create schema sda and its approvals table; safe to run again; only the owner can use them."""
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
        owner_conn.execute("REVOKE ALL ON SCHEMA sda FROM PUBLIC")
        owner_conn.execute("REVOKE ALL ON ALL TABLES IN SCHEMA sda FROM PUBLIC")
        snapshot.install(owner_conn)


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
        _require_company_reader(reader_conn)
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
    digest = statement_hash(sql)
    with owner_conn.transaction():
        owner_conn.execute(
            "INSERT INTO sda.approvals (sha256, statement, kind) VALUES (%s, %s, %s) "
            "ON CONFLICT (sha256) WHERE used_at IS NULL DO NOTHING",
            (digest, sql, kind),
        )
    return {
        "status": NEEDS_APPROVAL,
        "kind": kind,
        "sha256": digest,
        "message": f"needs approval: {digest}",
    }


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
        row = owner_conn.execute(
            "SELECT id FROM sda.approvals WHERE sha256 = %s AND approved_at IS NOT NULL "
            "AND used_at IS NULL FOR UPDATE",
            (digest,),
        ).fetchone()
        if row is None:
            raise Refused("not_approved", digest)
        owner_conn.execute("UPDATE sda.approvals SET used_at = now() WHERE id = %s", (row[0],))
        before_write(owner_conn, sql)
        cur = owner_conn.execute(sql)  # type: ignore[call-overload]
        return max(cur.rowcount, 0)
