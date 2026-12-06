"""The change log: every safe-tool call leaves a row, no result without it, `sda log` reads it."""

import asyncio
import json
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from mcp import Client
from psycopg.conninfo import make_conninfo

from safe_data_agent import cli, guard, security
from safe_data_agent import pg as pglocal
from safe_data_agent.server import make_server

WITHHELD = {
    "status": "error",
    "detail": "The call could not be recorded, so its result is withheld.",
}
SHA_A = "a" * 64
SHA_B = "b" * 64


@pytest.fixture
def owner(tlc_db: psycopg.Connection) -> Iterator[psycopg.Connection]:
    security.apply(tlc_db)
    guard.install(tlc_db)
    yield tlc_db


@pytest.fixture
def dsn(pg_server: pglocal.Server, owner: psycopg.Connection) -> str:
    return pg_server.uri_for(owner.info.dbname)


def _call(server: Any, tool: str, arguments: dict[str, Any]) -> Any:
    async def go() -> Any:
        async with Client(server) as client:
            result = await client.call_tool(tool, arguments)
            return json.loads(result.content[0].text)  # type: ignore[union-attr]

    return asyncio.run(go())


def _audit(conn: psycopg.Connection) -> list[tuple]:
    return conn.execute(
        "SELECT company, tool, input, outcome, rows, sha256 FROM sda.audit ORDER BY id"
    ).fetchall()


