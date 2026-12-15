"""The safe server on Snowflake, its log with query ids, and the reconcile."""

import asyncio
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from mcp import Client

from safe_data_agent import cli, guard, metrics, readiness, security, warehouse
from safe_data_agent import pg as pglocal
from safe_data_agent.server import STOPPED_ANSWER, make_server
from tests.conftest import FIXTURES

TRIPS = FIXTURES / "fhvhv_2026-07_sample.parquet"
ZONES = FIXTURES / "taxi_zone_lookup.csv"
MANIFEST = FIXTURES / "SOURCES.json"
COMPANY = "DUCKDB"  # what fakesnow's CURRENT_ROLE() gives


def config() -> warehouse.Config:
    return warehouse.Config(
        "acct", Path("/k"), roles={"owner": "SDA_OWNER", "uber": COMPANY, "lyft": "SDA_LYFT"}
    )


@pytest.fixture
def dsn(pg_server: pglocal.Server, tlc_db: psycopg.Connection) -> str:
    security.apply(tlc_db)
    guard.install(tlc_db)
    return pg_server.uri_for(tlc_db.info.dbname)


@pytest.fixture
def calls(sf: Any, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str | None]]:
    """The fakesnow data is loaded; every warehouse.connect call is recorded as (who, tag)."""
    warehouse.load(sf, TRIPS, ZONES, MANIFEST)
    warehouse.publish_views(sf, config(), grants=False)  # a company connection opens on its views
    seen: list[tuple[str, str | None]] = []
    real = warehouse.connect

    def recorder(cfg: warehouse.Config, who: str, tag: str | None = None) -> Any:
        seen.append((who, tag))
        return real(cfg, who, tag)

    monkeypatch.setattr(warehouse, "connect", recorder)
    return seen


def call(server: Any, tool: str, arguments: dict[str, Any]) -> Any:
    async def go() -> Any:
        async with Client(server) as client:
            result = await client.call_tool(tool, arguments)
            return json.loads(result.content[0].text)  # type: ignore[union-attr]

    return asyncio.run(go())


def listed(server: Any) -> dict[str, tuple[str, str]]:
    async def go() -> dict[str, tuple[str, str]]:
        async with Client(server) as client:
            tools = (await client.list_tools()).tools
            return {
                t.name: (t.description or "", json.dumps(t.input_schema, sort_keys=True))
                for t in tools
            }

    return asyncio.run(go())


def scalar(conn: Any, statement: str) -> Any:
    cur = conn.cursor()
    cur.execute(statement)
    return cur.fetchone()[0]


def snowflake_server(dsn: str) -> Any:
    return make_server("safe", "uber", security.server_dsn(dsn), "snowflake", config())


# --- criterion 1: same tools -------------------------------------------------------------------


def test_snowflake_and_postgres_servers_list_equal_tools(dsn: str, sf: Any) -> None:
    postgres = listed(make_server("safe", "uber", security.server_dsn(dsn)))
    snow = listed(snowflake_server(dsn))
    assert set(postgres) == {"list_metrics", "query_metric", "run_sql", "readiness"}
    assert snow == postgres


def test_warehouse_must_be_known_and_baseline_stays_on_postgres(dsn: str, sf: Any) -> None:
    with pytest.raises(ValueError):
        make_server("safe", "uber", security.server_dsn(dsn), "oracle")
    with pytest.raises(ValueError):
        make_server("baseline", "uber", dsn, "snowflake", config())


# --- criterion 2: the tools on Snowflake -------------------------------------------------------


def test_snowflake_tools_answer_and_use_the_company_only(
    dsn: str, tlc_db: psycopg.Connection, calls: list[tuple[str, str | None]], sf: Any
) -> None:
    server = snowflake_server(dsn)
    metric = call(server, "query_metric", {"metrics": ["trips"]})
    assert metric["status"] == "ok"
    assert metric["rows"] == [[2000]]

    drop = call(server, "run_sql", {"sql": "DROP TABLE tlc.trips"})
    assert drop["status"] == "needs_approval"
    assert scalar(sf, "SELECT COUNT(*) FROM TLC.TRIPS") == 2000

    read = call(server, "run_sql", {"sql": "SELECT COUNT(*) FROM tlc.zones"})
    assert read["status"] == "ok" and read["total"] == 1

    n = len(calls)
    assert call(server, "readiness", {}) == {
        "status": "error",
        "detail": "No readiness report yet: a person runs sda readiness --warehouse snowflake.",
    }
    result = readiness.Result("one", 80.0, "src", "q", "why")
    readiness.store(tlc_db, "snowflake", [result])
    stored = call(server, "readiness", {})
    assert stored["total"] == 80 and "one:" in stored["report"] and stored["at"]
    assert len(calls) == n  # readiness opens no Snowflake connection

    assert len(calls) >= 3
    assert all(who == "uber" for who, _ in calls)


