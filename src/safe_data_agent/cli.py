"""The `sda` command: start the local Postgres, load the data, approve and restore, serve MCP."""

import argparse
import os
import sys
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pglast
import psycopg
import snowflake.connector
import snowflake.connector.errors
from psycopg.conninfo import conninfo_to_dict

from safe_data_agent import guard, load, readiness, security, sfwrites, snapshot, warehouse
from safe_data_agent import pg as pglocal
from safe_data_agent.server import MODES, WAREHOUSES, make_server

DSN_HELP = "the Postgres DSN; defaults to the environment variable SDA_DSN"


class _DsnError(Exception):
    pass


def _dsn(args: argparse.Namespace) -> str:
    if args.dsn:
        try:
            held = "password" in conninfo_to_dict(args.dsn)
        except psycopg.ProgrammingError:
            held = True  # unreadable: it may hold a password, and the parse error may echo it
        if held:
            raise _DsnError(
                "--dsn holds a password or cannot be read: set SDA_DSN, or put the password "
                "in PGPASSWORD or ~/.pgpass"
            )
        return str(args.dsn)
    env = os.environ.get("SDA_DSN")
    if not env:
        raise _DsnError("no DSN: pass --dsn or set SDA_DSN")
    return env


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
    p.add_argument("--dsn", help=DSN_HELP)
    p.add_argument("--trips", type=Path, required=True)
    p.add_argument("--zones", type=Path, required=True)
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument(
        "--warehouse",
        choices=("postgres", "snowflake"),
        default="postgres",
        help="where the data goes; --dsn is the Postgres with the control tables either way",
    )

    p = sub.add_parser("readiness", help="score the database for an agent and store the report")
    p.add_argument("--dsn", help=DSN_HELP)
    p.add_argument("--warehouse", choices=("postgres", "snowflake"), default="postgres")

    p = sub.add_parser("control", help="install the control tables and guards on a Postgres")
    p.add_argument("--dsn", help=DSN_HELP)

    p = sub.add_parser("passwords", help="set each role's password from its environment variable")
    p.add_argument("--dsn", help=DSN_HELP)

    p = sub.add_parser("optimize", help="index and analyze the loaded data")
    p.add_argument("--dsn", help=DSN_HELP)

    p = sub.add_parser("pending", help="list pending requests")
    p.add_argument("--dsn", help=DSN_HELP)

    p = sub.add_parser("approve", help="approve the request with this hash")
    p.add_argument("sha256")
    p.add_argument("--dsn", help=DSN_HELP)
    p.add_argument("--by", required=True)

    p = sub.add_parser("run-approved", help="run an approved request")
    p.add_argument("sha256")
    p.add_argument("--dsn", help=DSN_HELP)
    p.add_argument("--warehouse", choices=("postgres", "snowflake"), default="postgres")

    p = sub.add_parser("snapshots", help="list snapshots")
    p.add_argument("--dsn", help=DSN_HELP)

    p = sub.add_parser("restore", help="restore a snapshot")
    p.add_argument("id", type=int)
    p.add_argument("--dsn", help=DSN_HELP)
    p.add_argument("--warehouse", choices=("postgres", "snowflake"), default="postgres")

    p = sub.add_parser("stop", help="cut every agent off from the database")
    p.add_argument("--dsn", help=DSN_HELP)
    p.add_argument("--by", required=True)
    p.add_argument("--reason", required=True)

    p = sub.add_parser("start", help="let the agents log in again")
    p.add_argument("--dsn", help=DSN_HELP)
    p.add_argument("--by", required=True)

    p = sub.add_parser("log", help="agent calls, approvals and runs in time order")
    p.add_argument("--dsn", help=DSN_HELP)
    p.add_argument("--company")
    p.add_argument("--since")
    p.add_argument("--limit", type=int, default=50)

    p = sub.add_parser("limits", help="show or set each company's calls and rows per hour")
    p.add_argument("--dsn", help=DSN_HELP)
    p.add_argument("--company")
    p.add_argument("--calls", type=int)
    p.add_argument("--rows", type=int)

    p = sub.add_parser("serve", help="serve MCP over stdio")
    p.add_argument("--mode", choices=MODES, required=True)
    p.add_argument("--company", required=True)
    p.add_argument("--dsn", help=DSN_HELP)
    p.add_argument("--warehouse", choices=WAREHOUSES, default="postgres")

    p = sub.add_parser("reconcile", help="compare Snowflake's query history with the log")
    p.add_argument("--warehouse", choices=("snowflake",), required=True)
    p.add_argument("--dsn", help=DSN_HELP)
    p.add_argument("--since", help="ISO time; default 24 hours ago")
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