def test_audit_table_and_grants(owner: psycopg.Connection, dsn: str) -> None:
    cols = owner.execute(
        "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
        "WHERE table_schema = 'sda' AND table_name = 'audit' ORDER BY ordinal_position"
    ).fetchall()
    assert cols == [
        ("id", "bigint", "NO"),
        ("at", "timestamp with time zone", "NO"),
        ("company", "text", "NO"),
        ("tool", "text", "NO"),
        ("input", "text", "NO"),
        ("outcome", "text", "NO"),
        ("rows", "bigint", "YES"),
        ("sha256", "text", "YES"),
        ("detail", "text", "YES"),
        ("query_id", "text", "YES"),
        ("call_tag", "text", "YES"),
    ]
    guard.install(owner)  # again: nothing breaks
    for who in [security.SERVER_ROLE, *(security.role_for(c) for c in security.COMPANIES)]:
        for priv in ("SELECT", "UPDATE", "DELETE", "TRUNCATE"):
            ok = owner.execute(
                "SELECT has_table_privilege(%s, 'sda.audit', %s)", (who, priv)
            ).fetchone()[0]
            assert not ok, (who, priv)
    # the server's login may read exactly the columns that count calls and rows
    readable = owner.execute(
        "SELECT a.attname FROM pg_attribute a WHERE a.attrelid = 'sda.audit'::regclass "
        "AND a.attnum > 0 AND NOT a.attisdropped "
        "AND has_column_privilege(%s, a.attrelid, a.attnum, 'SELECT') ORDER BY a.attname",
        (security.SERVER_ROLE,),
    ).fetchall()
    assert readable == [("at",), ("company",), ("rows",), ("tool",)]
    for company in security.COMPANIES:
        role = security.role_for(company)
        assert not owner.execute(
            "SELECT bool_or(has_column_privilege(%s, a.attrelid, a.attnum, 'SELECT')) "
            "FROM pg_attribute a WHERE a.attrelid = 'sda.audit'::regclass AND a.attnum > 0 "
            "AND NOT a.attisdropped",
            (role,),
        ).fetchone()[0]
    # and the real attempts, as the logins themselves
    server = security.server_dsn(dsn)
    for login in [server, *(security.dsn_for(server, c) for c in security.COMPANIES)]:
        for statement in (
            "SELECT * FROM sda.audit",
            "SELECT input FROM sda.audit",
            "SELECT outcome, detail, sha256 FROM sda.audit",
            "UPDATE sda.audit SET outcome = 'ok'",
            "DELETE FROM sda.audit",
        ):
            with psycopg.connect(login, autocommit=True) as conn:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(statement)  # type: ignore[call-overload]
    with psycopg.connect(server, autocommit=True) as conn:
        for column in ("id", "at"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(  # type: ignore[call-overload]
                    f"INSERT INTO sda.audit (company, tool, input, outcome, {column}) "
                    f"VALUES ('uber', 't', 'i', 'ok', {'7' if column == 'id' else 'now()'})"
                )
        conn.execute(
            "INSERT INTO sda.audit (company, tool, input, outcome) VALUES ('uber', 't', 'i', 'ok')"
        )  # the granted columns work
    assert owner.execute("SELECT count(*) FROM sda.audit").fetchone() == (1,)


def test_every_tool_call_writes_one_row(owner: psycopg.Connection, dsn: str) -> None:
    server = make_server("safe", "uber", security.server_dsn(dsn))
    assert _audit(owner) == []
    listed = _call(server, "list_metrics", {})
    name = listed[0]["name"]
    read = _call(server, "run_sql", {"sql": "SELECT hvfhs_license_num FROM tlc.trips"})
    assert read["status"] == "ok"
    assert read["total"] > 0
    metric = _call(server, "query_metric", {"metrics": [name]})
    assert metric["status"] == "ok"
    sql = "DELETE FROM tlc.trips WHERE hvfhs_license_num = 'HV0003'"
    pending = _call(server, "run_sql", {"sql": sql})
    assert pending["status"] == "needs_approval"
    refused = _call(server, "run_sql", {"sql": "SELECT 1; SELECT 2"})
    assert refused["status"] == "refused"
    assert "total" in _call(server, "readiness", {})
    bad = _call(server, "query_metric", {"metrics": ["nope"], "group_by": ["x"]})
    assert bad["status"] == "error"

    rows = _audit(owner)
    assert rows == [
        ("uber", "list_metrics", "{}", "ok", None, None),
        (
            "uber",
            "run_sql",
            json.dumps({"sql": "SELECT hvfhs_license_num FROM tlc.trips"}),
            "ok",
            read["total"],
            None,
        ),
        (
            "uber",
            "query_metric",
            json.dumps(
                {"date_from": None, "date_to": None, "group_by": None, "metrics": [name]},
            ),
            "ok",
            len(metric["rows"]),
            None,
        ),
        ("uber", "run_sql", json.dumps({"sql": sql}), "needs_approval", None, pending["sha256"]),
        ("uber", "run_sql", json.dumps({"sql": "SELECT 1; SELECT 2"}), "refused", None, None),
        ("uber", "readiness", "{}", "ok", None, None),
        (
            "uber",
            "query_metric",
            json.dumps(
                {"date_from": None, "date_to": None, "group_by": ["x"], "metrics": ["nope"]},
            ),
            "error",
            None,
            None,
        ),
    ]


def test_a_call_the_library_refuses_writes_no_row(owner: psycopg.Connection, dsn: str) -> None:
    server = make_server("safe", "uber", security.server_dsn(dsn))

    async def go() -> None:
        async with Client(server) as client:
            try:
                await client.call_tool("run_sql", {"wrong": 1})
            except Exception:  # the library's argument check answers an error
                pass

    asyncio.run(go())
    assert _audit(owner) == []


def test_no_result_without_a_record(owner: psycopg.Connection, dsn: str) -> None:
    server = make_server("safe", "uber", security.server_dsn(dsn))
    ok = _call(server, "run_sql", {"sql": "SELECT hvfhs_license_num FROM tlc.trips"})
    assert ok["status"] == "ok" and ok["rows"]
    assert len(_audit(owner)) == 1
    owner.execute(
        "REVOKE INSERT (company, tool, input, outcome, rows, sha256, detail) "
        "ON sda.audit FROM sda_server"
    )
    for tool, args in [
        ("list_metrics", {}),
        ("run_sql", {"sql": "SELECT hvfhs_license_num FROM tlc.trips"}),
        ("query_metric", {"metrics": ["trips"]}),
        ("readiness", {}),
        ("run_sql", {"sql": "DELETE FROM tlc.trips WHERE false"}),
    ]:
        assert _call(server, tool, args) == WITHHELD, tool
    assert len(_audit(owner)) == 1  # nothing new


def _run_statement(owner: psycopg.Connection, sql: str) -> str:
    digest = guard.statement_hash(sql)
    guard.approve(owner, digest, "ana")
    guard.run_approved(owner, sql)
    return digest


def test_a_statement_that_already_ran_is_flagged(
    owner: psycopg.Connection, dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    server = make_server("safe", "uber", security.server_dsn(dsn))
    sql = "DELETE FROM tlc.trips WHERE hvfhs_license_num = 'HV0005'"
    first = _call(server, "run_sql", {"sql": sql})
    assert "already_ran_at" not in first
    assert "already ran" not in first["message"]
    capsys.readouterr()
    assert cli.main(["pending", "--dsn", dsn]) == 0
    assert "already ran" not in capsys.readouterr().out

    digest = _run_statement(owner, sql)
    assert digest == first["sha256"]
    ran_at = owner.execute(
        "SELECT used_at FROM sda.approvals WHERE sha256 = %s", (digest,)
    ).fetchone()[0]

    again = _call(server, "run_sql", {"sql": sql})
    assert again["status"] == "needs_approval"
    assert again["already_ran_at"] == ran_at.isoformat()
    assert again["message"] == (
        f"needs approval: {digest}; this exact statement already ran at {ran_at.isoformat()}"
    )
    other = _call(server, "run_sql", {"sql": sql + " AND false"})
    assert "already_ran_at" not in other

    capsys.readouterr()
    assert cli.main(["pending", "--dsn", dsn]) == 0
    out = capsys.readouterr().out.split("\n")
    at = out.index(f"{digest}  write  pending")
    assert out[at + 1].startswith("  changes:")
    assert out[at + 2] == f"  already ran: {ran_at.isoformat()}"
    other_at = [i for i, line in enumerate(out) if line.endswith("  write  pending")]
    assert len(other_at) == 2
    unflagged = next(i for i in other_at if i != at)
    assert "already ran" not in out[unflagged + 2]


def _seed_log(owner: psycopg.Connection) -> None:
    for at, company, tool, outcome, rows, sha, text in [
        ("10:00", "uber", "run_sql", "ok", 3, None, "x" * 150),
        ("12:00", "lyft", "query_metric", "error", None, None, "{}"),
        ("14:00", "uber", "run_sql", "needs_approval", None, SHA_B, "a\x1bb\nc"),
    ]:
        owner.execute(
            "INSERT INTO sda.audit (at, company, tool, input, outcome, rows, sha256) "
            "VALUES (%s::timestamptz, %s, %s, %s, %s, %s, %s)",
            (f"2026-01-01 {at}+00", company, tool, text, outcome, rows, sha),
        )
    owner.execute(
        "INSERT INTO sda.approvals (sha256, statement, kind, approved_by, approved_at, used_at) "
        "VALUES (%s, 'DELETE FROM tlc.trips WHERE false', 'write', 'ana', "
        "'2026-01-01 11:00+00', '2026-01-01 13:00+00')",
        (SHA_A,),
    )


def _times(owner: psycopg.Connection) -> dict[str, str]:
    out = {}
    for hour in ("10", "11", "12", "13", "14"):
        out[hour] = (
            owner.execute("SELECT %s::timestamptz", (f"2026-01-01 {hour}:00+00",))
            .fetchone()[0]
            .isoformat()
        )
    return out


def _log(dsn: str, capsys: pytest.CaptureFixture[str], *extra: str) -> list[str]:
    capsys.readouterr()
    assert cli.main(["log", "--dsn", dsn, *extra]) == 0
    return capsys.readouterr().out.splitlines()


def test_log_merges_the_three_kinds_in_time_order(
    owner: psycopg.Connection, dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_log(owner)
    t = _times(owner)
    lines = _log(dsn, capsys)
    assert lines == [
        f"{t['10']}  uber  run_sql  ok  rows=3  {'x' * 100}",
        f"{t['11']}  ana  approved  {SHA_A[:12]}",
        f"{t['12']}  lyft  query_metric  error  {{}}",
        f"{t['13']}  -  ran  {SHA_A[:12]}",
        f"{t['14']}  uber  run_sql  needs_approval  {SHA_B[:12]}  a\\x1bb\\nc",
    ]
    assert not any("\x1b" in line for line in lines)

    # the limit keeps the newest and prints them oldest first
    assert _log(dsn, capsys, "--limit", "2") == lines[3:]
    assert _log(dsn, capsys, "--limit", "1") == lines[4:]

    # --since is inclusive and applies to all three kinds
    assert _log(dsn, capsys, "--since", "2026-01-01T11:00:00+00:00") == lines[1:]
    assert _log(dsn, capsys, "--since", "2026-01-01T13:00:01+00:00") == lines[4:]

    # --company keeps approvals and runs in
    assert _log(dsn, capsys, "--company", "lyft") == lines[1:4]
    assert _log(dsn, capsys, "--company", "uber") == [lines[0], lines[1], lines[3], lines[4]]


def test_log_failures_answer_one(owner: psycopg.Connection, dsn: str) -> None:
    assert cli.main(["log", "--dsn", dsn, "--since", "last week"]) == 1
    assert cli.main(["log", "--dsn", dsn, "--limit", "0"]) == 1
    bad = make_conninfo(dsn, dbname="no_such_database_here")
    assert cli.main(["log", "--dsn", bad]) == 1


def test_log_shows_what_the_server_wrote(
    owner: psycopg.Connection, dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    server = make_server("safe", "uber", security.server_dsn(dsn))
    _call(server, "run_sql", {"sql": "SELECT hvfhs_license_num FROM tlc.trips"})
    lines = _log(dsn, capsys, "--company", "uber")
    assert len(lines) == 1
    assert "  uber  run_sql  ok  rows=" in lines[0]
    assert "SELECT hvfhs_license_num" in lines[0]


def test_a_call_that_raises_is_recorded_as_an_error(owner: psycopg.Connection, dsn: str) -> None:
    server = make_server("safe", "uber", security.server_dsn(dsn))
    sql = f"SELECT '{'1' * 5000}'::json"  # psycopg's json loader raises ValueError
    out = _call(server, "run_sql", {"sql": sql})
    assert out["status"] == "error"
    assert "rows" not in out
    rows = _audit(owner)
    assert rows == [("uber", "run_sql", json.dumps({"sql": sql}), "error", None, None)]
