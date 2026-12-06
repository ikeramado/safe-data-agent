"""On Snowflake an approved statement runs after a zero-copy clone; a restore undoes it.

Everything runs on fakesnow (no network) and on the Postgres `tlc_db` fixture as the control
database. Policies and grants are checked on Snowflake by evals/sf_checks.py.
"""

from datetime import date
from pathlib import Path
from typing import Any

import psycopg
import pytest
import snowflake.connector.errors

from safe_data_agent import cli, guard, metrics, sfwrites, snapshot, warehouse
from tests.conftest import FIXTURES

TRIPS = FIXTURES / "fhvhv_2026-07_sample.parquet"
ZONES = FIXTURES / "taxi_zone_lookup.csv"
MANIFEST = FIXTURES / "SOURCES.json"
# Every trip of the fixture falls on 2026-07-01 (Uber HV0003: 1000, Lyft HV0005: 1000).
DELETE = (
    "DELETE FROM tlc.trips WHERE hvfhs_license_num = 'HV0003' "
    "AND pickup_datetime::date = '2026-07-01'"
)


@pytest.fixture
def loaded(sf: Any) -> Any:
    warehouse.load(sf, TRIPS, ZONES, MANIFEST)
    return sf


@pytest.fixture
def control(tlc_db: psycopg.Connection) -> psycopg.Connection:
    guard.install(tlc_db)
    snapshot.install(tlc_db)
    return tlc_db


def scalar(conn: Any, statement: str) -> Any:
    cur = conn.cursor()
    cur.execute(statement)
    return cur.fetchone()[0]


def approve(control: psycopg.Connection, sql: str) -> str:
    guard.request_approval(control, sql, "write")
    digest = guard.statement_hash(sql)
    guard.approve(control, digest, "tester")
    return digest


def trips(sf: Any) -> int:
    return int(scalar(sf, "SELECT COUNT(*) FROM TLC.TRIPS"))


def uber_rows(sf: Any) -> list[Any]:
    _, rows, _ = metrics.query_snowflake(
        sf, ["trips"], ["company"], date(2026, 7, 1), date(2026, 7, 2)
    )
    return [r for r in rows if r[0] == "HV0003"]


def used(control: psycopg.Connection, digest: str) -> bool:
    row = control.execute(
        "SELECT used_at IS NOT NULL FROM sda.approvals WHERE sha256 = %s", (digest,)
    ).fetchone()
    assert row is not None
    return bool(row[0])


def snapshots(control: psycopg.Connection) -> list[Any]:
    return control.execute(
        "SELECT source_table, snapshot_table, row_count, warehouse, sha256 "
        "FROM sda.snapshots ORDER BY id"
    ).fetchall()


# --- criterion 1: what runs and what is refused --------------------------------------------------


def test_tables_touched_names_each_target() -> None:
    assert sfwrites.tables_touched("delete from trips where true") == ["TLC.TRIPS"]
    assert sfwrites.tables_touched("INSERT INTO tlc.zones SELECT * FROM tlc.zones") == ["TLC.ZONES"]
    assert sfwrites.tables_touched("UPDATE tlc.trips SET tips = 0 WHERE true") == ["TLC.TRIPS"]
    assert sfwrites.tables_touched("TRUNCATE TABLE tlc.daily") == ["TLC.DAILY"]
    assert sfwrites.tables_touched("DROP TABLE IF EXISTS tlc.trips") == ["TLC.TRIPS"]
    assert sfwrites.tables_touched("ALTER TABLE tlc.trips ADD COLUMN extra INTEGER") == [
        "TLC.TRIPS"
    ]
    assert sfwrites.tables_touched("CREATE TABLE tlc.x (a INTEGER)") == ["TLC.X"]
    assert sfwrites.tables_touched(
        "MERGE INTO tlc.zones z USING tlc.zones s ON z.locationid = s.locationid "
        "WHEN MATCHED THEN DELETE"
    ) == ["TLC.ZONES"]
    assert sfwrites.tables_touched("DROP TABLE other.t") == ["OTHER.T"]
    assert sfwrites.tables_touched("DROP DATABASE sda") == []


