"""The tests' Postgres supports what M's safety layer stands on: roles and row-level security."""

import psycopg
import pytest


def test_server_answers(pg: psycopg.Connection) -> None:
    version = pg.execute("SHOW server_version_num").fetchone()
    assert version is not None and int(version[0]) >= 160000


def test_row_level_security_and_read_only_role(pg: psycopg.Connection) -> None:
    pg.execute("CREATE TABLE trips (licence text, fare numeric)")
    pg.execute("INSERT INTO trips VALUES ('HV0003', 10), ('HV0005', 20)")
    pg.execute("ALTER TABLE trips ENABLE ROW LEVEL SECURITY")
    pg.execute("DROP ROLE IF EXISTS probe_reader")
    pg.execute("CREATE ROLE probe_reader")
    pg.execute("GRANT SELECT ON trips TO probe_reader")
    pg.execute(
        "CREATE POLICY one_company ON trips FOR SELECT TO probe_reader "
        "USING (licence = current_setting('app.licence'))"
    )
    try:
        pg.execute("SET ROLE probe_reader")
        pg.execute("SET app.licence = 'HV0003'")
        assert pg.execute("SELECT licence, fare FROM trips").fetchall() == [("HV0003", 10)]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            pg.execute("DELETE FROM trips")
    finally:
        pg.execute("RESET ROLE")
        pg.execute("DROP OWNED BY probe_reader")
        pg.execute("DROP ROLE probe_reader")
