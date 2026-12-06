"""The TLC files load into Snowflake (on fakesnow, never the real thing)."""

import json
import math
from pathlib import Path
from typing import Any

import fakesnow
import psycopg
import pyarrow.parquet as pq
import pytest
import snowflake.connector

from safe_data_agent import cli, load, warehouse
from tests.conftest import FIXTURES

TRIPS = FIXTURES / "fhvhv_2026-07_sample.parquet"
ZONES = FIXTURES / "taxi_zone_lookup.csv"
MANIFEST = FIXTURES / "SOURCES.json"


def scalar(conn: Any, statement: str, *params: Any) -> Any:
    cur = conn.cursor()
    cur.execute(statement, params or None)
    return cur.fetchone()[0]


def tables(conn: Any) -> set[str]:
    cur = conn.cursor()
    cur.execute("SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = 'TLC'")
    return {r[0] for r in cur.fetchall()}


class Wrapper:
    """A connection whose cursor raises on a statement that starts with `fail_on`."""

    def __init__(self, conn: Any, fail_on: str) -> None:
        self.conn, self.fail_on, self.reached = conn, fail_on, 0

    def cursor(self) -> Any:
        outer, cur = self, self.conn.cursor()

        class Cursor:
            def execute(self, statement: str, params: Any = None) -> Any:
                if statement.startswith(outer.fail_on):
                    outer.reached += 1
                    raise RuntimeError("injected failure")
                return cur.execute(statement, params)

            def __getattr__(self, name: str) -> Any:
                return getattr(cur, name)

        return Cursor()


def test_dependencies_import() -> None:
    assert snowflake.connector.connect is not None
    assert fakesnow.patch is not None
    text = (Path(__file__).parent.parent / "pyproject.toml").read_text()
    assert '"snowflake-connector-python>=4"' in text
    assert '"fakesnow>=0.13"' in text


def test_config_defaults_and_overrides() -> None:
    c = warehouse.Config.from_env({"SDA_SF_ACCOUNT": "acct"})
    assert c.account == "acct"
    assert c.key_dir == Path("~/.config/sda/keys").expanduser()
    assert (c.database, c.warehouse) == ("SDA", "SDA_WH")
    assert dict(c.roles) == {"owner": "SDA_OWNER", "uber": "SDA_UBER", "lyft": "SDA_LYFT"}
    c = warehouse.Config.from_env(
        {
            "SDA_SF_ACCOUNT": "acct",
            "SDA_SF_KEYS": "/k",
            "SDA_SF_DATABASE": "DB2",
            "SDA_SF_WAREHOUSE": "WH2",
        }
    )
    assert (c.key_dir, c.database, c.warehouse) == (Path("/k"), "DB2", "WH2")


def test_config_missing_account_names_it_and_leaks_nothing() -> None:
    env = {"SDA_SF_KEYS": "/secret-keys", "SDA_SF_DATABASE": "SECRETDB", "SDA_SF_WAREHOUSE": "WHX"}
    with pytest.raises(warehouse.WarehouseError) as e:
        warehouse.Config.from_env(env)
    message = str(e.value)
    assert "SDA_SF_ACCOUNT" in message
    for value in env.values():
        assert value not in message