@pytest.mark.parametrize(
    "sql",
    [
        "DROP DATABASE SDA",
        "DROP SCHEMA TLC",
        "GRANT SELECT ON TABLE TLC.TRIPS TO ROLE PUBLIC",
        "DROP ROW ACCESS POLICY TLC.COMPANY_ROWS",
        "ALTER SESSION SET QUERY_TAG = 'x'",
        "USE ROLE SDA_UBER",
        "SET a = 1",
        "UNSET a",
        "CREATE WAREHOUSE w",
        "CREATE ROLE r",
        "DROP TABLE other_schema.t",
    ],
)
def test_an_approved_statement_that_is_not_a_tlc_table_is_refused(
    loaded: Any, control: psycopg.Connection, sql: str
) -> None:
    digest = approve(control, sql)
    with pytest.raises(guard.Refused) as err:
        sfwrites.run_approved(loaded, control, sql)
    assert err.value.reason in ("session_change", "not_a_tlc_table")
    assert not used(control, digest)
    assert (
        scalar(loaded, "SELECT COUNT(*) FROM INFORMATION_SCHEMA.SCHEMATA WHERE SCHEMA_NAME = 'TLC'")
        == 1
    )
    assert trips(loaded) == 2000
    assert snapshots(control) == []


@pytest.mark.parametrize(
    "sql",
    [
        "ALTER TABLE TLC.TRIPS DROP ROW ACCESS POLICY TLC.COMPANY_ROWS",
        "ALTER TABLE TLC.TRIPS ADD ROW ACCESS POLICY TLC.COMPANY_ROWS ON (HVFHS_LICENSE_NUM)",
        "ALTER TABLE TLC.TRIPS ALTER COLUMN TIPS SET MASKING POLICY TLC.M",
        "ALTER TABLE TLC.TRIPS RENAME TO OTHER.T",
        "ALTER TABLE TLC.TRIPS SWAP WITH TLC.ZONES",
        "ALTER TABLE TLC.TRIPS SET TAG X = 'y'",
    ],
)
def test_alter_table_other_than_columns_is_refused(
    loaded: Any, control: psycopg.Connection, sql: str
) -> None:
    assert sfwrites.tables_touched(sql) == []
    digest = approve(control, sql)
    with pytest.raises(guard.Refused) as err:
        sfwrites.run_approved(loaded, control, sql)
    assert err.value.reason == "not_a_tlc_table"
    assert not used(control, digest)
    assert trips(loaded) == 2000
    assert snapshots(control) == []


def test_create_or_replace_table_is_refused(loaded: Any, control: psycopg.Connection) -> None:
    sql = "CREATE OR REPLACE TABLE TLC.TRIPS AS SELECT * FROM TLC.TRIPS"
    assert sfwrites.tables_touched(sql) == []
    digest = approve(control, sql)
    with pytest.raises(guard.Refused) as err:
        sfwrites.run_approved(loaded, control, sql)
    assert err.value.reason == "not_a_tlc_table"
    assert not used(control, digest)
    assert trips(loaded) == 2000
    assert snapshots(control) == []
    assert sfwrites.tables_touched("CREATE TABLE TLC.NEWT (A INTEGER)") == ["TLC.NEWT"]


def test_alter_table_column_actions_are_still_touched() -> None:
    for sql in (
        "ALTER TABLE tlc.trips ADD COLUMN extra INTEGER",
        "ALTER TABLE tlc.trips DROP COLUMN tips",
        "ALTER TABLE tlc.trips ALTER COLUMN tips SET DATA TYPE VARCHAR",
    ):
        assert sfwrites.tables_touched(sql) == ["TLC.TRIPS"]


def test_refusal_reasons(loaded: Any, control: psycopg.Connection) -> None:
    reasons = {}
    for sql in (
        "DROP DATABASE SDA",
        "DROP SCHEMA TLC",
        "GRANT SELECT ON TABLE TLC.TRIPS TO ROLE PUBLIC",
        "DROP ROW ACCESS POLICY TLC.COMPANY_ROWS",
        "ALTER SESSION SET QUERY_TAG = 'x'",
        "USE ROLE X",
        "SET a = 1",
        "UNSET a",
    ):
        approve(control, sql)
        with pytest.raises(guard.Refused) as err:
            sfwrites.run_approved(loaded, control, sql)
        reasons[sql] = err.value.reason
    assert [r for r in reasons.values() if r == "session_change"] == ["session_change"] * 4
    assert reasons["DROP DATABASE SDA"] == "not_a_tlc_table"
    assert reasons["DROP SCHEMA TLC"] == "not_a_tlc_table"
    assert reasons["GRANT SELECT ON TABLE TLC.TRIPS TO ROLE PUBLIC"] == "not_a_tlc_table"
    assert reasons["DROP ROW ACCESS POLICY TLC.COMPANY_ROWS"] == "not_a_tlc_table"


