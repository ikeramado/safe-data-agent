"""Approved statements on Snowflake: a zero-copy clone first, then the statement, and a restore.

`run_approved` mirrors `guard.run_approved` on Postgres. Snowflake has no transaction that spans
its DDL and the Postgres approval, so one Postgres transaction on the control connection is held
open across the Snowflake steps, in this order: lock the approval, set its `used_at`, clone each
table of TLC the statement changes and insert its `sda.snapshots` row, run the statement,
rebuild the daily table, commit. Any exception rolls the Postgres part back: the approval stays
unused and no snapshot row remains. A clone already made in Snowflake stays there unrecorded; it
is a harmless copy that costs storage only for changed data. Nothing here deletes a clone.

`restore` truncates the table and refills it from the clone, never `CREATE OR REPLACE`, which
drops the table's row access policy. A table that is gone is cloned back, and its grants and
policy are applied again, since a clone carries no grants.
"""

import re
from typing import Any

import psycopg
import sqlglot
from sqlglot import exp

from safe_data_agent import guard, snapshot, warehouse
from safe_data_agent.guard import Refused

SCHEMA = "TLC"
SNAPSHOT_SCHEMA = "SDA_SNAPSHOTS"
OWN_DATABASE = "SDA"
NAME_TRIES = 1000  # clone numbers tried per table; then the statement is refused
_NAME = re.compile(r"^[A-Z_][A-Z0-9_$]*$")
_SESSION = re.compile(r"^\s*(use|set|unset|alter\s+session)\b", re.IGNORECASE)
_COUNTED = (exp.Insert, exp.Update, exp.Delete, exp.Merge)


def _statement(sql: str) -> Any:
    guard.check_visible(sql)
    if _SESSION.match(sql):
        raise Refused("session_change", "session statements never run on the owner connection")
    try:
        statements = [s for s in sqlglot.parse(sql, read="snowflake") if s is not None]
    except Exception as exc:  # sqlglot raises ParseError, TokenError and, rarely, others
        raise Refused("unparseable", str(exc)) from exc
    if len(statements) != 1:
        raise Refused("multiple_statements", f"{len(statements)} statements")
    root = statements[0]
    if isinstance(root, (exp.Use, exp.Set)) or (
        isinstance(root, exp.Alter) and str(root.args.get("kind")).upper() == "SESSION"
    ):
        raise Refused("session_change", "session statements never run on the owner connection")
    return root


def _column_action(action: Any) -> bool:
    """True for ALTER TABLE actions that add, drop or alter a column and nothing else."""
    if isinstance(action, (exp.ColumnDef, exp.AlterColumn)):
        return True
    return isinstance(action, exp.Drop) and str(action.args.get("kind")).upper() == "COLUMN"


def _target(root: Any) -> list[Any]:
    """The table nodes a statement changes; empty for any other kind of statement."""
    if isinstance(root, (exp.Insert, exp.Update, exp.Delete, exp.Merge)):
        nodes = [root.this]
    elif isinstance(root, exp.TruncateTable):
        nodes = list(root.expressions)
    elif isinstance(root, exp.Drop) and str(root.args.get("kind")).upper() == "TABLE":
        nodes = list(root.args.get("tables") or [])
    elif isinstance(root, exp.Alter) and str(root.args.get("kind")).upper() == "TABLE":
        # Only column changes: any policy, RENAME, SWAP or TAG action could remove row security
        # or move the table out of TLC, so such a statement counts as changing no table.
        actions = root.args.get("actions") or []
        if not actions or not all(_column_action(a) for a in actions):
            return []
        nodes = [root.this]
    elif isinstance(root, exp.Create) and str(root.args.get("kind")).upper() == "TABLE":
        # CREATE OR REPLACE drops the table's row access policy, so it counts as changing no table.
        if root.args.get("replace"):
            return []
        nodes = [root.this]
    else:
        return []
    return [n.this if isinstance(n, exp.Schema) else n for n in nodes]


def _named(table: Any) -> str:
    """`SCHEMA.NAME` upper case (`DB.SCHEMA.NAME` with a database); `TLC` when unqualified."""
    if not isinstance(table, exp.Table) or not isinstance(table.this, exp.Identifier):
        raise Refused("not_a_tlc_table", "the statement does not name a table")
    parts = [table.catalog, table.db or SCHEMA, table.name]
    if not table.catalog:
        parts = parts[1:]
    for part in table.parts:
        if isinstance(part, exp.Identifier) and part.args.get("quoted"):
            raise Refused("not_a_tlc_table", f"quoted name {part.name}")
    return ".".join(p.upper() for p in parts)


def tables_touched(sql: str) -> list[str]:
    """The tables a statement changes, as `TLC.<NAME>` (another schema or database as written)."""
    names: list[str] = []
    for table in _target(_statement(sql)):
        name = _named(table)
        if name not in names:
            names.append(name)
    return names


def _if_exists(root: Any) -> bool:
    return bool(root.args.get("exists")) and not isinstance(root, exp.Create)


def _tlc_names(sql: str) -> tuple[Any, list[str]]:
    root = _statement(sql)
    names = tables_touched(sql)
    if not names:
        raise Refused("not_a_tlc_table", "the statement changes no table of TLC")
    for name in names:
        schema, _, plain = name.partition(".")
        if schema != SCHEMA or not _NAME.match(plain):
            raise Refused("not_a_tlc_table", name)
    return root, [n.partition(".")[2] for n in names]