def test_connect_arguments_and_unknown_who(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    def stub(**kwargs: Any) -> str:
        calls.append(kwargs)
        return "conn"

    monkeypatch.setattr(snowflake.connector, "connect", stub)
    config = warehouse.Config("acct", Path("/keys"))
    assert warehouse.connect(config, "uber", "tag1") == "conn"
    assert calls == [
        {
            "account": "acct",
            "user": "SDA_UBER_SVC",
            "authenticator": "SNOWFLAKE_JWT",
            "private_key_file": "/keys/sf_uber.p8",
            "role": "SDA_UBER",
            "warehouse": "SDA_WH",
            "database": "SDA_UBER_DB",
            "schema": "TLC",
            "autocommit": True,
            "session_parameters": {"QUERY_TAG": "tag1"},
        }
    ]
    warehouse.connect(config, "owner")
    assert calls[1]["session_parameters"] is None
    assert calls[1]["role"] == "SDA_OWNER"
    warehouse.connect(config, "lyft")
    assert [(c["role"], c["database"], c["schema"]) for c in calls] == [
        ("SDA_UBER", "SDA_UBER_DB", "TLC"),
        ("SDA_OWNER", "SDA", "TLC"),
        ("SDA_LYFT", "SDA_LYFT_DB", "TLC"),
    ]
    before = len(calls)
    with pytest.raises(warehouse.WarehouseError):
        warehouse.connect(config, "nobody")
    assert len(calls) == before


def test_company_database_names_a_company_only() -> None:
    config = warehouse.Config("acct", Path("/keys"), database="DB2")
    assert config.company_database("uber") == "DB2_UBER_DB"
    assert config.company_database("lyft") == "DB2_LYFT_DB"
    for who in ("owner", "nobody"):
        with pytest.raises(warehouse.WarehouseError):
            config.company_database(who)


def test_load_counts_columns_comments(sf: Any) -> None:
    counts = warehouse.load(sf, TRIPS, ZONES, MANIFEST)
    assert counts == {"trips": 2000, "zones": 265}
    assert counts["trips"] == pq.ParquetFile(TRIPS).metadata.num_rows
    assert scalar(sf, "SELECT COUNT(*) FROM TLC.TRIPS") == 2000
    assert scalar(sf, "SELECT COUNT(*) FROM TLC.ZONES") == 265
    assert scalar(sf, "SELECT COUNT(*) FROM TLC.SOURCES") == 2
    expected = sum(pq.read_table(TRIPS, columns=["PULocationID"]).column(0).to_pylist())
    assert expected == 270233
    assert scalar(sf, "SELECT SUM(PU_LOCATION_ID) FROM TLC.TRIPS") == expected
    comment = scalar(sf, "SELECT COMMENT FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_NAME = 'TRIPS'")
    assert comment == load.COMMENTS["tlc.trips"]["table"]


def test_second_load_refused(sf: Any) -> None:
    warehouse.load(sf, TRIPS, ZONES, MANIFEST)
    with pytest.raises(warehouse.WarehouseError):
        warehouse.load(sf, TRIPS, ZONES, MANIFEST)
    assert scalar(sf, "SELECT COUNT(*) FROM TLC.TRIPS") == 2000


def test_wrong_hash_writes_nothing(sf: Any) -> None:
    manifest = json.loads(MANIFEST.read_text())
    for entry in manifest["files"]:
        if entry["file"] == TRIPS.name:
            entry["sha256"] = "0" * 64
    with pytest.raises(load.LoadError):
        warehouse.load(sf, TRIPS, ZONES, manifest)
    assert "TRIPS" not in tables(sf)


def test_failure_at_trips_copy_leaves_no_table(sf: Any) -> None:
    wrapped = Wrapper(sf, "COPY INTO TLC.TRIPS")
    with pytest.raises(RuntimeError):
        warehouse.load(wrapped, TRIPS, ZONES, MANIFEST)
    assert wrapped.reached == 1
    assert tables(sf).isdisjoint({"TRIPS", "ZONES", "SOURCES", "DAILY"})


def test_count_mismatch_leaves_no_table(sf: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Path] = []

    def short(path: Path) -> int:
        seen.append(path)
        return 1999

    monkeypatch.setattr(warehouse, "_parquet_rows", short)
    with pytest.raises(warehouse.WarehouseError):
        warehouse.load(sf, TRIPS, ZONES, MANIFEST)
    assert len(seen) == 1
    assert tables(sf).isdisjoint({"TRIPS", "ZONES", "SOURCES", "DAILY"})


def test_daily_exists_through_load_and_drop(sf: Any) -> None:
    assert warehouse.daily_exists(sf) is False
    warehouse.load(sf, TRIPS, ZONES, MANIFEST)
    assert warehouse.daily_exists(sf) is True
    sf.cursor().execute("DROP TABLE TLC.DAILY")
    assert warehouse.daily_exists(sf) is False


def test_daily_matches_trips(sf: Any) -> None:
    warehouse.load(sf, TRIPS, ZONES, MANIFEST)
    groups = scalar(
        sf,
        "SELECT COUNT(*) FROM (SELECT DISTINCT HVFHS_LICENSE_NUM, PICKUP_DATETIME::DATE, "
        "PU_LOCATION_ID FROM TLC.TRIPS)",
    )
    assert groups > 1
    assert scalar(sf, "SELECT COUNT(*) FROM TLC.DAILY") == groups
    cur = sf.cursor()
    cur.execute("SELECT DISTINCT HVFHS_LICENSE_NUM FROM TLC.TRIPS")
    companies = [r[0] for r in cur.fetchall()]
    assert len(companies) >= 2
    for company in companies:
        d = sf.cursor()
        d.execute(
            "SELECT SUM(TRIPS), SUM(TIPS), SUM(MILES_SUM) / SUM(MILES_N) FROM TLC.DAILY "
            "WHERE HVFHS_LICENSE_NUM = %s",
            (company,),
        )
        t = sf.cursor()
        t.execute(
            "SELECT COUNT(*), SUM(TIPS), AVG(TRIP_MILES) FROM TLC.TRIPS "
            "WHERE HVFHS_LICENSE_NUM = %s",
            (company,),
        )
        from_daily, from_trips = d.fetchone(), t.fetchone()
        assert from_daily[0] == from_trips[0]
        assert math.isclose(from_daily[1], from_trips[1], rel_tol=1e-9)
        assert math.isclose(from_daily[2], from_trips[2], rel_tol=1e-9)


def test_refresh_keeps_comment_and_rows(sf: Any) -> None:
    warehouse.load(sf, TRIPS, ZONES, MANIFEST)
    rows = scalar(sf, "SELECT COUNT(*) FROM TLC.DAILY")
    sf.cursor().execute("COMMENT ON TABLE TLC.DAILY IS 'kept'")
    warehouse.refresh_daily(sf)
    assert (
        scalar(sf, "SELECT COMMENT FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_NAME = 'DAILY'")
        == "kept"
    )
    assert scalar(sf, "SELECT COUNT(*) FROM TLC.DAILY") == rows


def args(*extra: str) -> list[str]:
    return [
        "load", "--trips", str(TRIPS), "--zones", str(ZONES), "--manifest", str(MANIFEST), *extra,
    ]  # fmt: skip


def test_cli_load_snowflake(
    pg: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SDA_SF_ACCOUNT", "acct")
    # fakesnow runs no policies or grants (test_sf_security.py checks apply_security as text).
    monkeypatch.setattr(warehouse, "apply_security", lambda conn, config: None)
    with fakesnow.patch():
        code = cli.main(args("--warehouse", "snowflake", "--dsn", _dsn(pg)))
    out = capsys.readouterr().out
    assert code == 0, out
    assert "trips: 2000" in out
    assert "zones: 265" in out
    assert pg.execute("SELECT to_regclass('sda.approvals')").fetchone() == ("sda.approvals",)
    assert pg.execute("SELECT to_regclass('sda.snapshots')").fetchone() == ("sda.snapshots",)
    assert pg.execute("SELECT to_regclass('tlc.trips')").fetchone() == (None,)


def _dsn(conn: psycopg.Connection) -> str:
    return conn.info.dsn


def test_cli_load_snowflake_needs_dsn() -> None:
    assert cli.main(args("--warehouse", "snowflake")) != 0


def test_cli_control_twice(pg: psycopg.Connection) -> None:
    assert cli.main(["control", "--dsn", _dsn(pg)]) == 0
    assert cli.main(["control", "--dsn", _dsn(pg)]) == 0
    assert pg.execute("SELECT to_regclass('sda.audit')").fetchone() == ("sda.audit",)


def test_cli_snowflake_error_is_one_line(
    pg: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[Any] = []

    def refuse(**kwargs: Any) -> Any:
        calls.append(kwargs)
        raise snowflake.connector.errors.DatabaseError("login refused")

    monkeypatch.setenv("SDA_SF_ACCOUNT", "acct")
    monkeypatch.setattr(snowflake.connector, "connect", refuse)
    code = cli.main(args("--warehouse", "snowflake", "--dsn", _dsn(pg)))
    assert len(calls) == 1
    assert code != 0
    assert "Traceback" not in capsys.readouterr().err


def test_cleanup_failure_keeps_original_error(sf: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def broken(*a: Any, **k: Any) -> None:
        calls.append(1)
        raise RuntimeError("drop failed")

    monkeypatch.setattr(warehouse, "_parquet_rows", lambda path: 1999)
    monkeypatch.setattr(warehouse, "_drop", broken)
    with pytest.raises(warehouse.WarehouseError) as info:
        warehouse.load(sf, TRIPS, ZONES, MANIFEST)
    assert len(calls) == 1
    assert any("drop failed" in n for n in info.value.__notes__)


class Recording:
    """A connection that records each statement its cursors run, then runs it."""

    def __init__(self, conn: Any) -> None:
        self.conn, self.statements = conn, []

    def cursor(self) -> Any:
        outer, cur = self, self.conn.cursor()

        class Cursor:
            def execute(self, statement: str, *args: Any, **kwargs: Any) -> Any:
                outer.statements.append(statement)
                return cur.execute(statement, *args, **kwargs)

            def __getattr__(self, name: str) -> Any:
                return getattr(cur, name)

        return Cursor()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.conn, name)


def test_trips_copy_reads_parquet_logical_types(sf: Any) -> None:
    """On a real account, without USE_LOGICAL_TYPE the pickup times of July 2026 loaded as the
    year 56,498,681 (5 Dec 2026). fakesnow reads them right either way, so the statement is
    checked."""
    conn = Recording(sf)
    warehouse.load(conn, TRIPS, ZONES, MANIFEST)
    copies = [s for s in conn.statements if s.startswith("COPY INTO TLC.TRIPS")]
    assert len(copies) == 1
    assert "USE_LOGICAL_TYPE = TRUE" in copies[0]
    first = scalar(sf, "SELECT MIN(PICKUP_DATETIME)::DATE FROM TLC.TRIPS")
    assert str(first).startswith("2026-07")
