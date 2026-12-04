"""The `sda` command: start the local Postgres, load the data, approve and restore, serve MCP."""

import argparse
import sys
import unicodedata
from pathlib import Path

import pglast
import psycopg

from safe_data_agent import guard, load, security, snapshot
from safe_data_agent import pg as pglocal
from safe_data_agent.server import MODES, make_server


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sda")
    sub = parser.add_subparsers(dest="command", required=True)

    db = sub.add_parser("db", help="the local Postgres")
    db_sub = db.add_subparsers(dest="action", required=True)
    start = db_sub.add_parser("start", help="start it and print its DSN")
    start.add_argument("--data", type=Path, required=True)
    start.add_argument("--port", type=int)
    stop = db_sub.add_parser("stop", help="stop it")
    stop.add_argument("--data", type=Path, required=True)

    p = sub.add_parser("load", help="load the TLC files, then secure, guard and snapshot")
    p.add_argument("--dsn", required=True)
    p.add_argument("--trips", type=Path, required=True)
    p.add_argument("--zones", type=Path, required=True)
    p.add_argument("--manifest", type=Path, required=True)

    p = sub.add_parser("pending", help="list pending requests")
    p.add_argument("--dsn", required=True)

    p = sub.add_parser("approve", help="approve the request with this hash")
    p.add_argument("sha256")
    p.add_argument("--dsn", required=True)
    p.add_argument("--by", required=True)

    p = sub.add_parser("run-approved", help="run an approved request")
    p.add_argument("sha256")
    p.add_argument("--dsn", required=True)

    p = sub.add_parser("snapshots", help="list snapshots")
    p.add_argument("--dsn", required=True)

    p = sub.add_parser("restore", help="restore a snapshot")
    p.add_argument("id", type=int)
    p.add_argument("--dsn", required=True)

    p = sub.add_parser("serve", help="serve MCP over stdio")
    p.add_argument("--mode", choices=MODES, required=True)
    p.add_argument("--company", required=True)
    p.add_argument("--dsn", required=True)
    return parser


def _fail(message: str) -> int:
    print(f"sda: {message}", file=sys.stderr)
    return 1


def _db(args: argparse.Namespace) -> int:
    if args.action == "start":
        print(pglocal.start(args.data.resolve(), args.port).uri)
    else:
        pglocal.stop(pglocal.Server(args.data.resolve(), 0))
    return 0


def _load(args: argparse.Namespace) -> int:
    with psycopg.connect(args.dsn, autocommit=True) as conn:
        counts = load.load(conn, args.trips, args.zones, args.manifest)
        security.apply(conn)
        guard.install(conn)
        snapshot.install(conn)
    for table, count in counts.items():
        print(f"{table}: {count}")
    return 0


def _safe(text: str) -> str:
    """One printable line: each control or format character, newline too, as a Python escape."""
    return "".join(
        char.encode("unicode_escape").decode()
        if unicodedata.category(char) in ("Cc", "Cf")
        else char
        for char in text
    )


def _show(statement: str) -> list[str]:
    try:
        tables = snapshot.tables_touched(statement)
        changes = ", ".join(tables) if tables else "no table named in the text"
    except Exception as exc:  # any failure is shown, and the list goes on
        changes = f"cannot be listed: {exc}"
    try:
        body = pglast.prettify(statement)
    except Exception:
        body = statement  # not parseable: shown as stored
    return [f"  changes: {changes}", *(f"    {line}" for line in body.split("\n"))]


def _pending(conn: psycopg.Connection) -> int:
    rows = conn.execute(
        "SELECT sha256, kind, approved_by, statement FROM sda.approvals "
        "WHERE used_at IS NULL ORDER BY id"
    ).fetchall()
    for sha, kind, by, statement in rows:
        state = f"approved by {by}" if by else "pending"
        print(_safe(f"{sha}  {kind}  {state}"))
        for line in _show(statement):
            print(_safe(line))
    return 0


def _run_approved(conn: psycopg.Connection, sha256: str) -> int:
    row = conn.execute(
        "SELECT statement FROM sda.approvals WHERE sha256 = %s AND approved_at IS NOT NULL "
        "AND used_at IS NULL",
        (sha256,),
    ).fetchone()
    if row is None:
        return _fail(f"no approved, unused request with hash {sha256}")
    print(f"rows: {guard.run_approved(conn, row[0])}")
    return 0


def _snapshots(conn: psycopg.Connection) -> int:
    rows = conn.execute(
        "SELECT id, sha256, source_table, snapshot_table, row_count, taken_at "
        "FROM sda.snapshots ORDER BY id"
    ).fetchall()
    for sid, sha, source, copy, count, taken in rows:
        print(f"{sid}  {source}  {count} rows  {copy}  {taken}  {sha}")
    return 0


def _serve(args: argparse.Namespace) -> int:
    try:
        server = make_server(args.mode, args.company, args.dsn)
    except security.SecurityError as exc:
        return _fail(str(exc))
    server.run("stdio")
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    try:
        if args.command == "db":
            return _db(args)
        if args.command == "load":
            return _load(args)
        if args.command == "serve":
            return _serve(args)
        with psycopg.connect(args.dsn, autocommit=True) as conn:
            if args.command == "pending":
                return _pending(conn)
            if args.command == "approve":
                guard.approve(conn, args.sha256, args.by)
                print(f"approved {args.sha256} by {args.by}")
                return 0
            if args.command == "run-approved":
                return _run_approved(conn, args.sha256)
            if args.command == "snapshots":
                return _snapshots(conn)
            print(f"restored {snapshot.restore(conn, args.id)} rows")
            return 0
    except (guard.Refused, snapshot.RestoreRefused, load.LoadError, psycopg.Error) as exc:
        return _fail(str(exc))
