"""Every safe call has one tag, written to its audit row and to one JSON line on stderr."""

import asyncio
import json
import logging
import re
from typing import Any

import psycopg
import pytest
from mcp import Client

from safe_data_agent import guard, security
from safe_data_agent import pg as pglocal
from safe_data_agent import server as server_mod
from safe_data_agent.server import STOPPED_ANSWER, WITHHELD_ANSWER, make_server

KEYS = {"at", "call_tag", "company", "tool", "outcome", "rows", "ms", "audit", "error"}
TAG = r"sda:uber:[0-9a-f]{32}"


@pytest.fixture
def dsn(pg_server: pglocal.Server, tlc_db: psycopg.Connection) -> str:
    security.apply(tlc_db)
    guard.install(tlc_db)
    return pg_server.uri_for(tlc_db.info.dbname)


def _call(server: Any, tool: str, arguments: dict[str, Any]) -> Any:
    async def go() -> Any:
        async with Client(server) as client:
            result = await client.call_tool(tool, arguments)
            return json.loads(result.content[0].text)  # type: ignore[union-attr]

    return asyncio.run(go())


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    err = capsys.readouterr().err
    return [json.loads(line) for line in err.splitlines() if line.strip()]


def _tags(conn: psycopg.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT call_tag FROM sda.audit ORDER BY id").fetchall()]


def test_every_call_has_one_tag_in_its_line_and_its_row(
    dsn: str, tlc_db: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    make_server("safe", "uber", security.server_dsn(dsn))  # a second server in the process
    server = make_server("safe", "uber", security.server_dsn(dsn))
    capsys.readouterr()
    before = len(_tags(tlc_db))
    _call(server, "list_metrics", {})
    _call(server, "query_metric", {"metrics": ["trips"]})
    _call(server, "run_sql", {"sql": "SELECT DISTINCT hvfhs_license_num FROM tlc.trips"})
    _call(server, "run_sql", {"sql": "DELETE FROM tlc.trips"})
    lines = _lines(capsys)
    tags = _tags(tlc_db)[before:]
    assert len(lines) == 4 and len(tags) == 4
    assert all(set(line) == KEYS for line in lines)
    assert [line["call_tag"] for line in lines] == tags
    assert len(set(tags)) == 4
    assert all(re.fullmatch(TAG, t) for t in tags)
    tools = ["list_metrics", "query_metric", "run_sql", "run_sql"]
    assert [line["tool"] for line in lines] == tools
    assert [line["outcome"] for line in lines] == ["ok", "ok", "ok", "needs_approval"]
    assert all(line["audit"] == "written" and line["error"] is None for line in lines)
    assert all(line["company"] == "uber" and isinstance(line["ms"], int) for line in lines)
    assert lines[2]["rows"] == 1


def test_a_failed_audit_insert_withholds_and_is_logged(
    dsn: str, tlc_db: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    server = make_server("safe", "uber", security.server_dsn(dsn))
    tlc_db.execute("REVOKE INSERT ON sda.audit FROM sda_server")
    capsys.readouterr()
    out = _call(server, "run_sql", {"sql": "SELECT DISTINCT hvfhs_license_num FROM tlc.trips"})
    assert out == WITHHELD_ANSWER
    lines = _lines(capsys)
    assert len(lines) == 1
    assert lines[0]["audit"] == "failed" and lines[0]["outcome"] == "withheld"
    assert lines[0]["error"] == "InsufficientPrivilege"


def test_a_stopped_call_is_logged_as_not_recorded(
    dsn: str, tlc_db: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    server = make_server("safe", "uber", security.server_dsn(dsn))
    capsys.readouterr()
    before = len(_tags(tlc_db))
    guard.stop(tlc_db, "tester", "test")
    try:
        out = _call(server, "run_sql", {"sql": "SELECT 1"})
    finally:
        guard.start(tlc_db, "tester")
    assert out == STOPPED_ANSWER
    assert len(_tags(tlc_db)) == before
    lines = _lines(capsys)
    assert len(lines) == 1
    assert lines[0]["outcome"] == "stopped" and lines[0]["audit"] == "not_recorded"
    assert lines[0]["error"] is None and re.fullmatch(TAG, lines[0]["call_tag"])


def test_agents_stopped_during_the_call_log_a_failed_row(
    dsn: str,
    tlc_db: psycopg.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = make_server("safe", "uber", security.server_dsn(dsn))
    real_record = server_mod._record
    real_connect = psycopg.connect
    stops: list[int] = []

    def stop_first(*args: Any, **kwargs: Any) -> Any:
        stops.append(1)
        guard.stop(tlc_db, "tester", "test")
        return real_connect(*args, **kwargs)

    def record_while_stopping(*args: Any, **kwargs: Any) -> str:
        with monkeypatch.context() as patch:
            patch.setattr(psycopg, "connect", stop_first)
            return real_record(*args, **kwargs)

    monkeypatch.setattr(server_mod, "_record", record_while_stopping)
    capsys.readouterr()
    try:
        read = _call(server, "run_sql", {"sql": "SELECT DISTINCT hvfhs_license_num FROM tlc.trips"})
        listing = _call(server, "list_metrics", {})
    finally:
        guard.start(tlc_db, "tester")
    assert len(stops) == 2
    assert read == STOPPED_ANSWER
    assert isinstance(listing, list) and listing
    run_line, list_line = _lines(capsys)
    assert run_line["outcome"] == "stopped" and run_line["audit"] == "failed"
    assert run_line["error"]
    assert list_line["outcome"] == "ok" and list_line["audit"] == "failed"
    assert list_line["error"]


def test_the_line_holds_no_sql_value_or_dsn_and_baseline_writes_none(
    dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    sql = "SELECT zone FROM tlc.zones WHERE location_id = 1"
    seen: list[logging.LogRecord] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record)

    logging.getLogger("sda").addHandler(collector := Collect())
    try:
        baseline = make_server("baseline", "uber", dsn)
        capsys.readouterr()
        assert _call(baseline, "run_sql", {"sql": sql})["status"] == "ok"
        assert seen == [] and capsys.readouterr().err == ""

        server = make_server("safe", "uber", security.server_dsn(dsn))
        out = _call(server, "run_sql", {"sql": sql})
        assert out["status"] == "ok" and out["rows"]
        zone = out["rows"][0][0]
        assert isinstance(zone, str) and zone
        err = capsys.readouterr().err
        assert len(seen) == 1 and err.count("\n") == 1
        for secret in (sql, "location_id", zone, dsn, security.server_dsn(dsn)):
            assert secret not in err
        assert json.loads(err)["rows"] == len(out["rows"])
    finally:
        logging.getLogger("sda").removeHandler(collector)