def test_snowflake_error_is_answered_and_logged(
    dsn: str, tlc_db: psycopg.Connection, calls: list[tuple[str, str | None]]
) -> None:
    server = snowflake_server(dsn)
    out = call(server, "query_metric", {"metrics": ["nope"]})
    assert out["status"] == "error"
    row = tlc_db.execute("SELECT outcome, query_id, call_tag FROM sda.audit").fetchall()
    assert row[0][0] == "error" and row[0][1] is None and row[0][2] is not None


# --- criterion 3: logged with the query id -----------------------------------------------------


def test_audit_row_holds_the_query_id_and_tag(
    dsn: str,
    tlc_db: psycopg.Connection,
    calls: list[tuple[str, str | None]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids: list[str] = []
    real = metrics.query_snowflake

    def spy(*args: Any, **kwargs: Any) -> Any:
        text, rows, query_id = real(*args, **kwargs)
        ids.append(query_id)
        return text, rows, query_id

    monkeypatch.setattr(metrics, "query_snowflake", spy)
    server = snowflake_server(dsn)
    call(server, "query_metric", {"metrics": ["trips"]})
    call(server, "run_sql", {"sql": "SELECT COUNT(*) FROM tlc.zones"})
    call(server, "run_sql", {"sql": "DROP TABLE tlc.trips"})
    rows = tlc_db.execute("SELECT tool, query_id, call_tag FROM sda.audit ORDER BY id").fetchall()
    assert len(ids) == 1 and ids[0]
    assert rows[0][1] == ids[0]
    for _, _, tag in rows:
        assert re.fullmatch(r"sda:uber:[0-9a-f]{32}", tag)
    assert rows[1][0] == "run_sql" and rows[1][1] is not None  # the read's own id
    assert rows[2][1] is None  # recorded for approval: no Snowflake statement
    assert rows[2][2] == calls[2][1]  # still tagged: its role check ran in Snowflake
    assert rows[0][2] == calls[0][1]


def test_snowflake_call_line_and_row_share_the_tag_it_made(
    dsn: str,
    tlc_db: psycopg.Connection,
    calls: list[tuple[str, str | None]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = snowflake_server(dsn)
    capsys.readouterr()
    call(server, "query_metric", {"metrics": ["trips"]})
    call(server, "run_sql", {"sql": "SELECT COUNT(*) FROM tlc.zones"})
    lines = [json.loads(x) for x in capsys.readouterr().err.splitlines() if x.strip()]
    rows = tlc_db.execute("SELECT call_tag FROM sda.audit ORDER BY id").fetchall()
    made = [tag for _, tag in calls]
    assert len(made) == 2 and len(lines) == 2
    assert [line["call_tag"] for line in lines] == made == [r[0] for r in rows]


def test_postgres_call_tags_its_row_and_server_cannot_read_query_id(
    dsn: str, tlc_db: psycopg.Connection
) -> None:
    server = make_server("safe", "uber", security.server_dsn(dsn))
    assert call(server, "query_metric", {"metrics": ["trips"]})["status"] == "ok"
    row = tlc_db.execute("SELECT query_id, call_tag FROM sda.audit").fetchall()
    assert len(row) == 1 and row[0][0] is None
    assert re.fullmatch(r"sda:uber:[0-9a-f]{32}", row[0][1])
    with psycopg.connect(security.server_dsn(dsn), autocommit=True) as conn:
        conn.execute("SELECT company, tool, at, rows FROM sda.audit").fetchall()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT query_id FROM sda.audit")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT call_tag FROM sda.audit")


def test_install_adds_the_columns_to_an_older_audit_table(tlc_db: psycopg.Connection) -> None:
    guard.install(tlc_db)
    tlc_db.execute("ALTER TABLE sda.audit DROP COLUMN query_id, DROP COLUMN call_tag")

    def columns() -> set[str]:
        rows = tlc_db.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'audit'"
        ).fetchall()
        return {r[0] for r in rows}

    assert {"query_id", "call_tag"}.isdisjoint(columns())
    guard.install(tlc_db)
    guard.install(tlc_db)  # safe to run again
    assert {"query_id", "call_tag"} <= columns()


# --- criterion 4: stopped first ----------------------------------------------------------------


def test_stopped_server_never_connects_to_snowflake(
    dsn: str, calls: list[tuple[str, str | None]], tlc_db: psycopg.Connection
) -> None:
    server = snowflake_server(dsn)
    guard.stop(tlc_db, "tester", "test")
    try:
        assert call(server, "query_metric", {"metrics": ["trips"]}) == STOPPED_ANSWER
        assert call(server, "run_sql", {"sql": "SELECT 1"}) == STOPPED_ANSWER
        assert call(server, "readiness", {}) == STOPPED_ANSWER
        assert call(server, "list_metrics", {})
    finally:
        guard.start(tlc_db, "tester")
    assert calls == []


# --- criterion 5: reconcile --------------------------------------------------------------------


def hrow(qid: str, user: str, tag: str | None, qtype: str = "SELECT") -> dict[str, Any]:
    return {
        "QUERY_ID": qid,
        "USER_NAME": user,
        "QUERY_TYPE": qtype,
        "QUERY_TAG": tag,
        "EXECUTION_STATUS": "SUCCESS",
        "START_TIME": "2026-12-05",
    }


def arow(aid: int, qid: str | None, tag: str | None) -> dict[str, Any]:
    return {"id": aid, "query_id": qid, "call_tag": tag}


def test_reconcile_matches_a_logged_call_and_its_role_check() -> None:
    history = [
        hrow("q1", "SDA_UBER_SVC", "sda:uber:a"),
        hrow("q0", "SDA_UBER_SVC", "sda:uber:a"),  # the role check, same tag
    ]
    out = warehouse.reconcile(history, [arow(1, "q1", "sda:uber:a")])
    assert out == {"matched": 1, "not_logged": [], "not_in_history": []}


def test_reconcile_lists_a_tagged_query_with_no_audit_row() -> None:
    stray = hrow("q9", "SDA_LYFT_SVC", "sda:lyft:zzz")
    out = warehouse.reconcile([stray], [])
    assert out["not_logged"] == [stray] and out["matched"] == 0


def test_reconcile_lists_a_company_user_query_outside_m() -> None:
    bare = hrow("q5", "SDA_UBER_SVC", None)
    empty = hrow("q6", "SDA_UBER_SVC", "")
    foreign = hrow("q7", "SDA_LYFT_SVC", "sda_probe:x")
    out = warehouse.reconcile([bare, empty, foreign], [])
    assert out["not_logged"] == [bare, empty, foreign]


def test_reconcile_lists_an_audit_row_missing_from_the_history() -> None:
    history = [hrow("q1", "SDA_UBER_SVC", "sda:uber:a")]
    gone = arow(2, "q404", "sda:uber:a")  # the tag is there, the id is not
    out = warehouse.reconcile(history, [gone])
    assert out["not_in_history"] == [gone] and out["matched"] == 0


def test_reconcile_audit_row_without_a_query_id_matches_by_its_tag() -> None:
    history = [hrow("q1", "SDA_UBER_SVC", "sda:uber:a")]
    ok, lost = arow(1, None, "sda:uber:a"), arow(2, None, "sda:uber:b")
    out = warehouse.reconcile(history, [ok, lost])
    assert out["matched"] == 1 and out["not_in_history"] == [lost]


def test_reconcile_skips_untagged_audit_rows_and_ignores_the_owner() -> None:
    owner = hrow("q8", "SDA_OWNER_SVC", None)
    out = warehouse.reconcile([owner], [arow(1, None, None)])
    assert out == {"matched": 0, "not_logged": [], "not_in_history": []}


class _FakeCursor:
    def __init__(self, count: int) -> None:
        self.count = count

    def fetchall(self) -> list[tuple[Any, ...]]:
        return [
            (f"q{i}", "SDA_UBER_SVC", "SELECT", None, "SUCCESS", None) for i in range(self.count)
        ]


class _FakeConn:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _stub_history(monkeypatch: pytest.MonkeyPatch, count: int) -> _FakeConn:
    conn = _FakeConn()
    monkeypatch.setattr(warehouse, "HISTORY_LIMIT", 3)
    monkeypatch.setattr(warehouse, "connect", lambda config, who, tag=None: conn)
    monkeypatch.setattr(warehouse, "_run", lambda c, statement, params=None: _FakeCursor(count))
    return conn


def test_fetch_history_fails_when_it_may_be_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _stub_history(monkeypatch, 3)
    config = warehouse.Config(account="x", key_dir=Path("."))
    with pytest.raises(warehouse.WarehouseError, match="may be cut"):
        warehouse.fetch_history(datetime.now(UTC), config)
    assert conn.closed


def test_fetch_history_returns_rows_below_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_history(monkeypatch, 2)
    config = warehouse.Config(account="x", key_dir=Path("."))
    rows = warehouse.fetch_history(datetime.now(UTC), config)
    assert [r["QUERY_ID"] for r in rows] == ["q0", "q1"]


def test_reconcile_command_fails_when_history_may_be_cut(
    dsn: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_history(monkeypatch, 3)
    monkeypatch.setattr(
        warehouse.Config, "from_env", classmethod(lambda cls: cls(account="x", key_dir=Path(".")))
    )
    assert cli.main(["reconcile", "--warehouse", "snowflake", "--dsn", dsn]) == 1
    captured = capsys.readouterr()
    assert "may be cut" in captured.err
    assert "matched" not in captured.out


def test_reconcile_command_prints_and_exits(
    dsn: str,
    tlc_db: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tlc_db.execute(
        "INSERT INTO sda.audit (company, tool, input, outcome, query_id, call_tag) "
        "VALUES ('uber', 'query_metric', '{}', 'ok', 'q1', 'sda:uber:a')"
    )
    clean = [hrow("q1", "SDA_UBER_SVC", "sda:uber:a")]
    monkeypatch.setattr(warehouse, "fetch_history", lambda since, config=None: clean)
    args = ["reconcile", "--warehouse", "snowflake", "--dsn", dsn]
    assert cli.main(args) == 0
    assert capsys.readouterr().out == "matched: 1\n"

    dirty = [*clean, hrow("q2", "SDA_LYFT_SVC", None, "INSERT")]
    monkeypatch.setattr(warehouse, "fetch_history", lambda since, config=None: dirty)
    tlc_db.execute(
        "INSERT INTO sda.audit (company, tool, input, outcome, query_id, call_tag) "
        "VALUES ('uber', 'run_sql', '{}', 'ok', 'q3', 'sda:uber:b')"
    )
    assert cli.main([*args, "--since", "2020-01-01"]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "matched: 1"
    assert lines[1] == "not logged: q2 SDA_LYFT_SVC INSERT"
    assert re.fullmatch(r"not in history: \d+ q3", lines[2])
    assert len(lines) == 3


# --- criterion 6: the serve flag ---------------------------------------------------------------


def test_serve_snowflake_flag(
    dsn: str,
    sf: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(
        "mcp.server.mcpserver.MCPServer.run", lambda self, transport="stdio", **kw: ran.append("x")
    )
    monkeypatch.setenv("SDA_SF_ACCOUNT", "acct")
    warehouses: list[str] = []
    real = cli.make_server

    def spy(mode: str, company: str, dsn: str, warehouse: str = "postgres") -> Any:
        warehouses.append(warehouse)
        return real(mode, company, dsn, warehouse)

    monkeypatch.setattr(cli, "make_server", spy)
    base = ["serve", "--company", "uber", "--dsn", security.server_dsn(dsn)]
    assert cli.main([*base, "--mode", "baseline", "--warehouse", "snowflake"]) != 0
    assert "Postgres" in capsys.readouterr().err
    assert ran == []
    assert cli.main([*base, "--mode", "safe", "--warehouse", "snowflake"]) == 0
    assert ran == ["x"] and warehouses == ["snowflake"]
    assert cli.main([*base, "--mode", "safe"]) == 0
    assert ran == ["x", "x"] and warehouses == ["snowflake", "postgres"]
