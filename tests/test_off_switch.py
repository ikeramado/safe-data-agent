"""The off switch: `sda stop` cuts every agent off, `sda start` lets them back in."""

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from mcp import Client

from safe_data_agent import cli, guard, load, security
from safe_data_agent import pg as pglocal
from safe_data_agent.server import make_server

FIXTURES = Path(__file__).parent / "fixtures"
ROLES = [security.SERVER_ROLE, *(security.role_for(c) for c in security.COMPANIES)]
STOPPED = {"status": "stopped", "detail": "A person stopped this agent. Nothing ran."}


@pytest.fixture
def owner(tlc_db: psycopg.Connection) -> Iterator[psycopg.Connection]:
    """A guarded database; roles are cluster-wide, so each test ends with the agents started."""
    security.apply(tlc_db)
    guard.install(tlc_db)
    try:
        yield tlc_db
    finally:
        guard.start(tlc_db, "teardown")


@pytest.fixture
def dsn(pg_server: pglocal.Server, owner: psycopg.Connection) -> str:
    return pg_server.uri_for(owner.info.dbname)


def _can_login(conn: psycopg.Connection) -> dict[str, bool]:
    rows = conn.execute(
        "SELECT rolname, rolcanlogin FROM pg_roles WHERE rolname = ANY(%s)", (ROLES,)
    ).fetchall()
    return dict(rows)


def _rows(conn: psycopg.Connection) -> list[tuple]:
    return conn.execute("SELECT stopped, by_whom, reason FROM sda.switch ORDER BY id").fetchall()


def _call(server: Any, tool: str, arguments: dict[str, Any]) -> Any:
    async def go() -> Any:
        async with Client(server) as client:
            result = await client.call_tool(tool, arguments)
            return json.loads(result.content[0].text)  # type: ignore[union-attr]

    return asyncio.run(go())


def test_switch_table_and_stopped(owner: psycopg.Connection, dsn: str) -> None:
    cols = owner.execute(
        "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
        "WHERE table_schema = 'sda' AND table_name = 'switch' ORDER BY ordinal_position"
    ).fetchall()
    assert cols == [
        ("id", "bigint", "NO"),
        ("stopped", "boolean", "NO"),
        ("by_whom", "text", "NO"),
        ("reason", "text", "NO"),
        ("at", "timestamp with time zone", "NO"),
    ]
    assert guard.stopped(owner) is False
    assert _rows(owner) == []
    guard.stop(owner, "a", "b")
    assert guard.stopped(owner) is True
    guard.start(owner, "a")
    assert guard.stopped(owner) is False
    assert [r[0] for r in _rows(owner)] == [True, False]
    with psycopg.connect(security.dsn_for(dsn, "uber"), autocommit=True) as uber:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            uber.execute("SELECT * FROM sda.switch")


def test_stop_and_start_flip_logins_and_write_rows(owner: psycopg.Connection) -> None:
    before = _can_login(owner)
    assert len(before) == 3 and all(before.values())
    assert guard.stop(owner, "ana", "drill") == 0
    after = _can_login(owner)
    assert len(after) == 3 and not any(after.values())
    assert guard.stopped(owner) is True
    guard.start(owner, "bo")
    again = _can_login(owner)
    assert len(again) == 3 and all(again.values())
    assert guard.stopped(owner) is False
    assert _rows(owner) == [(True, "ana", "drill"), (False, "bo", "started")]


def test_stopped_survives_apply_and_install(owner: psycopg.Connection) -> None:
    guard.stop(owner, "ana", "drill")
    security.apply(owner)
    assert len(_can_login(owner)) == 3 and not any(_can_login(owner).values())
    guard.install(owner)
    assert len(_can_login(owner)) == 3 and not any(_can_login(owner).values())


def test_stopped_tools_answer_stopped(dsn: str, owner: psycopg.Connection) -> None:
    server = make_server("safe", "uber", security.server_dsn(dsn))
    name = _call(server, "list_metrics", {})[0]["name"]
    assert _call(server, "run_sql", {"sql": "SELECT 1"})["status"] == "ok"  # works before
    guard.stop(owner, "ana", "drill")
    assert _call(server, "run_sql", {"sql": "SELECT 1"}) == STOPPED
    assert _call(server, "query_metric", {"metrics": [name]}) == STOPPED
    assert _call(server, "readiness", {}) == STOPPED
    assert _call(server, "list_metrics", {})[0]["name"] == name