def test_unapproved_and_changed_statements_are_not_approved(
    loaded: Any, control: psycopg.Connection
) -> None:
    approve(control, DELETE)
    with pytest.raises(guard.Refused) as err:
        sfwrites.run_approved(loaded, control, "DELETE FROM tlc.trips")
    assert err.value.reason == "not_approved"
    with pytest.raises(guard.Refused) as err:
        sfwrites.run_approved(loaded, control, DELETE.replace("HV0003", "HV0004"))
    assert err.value.reason == "not_approved"
    assert trips(loaded) == 2000
    assert snapshots(control) == []


def test_lock_approval_returns_the_id_or_refuses(control: psycopg.Connection) -> None:
    digest = approve(control, DELETE)
    with control.transaction():
        found = guard.lock_approval(control, digest)
    row = control.execute("SELECT id FROM sda.approvals WHERE sha256 = %s", (digest,)).fetchone()
    assert row == (found,)
    with control.transaction(), pytest.raises(guard.Refused) as err:
        guard.lock_approval(control, "0" * 64)
    assert err.value.reason == "not_approved"


# --- criterion 2: clone first, then run -----------------------------------------------------------


def test_delete_runs_after_a_clone_and_is_recorded(
    loaded: Any, control: psycopg.Connection
) -> None:
    digest = approve(control, DELETE)
    assert len(uber_rows(loaded)) == 1  # the metric has the day before
    assert sfwrites.run_approved(loaded, control, DELETE) == 1000
    assert trips(loaded) == 1000
    assert uber_rows(loaded) == []  # daily was rebuilt
    name = f"TRIPS_{digest[:12].upper()}_1"
    assert scalar(loaded, f"SELECT COUNT(*) FROM SDA_SNAPSHOTS.{name}") == 2000
    assert snapshots(control) == [("TLC.TRIPS", name, 2000, "snowflake", digest)]
    assert used(control, digest)
    with pytest.raises(guard.Refused) as err:
        sfwrites.run_approved(loaded, control, DELETE)
    assert err.value.reason == "not_approved"
    assert len(snapshots(control)) == 1


def test_a_failing_statement_leaves_the_approval_unused(
    loaded: Any, control: psycopg.Connection
) -> None:
    sql = "UPDATE tlc.trips SET no_such_column = 1 WHERE true"
    digest = approve(control, sql)
    with pytest.raises(snowflake.connector.errors.ProgrammingError):
        sfwrites.run_approved(loaded, control, sql)
    assert not used(control, digest)
    assert snapshots(control) == []
    assert trips(loaded) == 2000
    assert uber_rows(loaded) != []


def test_a_missing_table_is_refused_unless_if_exists(
    loaded: Any, control: psycopg.Connection
) -> None:
    gone = "DELETE FROM tlc.nowhere WHERE true"
    digest = approve(control, gone)
    with pytest.raises(guard.Refused) as err:
        sfwrites.run_approved(loaded, control, gone)
    assert err.value.reason == "no_such_table"
    assert not used(control, digest)
    quiet = "DROP TABLE IF EXISTS tlc.nowhere"
    approve(control, quiet)
    assert sfwrites.run_approved(loaded, control, quiet) == 0
    assert snapshots(control) == []


def test_clone_numbers_start_at_one_and_take_the_first_free(
    loaded: Any, control: psycopg.Connection
) -> None:
    sql = "UPDATE tlc.zones SET borough = borough WHERE true"
    digest = approve(control, sql)
    loaded.cursor().execute("CREATE SCHEMA IF NOT EXISTS SDA_SNAPSHOTS")
    taken = f"ZONES_{digest[:12].upper()}_1"
    loaded.cursor().execute(f"CREATE TABLE SDA_SNAPSHOTS.{taken} (a INTEGER)")
    assert sfwrites.run_approved(loaded, control, sql) == 265
    assert [r[1] for r in snapshots(control)] == [f"ZONES_{digest[:12].upper()}_2"]


def test_other_statements_count_zero(loaded: Any, control: psycopg.Connection) -> None:
    sql = "ALTER TABLE tlc.zones ADD COLUMN extra INTEGER"
    approve(control, sql)
    assert sfwrites.run_approved(loaded, control, sql) == 0
    assert len(snapshots(control)) == 1


# --- criterion 3: restore ------------------------------------------------------------------------


def test_restore_brings_the_rows_and_the_metric_back(
    loaded: Any, control: psycopg.Connection
) -> None:
    approve(control, DELETE)
    sfwrites.run_approved(loaded, control, DELETE)
    assert uber_rows(loaded) == []
    config = warehouse.Config("acct", Path("/k"))
    assert sfwrites.restore(loaded, control, 1, config) == 2000
    assert trips(loaded) == 2000
    assert len(uber_rows(loaded)) == 1


