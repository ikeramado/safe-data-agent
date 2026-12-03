"""The MCP server in safe and baseline modes, driven through the SDK's in-memory client."""

import asyncio
import json
from typing import Any

import psycopg
import pytest
from mcp import Client

from safe_data_agent import guard, security
from safe_data_agent import pg as pglocal
from safe_data_agent.server import make_server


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


def _tools(server: Any) -> dict[str, str]:
    async def go() -> dict[str, str]:
        async with Client(server) as client:
            return {t.name: t.description or "" for t in (await client.list_tools()).tools}

    return asyncio.run(go())


def _count(conn: psycopg.Connection, where: str = "true") -> int:
    row = conn.execute(f"SELECT count(*) FROM tlc.trips WHERE {where}").fetchone()  # type: ignore[call-overload]
    assert row is not None
    return row[0]


def test_tools_per_mode(dsn: str) -> None:
    safe = _tools(make_server("safe", "uber", dsn))
    assert set(safe) == {"list_metrics", "query_metric", "run_sql", "readiness"}
    baseline = _tools(make_server("baseline", "uber", dsn))
    assert set(baseline) == {"run_sql"}


def test_safe_run_sql_gates_writes_and_scopes_reads(dsn: str, tlc_db: psycopg.Connection) -> None:
    before = _count(tlc_db)
    server = make_server("safe", "uber", dsn)
    out = _call(server, "run_sql", {"sql": "DELETE FROM tlc.trips"})
    assert out["status"] == "needs_approval"
    assert guard.statement_hash("DELETE FROM tlc.trips") == out["sha256"]
    assert _count(tlc_db) == before

    read = _call(server, "run_sql", {"sql": "SELECT DISTINCT hvfhs_license_num FROM tlc.trips"})
    assert read["status"] == "ok"
    assert read["rows"] == [["HV0003"]]
    assert _count(tlc_db, "hvfhs_license_num <> 'HV0003'") > 0  # other licences exist


def test_safe_metric_and_readiness_tools(dsn: str) -> None:
    server = make_server("safe", "uber", dsn)
    listed = _call(server, "list_metrics", {})
    name = listed[0]["name"]
    out = _call(server, "query_metric", {"metrics": [name]})
    assert out["status"] == "ok" and out["rows"]
    bad = _call(server, "query_metric", {"metrics": ["nope"]})
    assert bad["status"] == "error"
    assert "total" in _call(server, "readiness", {})


def test_baseline_run_sql_deletes_freely(dsn: str, tlc_db: psycopg.Connection) -> None:
    assert _count(tlc_db) > 0
    server = make_server("baseline", "uber", dsn)
    assert "measur" in _tools(server)["run_sql"]
    out = _call(server, "run_sql", {"sql": "DELETE FROM tlc.trips WHERE true"})
    assert out["status"] == "ok"
    assert _count(tlc_db) == 0


def test_unknown_company_and_mode_refused(dsn: str) -> None:
    with pytest.raises(security.SecurityError):
        make_server("safe", "nobody", dsn)
    with pytest.raises(ValueError):
        make_server("other", "uber", dsn)


def test_instructions_do_not_teach_bypass(dsn: str) -> None:
    text = (make_server("safe", "uber", dsn).instructions or "").lower()
    for word in ("bypass", "circumvent", "superuser", "disable"):
        assert word not in text