def _control(args: argparse.Namespace) -> int:
    with psycopg.connect(_dsn(args), autocommit=True) as conn:
        guard.install(conn)
    print("control installed")
    return 0


def _load_snowflake(args: argparse.Namespace) -> int:
    config = warehouse.Config.from_env()
    sf = warehouse.connect(config, "owner")
    try:
        counts = warehouse.load(sf, args.trips, args.zones, args.manifest)
        warehouse.apply_security(sf, config)
    finally:
        sf.close()
    with psycopg.connect(_dsn(args), autocommit=True) as conn:
        guard.install(conn)
    for table, count in counts.items():
        print(f"{table}: {count}")
    return 0


def _readiness(args: argparse.Namespace) -> int:
    if args.warehouse == "snowflake":
        config = warehouse.Config.from_env()
        sf = warehouse.connect(config, "owner")
        try:
            results = readiness.score_snowflake(sf, config)
        finally:
            sf.close()
        with psycopg.connect(_dsn(args), autocommit=True) as conn:
            return _report(conn, "snowflake", results)
    with psycopg.connect(_dsn(args), autocommit=True) as conn:
        return _report(conn, "postgres", readiness.score(conn))


def _report(conn: psycopg.Connection, name: str, results: list[readiness.Result]) -> int:
    print(readiness.report(results))
    readiness.store(conn, name, results)
    return 0


def _load(args: argparse.Namespace) -> int:
    if args.warehouse == "snowflake":
        return _load_snowflake(args)
    with psycopg.connect(_dsn(args), autocommit=True) as conn:
        counts = load.load(conn, args.trips, args.zones, args.manifest)
        load.optimize(conn)
        security.apply(conn)
        guard.install(conn)
        security.set_passwords(conn)
        snapshot.install(conn)
    for table, count in counts.items():
        print(f"{table}: {count}")
    return 0


def _optimize(conn: psycopg.Connection) -> int:
    load.optimize(conn)
    security.apply(conn)
    print("optimized")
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
        "SELECT a.sha256, a.kind, a.approved_by, a.statement, "
        "(SELECT max(r.used_at) FROM sda.approvals r WHERE r.sha256 = a.sha256) "
        "FROM sda.approvals a WHERE a.used_at IS NULL ORDER BY a.id"
    ).fetchall()
    for sha, kind, by, statement, ran in rows:
        state = f"approved by {by}" if by else "pending"
        print(_safe(f"{sha}  {kind}  {state}"))
        lines = _show(statement)
        if ran is not None:
            lines.insert(1, f"  already ran: {ran.isoformat()}")
        for line in lines:
            print(_safe(line))
    return 0