def test_other_connection_failure_is_an_error(
    pg_server: pglocal.Server, dsn: str, owner: psycopg.Connection
) -> None:
    """The database goes away under a running server: that is an error, not a stop."""
    name = owner.info.dbname
    with psycopg.connect(pg_server.uri, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}_copy" TEMPLATE template0')
    copy = pg_server.uri_for(f"{name}_copy")
    try:
        server = make_server("safe", "uber", security.server_dsn(copy))
    finally:
        with psycopg.connect(pg_server.uri, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE "{name}_copy" WITH (FORCE)')
    assert guard.stopped(owner) is False
    for tool, args in [
        ("run_sql", {"sql": "SELECT 1"}),
        ("query_metric", {"metrics": ["trips"]}),
        ("readiness", {}),
    ]:
        out = _call(server, tool, args)
        assert out["status"] == "error", tool


def test_running_read_is_ended(owner: psycopg.Connection, dsn: str) -> None:
    outcome: list[object] = []
    query = "SELECT count(*) FROM generate_series(1, 2000000000)"

    def work() -> None:
        try:
            with psycopg.connect(security.dsn_for(dsn, "uber"), autocommit=True) as reader:
                guard.submit(reader, owner, query)
            outcome.append("finished")
        except Exception as exc:  # the session is ended under it
            outcome.append(exc)

    thread = threading.Thread(target=work)
    thread.start()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        row = owner.execute(
            "SELECT 1 FROM pg_stat_activity WHERE usename = 'sda_uber' AND query = %s", (query,)
        ).fetchone()
        if row:
            break
        time.sleep(0.05)
    else:
        pytest.fail("the read never showed in pg_stat_activity")
    assert guard.stop(owner, "ana", "drill") >= 1
    thread.join(2)
    assert not thread.is_alive()
    assert len(outcome) == 1 and isinstance(outcome[0], Exception)


def test_approved_change_still_runs_while_stopped(owner: psycopg.Connection) -> None:
    statement = "DELETE FROM tlc.trips WHERE hvfhs_license_num = 'HV0005'"
    row = owner.execute("SELECT count(*) FROM tlc.trips WHERE hvfhs_license_num = 'HV0005'")
    assert row.fetchone()[0] > 0  # type: ignore[index]
    sha = guard.submit(owner, owner, statement)["sha256"]
    guard.approve(owner, sha, "ana")
    guard.stop(owner, "ana", "drill")
    assert guard.run_approved(owner, statement) > 0
    row = owner.execute("SELECT count(*) FROM tlc.trips WHERE hvfhs_license_num = 'HV0005'")
    assert row.fetchone() == (0,)


def _boom(conn: psycopg.Connection) -> int:
    raise psycopg.OperationalError("cannot end sessions")


def test_session_end_failure_keeps_the_stop(
    owner: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(guard, "_end_sessions", _boom)
    with pytest.raises(psycopg.OperationalError):
        guard.stop(owner, "ana", "drill")
    assert guard.stopped(owner) is True
    assert len(_can_login(owner)) == 3 and not any(_can_login(owner).values())
    assert _rows(owner) == [(True, "ana", "drill")]


def test_cli_stop_and_start(
    dsn: str, owner: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["stop", "--dsn", dsn, "--by", "ana", "--reason", "drill"]) == 0
    assert capsys.readouterr().out == "stopped: 0 sessions ended\n"
    assert not any(_can_login(owner).values())
    assert cli.main(["start", "--dsn", dsn, "--by", "bo"]) == 0
    assert capsys.readouterr().out == "started\n"
    assert all(_can_login(owner).values())
    assert _rows(owner) == [(True, "ana", "drill"), (False, "bo", "started")]


def test_cli_stop_names_a_session_end_failure(
    dsn: str,
    owner: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(guard, "_end_sessions", _boom)
    assert cli.main(["stop", "--dsn", dsn, "--by", "ana", "--reason", "drill"]) == 1
    assert "cannot end sessions" in capsys.readouterr().err
    assert guard.stopped(owner) is True


def test_stop_holds_in_another_database(
    pg_server: pglocal.Server, owner: psycopg.Connection
) -> None:
    """The stop is cluster-wide: apply and install on a second database keep NOLOGIN."""
    guard.stop(owner, "ana", "drill")
    other = f"{owner.info.dbname}_two"
    with psycopg.connect(pg_server.uri, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{other}"')
    try:
        with psycopg.connect(pg_server.uri_for(other), autocommit=True) as conn:
            load.load(
                conn,
                FIXTURES / "fhvhv_2026-07_sample.parquet",
                FIXTURES / "taxi_zone_lookup.csv",
                FIXTURES / "SOURCES.json",
            )
            assert guard.stopped(conn) is True
            security.apply(conn)
            assert not any(_can_login(conn).values())
            guard.install(conn)
            assert len(_can_login(conn)) == 3 and not any(_can_login(conn).values())
    finally:
        with psycopg.connect(pg_server.uri, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE "{other}" WITH (FORCE)')


def test_stop_and_start_create_a_missing_switch_table(owner: psycopg.Connection) -> None:
    owner.execute("DROP TABLE sda.switch")
    assert guard.stop(owner, "ana", "drill") == 0
    assert guard.stopped(owner) is True
    assert not any(_can_login(owner).values())
    assert _rows(owner) == [(True, "ana", "drill")]
    owner.execute("DROP TABLE sda.switch")
    guard.start(owner, "bo")
    assert all(_can_login(owner).values())
    assert _rows(owner) == [(False, "bo", "started")]


def test_parallel_workers_are_not_counted(owner: psycopg.Connection, dsn: str) -> None:
    query = (
        "SELECT count(*) FROM tlc.trips a WHERE "
        "length(sha256(convert_to(repeat('x', 20000000) || a.trip_miles::text, 'UTF8'))) > 0"
    )
    done: list[object] = []

    def work() -> None:
        try:
            with psycopg.connect(security.dsn_for(dsn, "uber"), autocommit=True) as reader:
                reader.execute("SET max_parallel_workers_per_gather = 4")
                reader.execute("SET parallel_setup_cost = 0")
                reader.execute("SET parallel_tuple_cost = 0")
                reader.execute("SET min_parallel_table_scan_size = 0")
                reader.execute(query)
            done.append("finished")
        except Exception as exc:
            done.append(exc)

    thread = threading.Thread(target=work)
    thread.start()
    workers = 0
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not workers:
        workers = owner.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'parallel worker' "
            "AND usename = 'sda_uber'"
        ).fetchone()[0]  # type: ignore[index]
        time.sleep(0.02)
    assert workers >= 1, "no parallel worker showed, the test would prove nothing"
    assert guard.stop(owner, "ana", "drill") == 1
    thread.join(5)