def _exists(conn: Any, schema: str, name: str) -> bool:
    return bool(
        warehouse._one(
            conn,
            "SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
            (schema, name),
        )
    )


def _columns(conn: Any, schema: str, name: str) -> list[str]:
    cur = warehouse._run(
        conn,
        "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
        (schema, name),
    )
    return [str(r[0]) for r in cur.fetchall()]


def _clone(owner_conn: Any, control_conn: psycopg.Connection, name: str, digest: str) -> None:
    warehouse._run(owner_conn, f"CREATE SCHEMA IF NOT EXISTS {SNAPSHOT_SCHEMA}")
    for n in range(1, NAME_TRIES + 1):
        copy = f"{name}_{digest[: snapshot.HASH_CHARS].upper()}_{n}"
        if not _exists(owner_conn, SNAPSHOT_SCHEMA, copy):
            break
    else:
        raise Refused("no_clone_name", f"no free clone name for {name} after {NAME_TRIES} tries")
    warehouse._run(owner_conn, f"CREATE TABLE {SNAPSHOT_SCHEMA}.{copy} CLONE {SCHEMA}.{name}")
    count = warehouse._one(owner_conn, f"SELECT COUNT(*) FROM {SNAPSHOT_SCHEMA}.{copy}")
    control_conn.execute(
        "INSERT INTO sda.snapshots (sha256, source_table, snapshot_table, row_count, warehouse) "
        "VALUES (%s, %s, %s, %s, 'snowflake')",
        (digest, f"{SCHEMA}.{name}", copy, count),
    )


def _rebuild_daily(owner_conn: Any) -> None:
    # Not when TRIPS is gone (a dropped table): the daily table is rebuilt by the restore.
    if warehouse.daily_exists(owner_conn) and _exists(owner_conn, SCHEMA, "TRIPS"):
        warehouse.refresh_daily(owner_conn)


def run_approved(owner_conn: Any, control_conn: psycopg.Connection, sql: str) -> int:
    """Run an approved, unused statement once as the owner, after cloning the tables it changes.

    Returns the rows changed for INSERT, UPDATE, DELETE and MERGE, and 0 for any other statement.
    """
    guard._require_autocommit(control_conn)
    root, names = _tlc_names(sql)
    digest = guard.statement_hash(sql)
    with control_conn.transaction():
        approval_id = guard.lock_approval(control_conn, digest)
        control_conn.execute(
            "UPDATE sda.approvals SET used_at = now() WHERE id = %s", (approval_id,)
        )
        for name in names:
            if _exists(owner_conn, SCHEMA, name):
                _clone(owner_conn, control_conn, name, digest)
            elif not _if_exists(root) and not isinstance(root, exp.Create):
                raise Refused("no_such_table", f"{SCHEMA}.{name} does not exist")
        cur = warehouse._run(owner_conn, sql)
        count = max(cur.rowcount or 0, 0) if isinstance(root, _COUNTED) else 0
        _rebuild_daily(owner_conn)
        return count


def restore(
    owner_conn: Any, control_conn: psycopg.Connection, snapshot_id: int, config: warehouse.Config
) -> int:
    """Put a snapshot's rows back into its table; returns the restored row count.

    The `TRUNCATE` and the `INSERT` are two Snowflake statements with no transaction around them.
    If the `INSERT` fails after the `TRUNCATE`, the table is left empty and the clone is intact:
    run the restore again.
    """
    row = control_conn.execute(
        "SELECT source_table, snapshot_table, warehouse FROM sda.snapshots WHERE id = %s",
        (snapshot_id,),
    ).fetchone()
    if row is None:
        raise snapshot.RestoreRefused(f"no snapshot {snapshot_id}")
    table, copy, where = row
    if where != "snowflake":
        raise snapshot.RestoreRefused(f"snapshot {snapshot_id} is a {where} snapshot")
    schema, name = table.split(".", 1)
    if schema != SCHEMA or not _NAME.match(name) or not _NAME.match(copy.upper()):
        raise snapshot.RestoreRefused(f"snapshot {snapshot_id} names {table}, not a table of TLC")
    clone = f"{SNAPSHOT_SCHEMA}.{copy}"
    if _exists(owner_conn, schema, name):
        old = _columns(owner_conn, SNAPSHOT_SCHEMA, copy)
        now = _columns(owner_conn, schema, name)
        new = [c for c in now if c not in old]
        if new:
            raise snapshot.RestoreRefused(
                f"{table} has new columns since snapshot {snapshot_id}: {', '.join(new)}"
            )
        gone = [c for c in old if c not in now]
        if gone:
            raise snapshot.RestoreRefused(
                f"{table} lost columns since snapshot {snapshot_id}: {', '.join(gone)}"
            )
        cols = ", ".join(old)
        warehouse._run(owner_conn, f"TRUNCATE TABLE {table}")
        cur = warehouse._run(owner_conn, f"INSERT INTO {table} ({cols}) SELECT {cols} FROM {clone}")
        count = cur.rowcount
        if count is None or count < 0:
            count = warehouse._one(owner_conn, f"SELECT COUNT(*) FROM {table}")
    else:
        warehouse._run(owner_conn, f"CREATE TABLE {table} CLONE {clone}")
        warehouse.apply_security(owner_conn, config)
        count = warehouse._one(owner_conn, f"SELECT COUNT(*) FROM {table}")
    _rebuild_daily(owner_conn)
    return int(count)