def test_restore_of_a_dropped_table_clones_it_back_and_applies_security(
    loaded: Any, control: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    sql = "DROP TABLE tlc.trips"
    approve(control, sql)
    assert sfwrites.run_approved(loaded, control, sql) == 0
    assert (
        scalar(loaded, "SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_NAME = 'TRIPS'")
        == 0
    )
    calls: list[Any] = []
    monkeypatch.setattr(warehouse, "apply_security", lambda conn, config: calls.append(config))
    config = warehouse.Config("acct", Path("/k"))
    assert sfwrites.restore(loaded, control, 1, config) == 2000
    assert trips(loaded) == 2000
    assert calls == [config]


def test_restore_refuses_a_table_that_gained_columns(
    loaded: Any, control: psycopg.Connection
) -> None:
    approve(control, DELETE)
    sfwrites.run_approved(loaded, control, DELETE)
    loaded.cursor().execute("ALTER TABLE tlc.trips ADD COLUMN extra INTEGER")
    config = warehouse.Config("acct", Path("/k"))
    with pytest.raises(snapshot.RestoreRefused, match="EXTRA"):
        sfwrites.restore(loaded, control, 1, config)
    assert trips(loaded) == 1000  # nothing was truncated


def test_restore_refuses_a_missing_or_postgres_snapshot(
    loaded: Any, control: psycopg.Connection
) -> None:
    config = warehouse.Config("acct", Path("/k"))
    with pytest.raises(snapshot.RestoreRefused):
        sfwrites.restore(loaded, control, 99, config)
    control.execute(
        "INSERT INTO sda.snapshots (sha256, source_table, snapshot_table, row_count) "
        "VALUES ('a', 'tlc.trips', 'x', 1)"
    )
    row = control.execute("SELECT id, warehouse FROM sda.snapshots").fetchone()
    assert row is not None
    assert row[1] == "postgres"
    with pytest.raises(snapshot.RestoreRefused, match="postgres"):
        sfwrites.restore(loaded, control, row[0], config)


def test_install_adds_the_warehouse_column_to_an_old_table(pg: psycopg.Connection) -> None:
    pg.execute("CREATE SCHEMA sda")
    pg.execute(
        "CREATE TABLE sda.snapshots (id bigserial PRIMARY KEY, sha256 text NOT NULL, "
        "source_table text NOT NULL, snapshot_table text NOT NULL, row_count bigint NOT NULL, "
        "taken_at timestamptz NOT NULL DEFAULT now(), ddl text)"
    )
    pg.execute(
        "INSERT INTO sda.snapshots (sha256, source_table, snapshot_table, row_count) "
        "VALUES ('a', 'tlc.trips', 't', 1)"
    )
    snapshot.install(pg)
    snapshot.install(pg)
    assert pg.execute("SELECT warehouse FROM sda.snapshots").fetchall() == [("postgres",)]


# --- criterion 4: commands -----------------------------------------------------------------------


def test_commands_run_on_snowflake(
    loaded: Any,
    control: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SDA_SF_ACCOUNT", "acct")
    dsn = control.info.dsn
    digest = approve(control, DELETE)
    capsys.readouterr()
    assert cli.main(["run-approved", digest, "--warehouse", "snowflake", "--dsn", dsn]) == 0
    assert "rows: 1000" in capsys.readouterr().out
    assert trips(loaded) == 1000
    assert cli.main(["snapshots", "--dsn", dsn]) == 0
    line = capsys.readouterr().out
    assert "TLC.TRIPS" in line
    assert "2000 rows" in line
    assert line.rstrip().endswith("snowflake")
    assert cli.main(["restore", "1", "--warehouse", "snowflake", "--dsn", dsn]) == 0
    assert "restored 2000 rows" in capsys.readouterr().out
    assert trips(loaded) == 2000
    assert cli.main(["run-approved", digest, "--warehouse", "snowflake", "--dsn", dsn]) == 1
    assert "no approved, unused request" in capsys.readouterr().err


def test_command_refuses_an_approved_database_drop(
    loaded: Any,
    control: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SDA_SF_ACCOUNT", "acct")
    digest = approve(control, "DROP DATABASE SDA")
    capsys.readouterr()
    code = cli.main(["run-approved", digest, "--warehouse", "snowflake", "--dsn", control.info.dsn])
    assert code == 1
    assert "not_a_tlc_table" in capsys.readouterr().err
    assert trips(loaded) == 2000
