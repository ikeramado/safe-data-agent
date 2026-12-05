"""Each company's agent has a limit of calls and rows per hour; `sda limits` sets it."""

import asyncio
import json
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from mcp import Client

from safe_data_agent import cli, guard, security
from safe_data_agent import pg as pglocal
from safe_data_agent.server import make_server

READ = {"sql": "SELECT hvfhs_license_num FROM tlc.trips"}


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


def _outcomes(owner: psycopg.Connection) -> list[str]:
    return [r[0] for r in owner.execute("SELECT outcome FROM sda.audit ORDER BY id").fetchall()]


def test_limits_table_defaults_and_grants(owner: psycopg.Connection, dsn: str) -> None:
    cols = owner.execute(
        "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
        "WHERE table_schema = 'sda' AND table_name = 'limits' ORDER BY ordinal_position"
    ).fetchall()
    assert cols == [
        ("company", "text", "NO"),
        ("calls_per_hour", "integer", "NO"),
        ("rows_per_hour", "bigint", "NO"),
    ]
    assert guard.DEFAULT_CALLS_PER_HOUR == 600
    assert guard.DEFAULT_ROWS_PER_HOUR == 50_000_000
    server = security.server_dsn(dsn)
    owner.execute("INSERT INTO sda.limits VALUES ('uber', 5, 6)")
    with psycopg.connect(server, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM sda.limits").fetchone() == (1,)
        for statement in (
            "INSERT INTO sda.limits VALUES ('lyft', 1, 1)",
            "UPDATE sda.limits SET calls_per_hour = 1",
            "DELETE FROM sda.limits",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement)  # type: ignore[call-overload]
    for company in security.COMPANIES:
        login = security.dsn_for(server, company)
        with psycopg.connect(login, autocommit=True) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT * FROM sda.limits")


def test_calls_per_hour_stops_the_fourth_call(owner: psycopg.Connection, dsn: str) -> None:
    owner.execute("INSERT INTO sda.limits VALUES ('uber', 3, 1000000)")
    server = make_server("safe", "uber", security.server_dsn(dsn))
    for _ in range(3):
        assert _call(server, "run_sql", READ)["status"] == "ok"
    fourth = _call(server, "run_sql", READ)
    assert fourth == {
        "status": "limit",
        "detail": "This company's limit of 3 calls per hour was reached. Ask a person to raise it.",
    }
    assert _outcomes(owner) == ["ok", "ok", "ok", "limit"]
    # the refused call counts, every database tool is stopped, list_metrics is not
    assert _call(server, "query_metric", {"metrics": ["trips"]})["status"] == "limit"
    assert _call(server, "readiness", {})["status"] == "limit"
    delete = _call(server, "run_sql", {"sql": "DELETE FROM tlc.trips WHERE false"})
    assert delete["status"] == "limit"
    assert isinstance(_call(server, "list_metrics", {}), list)
    assert _outcomes(owner)[3:] == ["limit"] * 4 + ["ok"]
    # the other company is not held by uber's count
    lyft = make_server("safe", "lyft", security.server_dsn(dsn))
    assert _call(lyft, "run_sql", READ)["status"] == "ok"


def test_rows_per_hour_stops_the_next_call(owner: psycopg.Connection, dsn: str) -> None:
    owner.execute("INSERT INTO sda.limits VALUES ('uber', 1000, 5)")
    server = make_server("safe", "uber", security.server_dsn(dsn))
    first = _call(server, "run_sql", READ)
    assert first["status"] == "ok"
    assert first["total"] > 5
    second = _call(server, "run_sql", READ)
    assert second == {
        "status": "limit",
        "detail": "This company's limit of 5 rows per hour was reached. Ask a person to raise it.",
    }
    assert _outcomes(owner) == ["ok", "limit"]


def test_the_window_moves(owner: psycopg.Connection, dsn: str) -> None:
    owner.execute("INSERT INTO sda.limits VALUES ('uber', 2, 1000000)")
    server = make_server("safe", "uber", security.server_dsn(dsn))
    assert _call(server, "run_sql", READ)["status"] == "ok"
    assert _call(server, "run_sql", READ)["status"] == "ok"
    assert _call(server, "run_sql", READ)["status"] == "limit"
    moved = owner.execute("UPDATE sda.audit SET at = at - interval '2 hours'").rowcount
    assert moved == 3
    assert _call(server, "run_sql", READ)["status"] == "ok"
    assert _outcomes(owner)[-1] == "ok"


def test_default_limit_applies_without_a_row(owner: psycopg.Connection, dsn: str) -> None:
    server = make_server("safe", "uber", security.server_dsn(dsn))
    owner.execute(
        "INSERT INTO sda.audit (company, tool, input, outcome, rows) "
        "SELECT 'uber', 'run_sql', '', 'ok', 0 FROM generate_series(1, %s)",
        (guard.DEFAULT_CALLS_PER_HOUR,),
    )
    answer = _call(server, "run_sql", READ)
    assert answer["status"] == "limit"
    assert "limit of 600 calls per hour" in answer["detail"]


def test_a_count_that_cannot_be_read_runs_nothing(owner: psycopg.Connection, dsn: str) -> None:
    server = make_server("safe", "uber", security.server_dsn(dsn))
    owner.execute("REVOKE SELECT ON sda.limits FROM sda_server")
    answer = _call(server, "run_sql", {"sql": "DELETE FROM tlc.trips WHERE false"})
    assert answer["status"] == "error"
    assert owner.execute("SELECT count(*) FROM sda.approvals").fetchone() == (0,)
    assert _outcomes(owner) == ["error"]


def _limits(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["limits", *args])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_cli_limits(
    owner: psycopg.Connection, dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _limits(capsys, "--dsn", dsn)
    assert code == 0
    assert out.splitlines() == [
        "lyft  calls_per_hour=600  rows_per_hour=50000000  default",
        "uber  calls_per_hour=600  rows_per_hour=50000000  default",
    ]
    # one value given: the other is the default, then the stored one
    code, out, _ = _limits(capsys, "--dsn", dsn, "--company", "uber", "--calls", "10")
    assert code == 0
    assert "uber  calls_per_hour=10  rows_per_hour=50000000\n" in out
    assert "lyft  calls_per_hour=600  rows_per_hour=50000000  default" in out
    code, out, _ = _limits(capsys, "--dsn", dsn, "--company", "uber", "--rows", "77")
    assert code == 0
    assert "uber  calls_per_hour=10  rows_per_hour=77\n" in out
    assert owner.execute("SELECT * FROM sda.limits").fetchall() == [("uber", 10, 77)]
    code, out, _ = _limits(capsys, "--dsn", dsn, "--company", "lyft", "--calls", "4", "--rows", "9")
    assert code == 0
    assert "lyft  calls_per_hour=4  rows_per_hour=9\n" in out
    assert owner.execute("SELECT count(*) FROM sda.limits").fetchone() == (2,)


def test_cli_limits_refusals(
    owner: psycopg.Connection, dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _limits(capsys, "--dsn", dsn, "--company", "acme", "--calls", "1")
    assert code == 1
    assert "lyft" in err and "uber" in err
    code, _, err = _limits(capsys, "--dsn", dsn, "--company", "uber")
    assert code == 1
    assert "--calls" in err and "--rows" in err
    code, _, err = _limits(capsys, "--dsn", dsn, "--company", "uber", "--calls", "0")
    assert code == 1
    assert owner.execute("SELECT count(*) FROM sda.limits").fetchone() == (0,)