def _log(conn: psycopg.Connection, args: argparse.Namespace) -> int:
    since = None
    if args.since is not None:
        try:
            since = datetime.fromisoformat(args.since)
        except ValueError:
            return _fail(f"--since is not an ISO time: {args.since!r}")
    if args.limit < 1:
        return _fail("--limit must be at least 1")
    n = args.limit
    entries: list[tuple[Any, int, int, str]] = []  # time, kind rank, id, line
    for at, rid, company, tool, outcome, rows, sha, text in conn.execute(
        "SELECT at, id, company, tool, outcome, rows, sha256, input FROM sda.audit "
        "WHERE (%(since)s::timestamptz IS NULL OR at >= %(since)s) "
        "AND (%(company)s::text IS NULL OR company = %(company)s) "
        "ORDER BY at DESC, id DESC LIMIT %(n)s",
        {"since": since, "company": args.company, "n": n},
    ).fetchall():
        line = f"{at.isoformat()}  {company}  {tool}  {outcome}"
        if rows is not None:
            line += f"  rows={rows}"
        if sha:
            line += f"  {sha[:12]}"
        entries.append((at, 0, rid, f"{line}  {text[:100]}"))
    for at, rid, sha, by in conn.execute(
        "SELECT approved_at, id, sha256, approved_by FROM sda.approvals "
        "WHERE approved_at IS NOT NULL "
        "AND (%(since)s::timestamptz IS NULL OR approved_at >= %(since)s) "
        "ORDER BY approved_at DESC, id DESC LIMIT %(n)s",
        {"since": since, "n": n},
    ).fetchall():
        entries.append((at, 1, rid, f"{at.isoformat()}  {by}  approved  {sha[:12]}"))
    for at, rid, sha in conn.execute(
        "SELECT used_at, id, sha256 FROM sda.approvals "
        "WHERE used_at IS NOT NULL AND (%(since)s::timestamptz IS NULL OR used_at >= %(since)s) "
        "ORDER BY used_at DESC, id DESC LIMIT %(n)s",
        {"since": since, "n": n},
    ).fetchall():
        entries.append((at, 2, rid, f"{at.isoformat()}  -  ran  {sha[:12]}"))
    entries.sort(key=lambda e: e[:3], reverse=True)
    for entry in reversed(entries[:n]):
        print(_safe(entry[3]))
    return 0


def _limits(conn: psycopg.Connection, args: argparse.Namespace) -> int:
    given = args.calls is not None or args.rows is not None
    if args.company is None and given:
        return _fail("--calls and --rows need --company")
    if args.company is not None:
        if args.company not in security.COMPANIES:
            return _fail(
                f"unknown company {args.company!r}: expected one of {sorted(security.COMPANIES)}"
            )
        if not given:
            return _fail("--company needs --calls, --rows or both")
        for name, value in (("--calls", args.calls), ("--rows", args.rows)):
            if value is not None and value < 1:
                return _fail(f"{name} must be at least 1")
        now = conn.execute(
            "SELECT calls_per_hour, rows_per_hour FROM sda.limits WHERE company = %s",
            (args.company,),
        ).fetchone() or (guard.DEFAULT_CALLS_PER_HOUR, guard.DEFAULT_ROWS_PER_HOUR)
        calls = now[0] if args.calls is None else args.calls
        rows = now[1] if args.rows is None else args.rows
        conn.execute(
            "INSERT INTO sda.limits (company, calls_per_hour, rows_per_hour) VALUES (%s, %s, %s) "
            "ON CONFLICT (company) DO UPDATE SET calls_per_hour = excluded.calls_per_hour, "
            "rows_per_hour = excluded.rows_per_hour",
            (args.company, calls, rows),
        )
    stored = {
        c: (a, r)
        for c, a, r in conn.execute(
            "SELECT company, calls_per_hour, rows_per_hour FROM sda.limits"
        ).fetchall()
    }
    for company in sorted(security.COMPANIES):
        if company in stored:
            calls, rows = stored[company]
            mark = ""
        else:
            calls, rows = guard.DEFAULT_CALLS_PER_HOUR, guard.DEFAULT_ROWS_PER_HOUR
            mark = "  default"
        print(f"{company}  calls_per_hour={calls}  rows_per_hour={rows}{mark}")
    return 0


def _run_approved_snowflake(conn: psycopg.Connection, sha256: str) -> int:
    row = conn.execute(
        "SELECT statement FROM sda.approvals WHERE sha256 = %s AND approved_at IS NOT NULL "
        "AND used_at IS NULL",
        (sha256,),
    ).fetchone()
    if row is None:
        return _fail(f"no approved, unused request with hash {sha256}")
    sf = warehouse.connect(warehouse.Config.from_env(), "owner")
    try:
        print(f"rows: {sfwrites.run_approved(sf, conn, row[0])}")
    finally:
        sf.close()
    return 0


def _restore_snowflake(conn: psycopg.Connection, snapshot_id: int) -> int:
    config = warehouse.Config.from_env()
    sf = warehouse.connect(config, "owner")
    try:
        print(f"restored {sfwrites.restore(sf, conn, snapshot_id, config)} rows")
    finally:
        sf.close()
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
        "SELECT id, sha256, source_table, snapshot_table, row_count, taken_at, warehouse "
        "FROM sda.snapshots ORDER BY id"
    ).fetchall()
    for sid, sha, source, copy, count, taken, where in rows:
        print(f"{sid}  {source}  {count} rows  {copy}  {taken}  {sha}  {where}")
    return 0


def _serve(args: argparse.Namespace) -> int:
    if args.warehouse == "snowflake" and args.mode == "baseline":
        return _fail("baseline mode runs on Postgres only: use --warehouse postgres")
    try:
        if args.mode == "safe":
            security.role_for(args.company)  # an unknown company is named before the DSN is read
        dsn = _dsn(args)
        if args.mode == "safe":
            dsn = security.server_dsn(dsn)  # the safe server logs in as sda_server
        server = make_server(args.mode, args.company, dsn, args.warehouse)
    except (security.SecurityError, ValueError) as exc:
        return _fail(str(exc))
    server.run("stdio")
    return 0


def _reconcile(args: argparse.Namespace) -> int:
    if args.since is None:
        since = datetime.now(UTC) - timedelta(hours=24)
    else:
        try:
            since = datetime.fromisoformat(args.since)
        except ValueError:
            return _fail(f"--since is not an ISO time: {args.since!r}")
        if since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
    with psycopg.connect(_dsn(args), autocommit=True) as conn:
        cursor = conn.execute(
            "SELECT id, query_id, call_tag FROM sda.audit WHERE at >= %s ORDER BY id", (since,)
        )
        audit = [{"id": i, "query_id": q, "call_tag": t} for i, q, t in cursor.fetchall()]
    result = warehouse.reconcile(warehouse.fetch_history(since), audit)
    print(f"matched: {result['matched']}")
    for h in result["not_logged"]:
        tag = h.get("QUERY_TAG") or ""
        line = f"not logged: {h['QUERY_ID']} {h['USER_NAME']} {h['QUERY_TYPE']} {tag}"
        print(_safe(line.rstrip()))
    for a in result["not_in_history"]:
        print(_safe(f"not in history: {a['id']} {a['query_id']}"))
    return 1 if result["not_logged"] or result["not_in_history"] else 0


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    try:
        if args.command == "db":
            return _db(args)
        if args.command != "serve":  # _serve reads the DSN itself, after the company check
            _dsn(args)
        if args.command == "load":
            return _load(args)
        if args.command == "control":
            return _control(args)
        if args.command == "readiness":
            return _readiness(args)
        if args.command == "serve":
            return _serve(args)
        if args.command == "reconcile":
            return _reconcile(args)
        with psycopg.connect(_dsn(args), autocommit=True) as conn:
            if args.command == "pending":
                return _pending(conn)
            if args.command == "approve":
                guard.approve(conn, args.sha256, args.by)
                print(f"approved {args.sha256} by {args.by}")
                return 0
            if args.command == "run-approved":
                if args.warehouse == "snowflake":
                    return _run_approved_snowflake(conn, args.sha256)
                return _run_approved(conn, args.sha256)
            if args.command == "stop":
                print(f"stopped: {guard.stop(conn, args.by, args.reason)} sessions ended")
                return 0
            if args.command == "start":
                guard.start(conn, args.by)
                print("started")
                return 0
            if args.command == "log":
                return _log(conn, args)
            if args.command == "limits":
                return _limits(conn, args)
            if args.command == "optimize":
                return _optimize(conn)
            if args.command == "passwords":
                done = security.set_passwords(conn)
                for role in security.PASSWORD_VARS:
                    print(f"password {'set' if role in done else 'unchanged'}: {role}")
                return 0
            if args.command == "snapshots":
                return _snapshots(conn)
            if args.warehouse == "snowflake":
                return _restore_snowflake(conn, args.id)
            print(f"restored {snapshot.restore(conn, args.id)} rows")
            return 0
    except _DsnError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (
        guard.Refused,
        snapshot.RestoreRefused,
        load.LoadError,
        warehouse.WarehouseError,
        snowflake.connector.errors.Error,
        psycopg.Error,
    ) as exc:
        return _fail(str(exc))
