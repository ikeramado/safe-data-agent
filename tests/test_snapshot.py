"""Snapshots before approved writes, and their restore, against real Postgres."""

import psycopg
import pytest

from safe_data_agent import guard, security, snapshot

TABLE_CASES = [
    ("DELETE FROM tlc.trips WHERE hvfhs_license_num = 'HV0005'", ["tlc.trips"]),
    ("UPDATE tlc.zones SET borough = 'x' WHERE location_id = 1", ["tlc.zones"]),
    ("TRUNCATE tlc.trips, tlc.zones", ["tlc.trips", "tlc.zones"]),
    ("DROP TABLE tlc.zones", ["tlc.zones"]),
    ("DROP TABLE IF EXISTS tlc.zones, tlc.trips", ["tlc.zones", "tlc.trips"]),
    ("INSERT INTO tlc.zones SELECT * FROM tlc.zones", ["tlc.zones"]),
    ("ALTER TABLE tlc.trips ADD COLUMN x int", ["tlc.trips"]),
    ("DELETE FROM trips WHERE true", ["trips"]),
    ("GRANT SELECT ON tlc.trips TO sda_uber", []),
    ("REVOKE SELECT ON tlc.trips FROM sda_uber", []),
    ("CREATE ROLE evil", []),
    ("ALTER ROLE sda_uber SET statement_timeout = '1s'", []),
    ("SET row_security = off", []),
]


@pytest.mark.parametrize(("sql", "tables"), TABLE_CASES)
def test_tables_touched(sql: str, tables: list[str]) -> None:
    assert snapshot.tables_touched(sql) == tables


@pytest.fixture
def guarded(tlc_db: psycopg.Connection) -> psycopg.Connection:
    security.apply(tlc_db)
    guard.install(tlc_db)
    return tlc_db


def _approve_and_run(conn: psycopg.Connection, sql: str) -> int:
    digest = guard.submit(conn, conn, sql)["sha256"]
    guard.approve(conn, digest, "alice")
    return guard.run_approved(conn, sql)


def _snapshots(conn: psycopg.Connection) -> list[tuple]:
    return conn.execute(
        "SELECT id, sha256, source_table, snapshot_table, row_count FROM sda.snapshots ORDER BY id"
    ).fetchall()


def _sums(conn: psycopg.Connection, table: str) -> tuple:
    cols = [
        r[0]
        for r in conn.execute(
            "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 "
            "AND NOT attisdropped ORDER BY attnum",
            (table,),
        ).fetchall()
    ]
    parts = ", ".join(f'count(*), count("{c}"), sum(hashtext("{c}"::text))' for c in cols)
    row = conn.execute(f"SELECT {parts} FROM {table}").fetchone()  # type: ignore[call-overload]
    assert row is not None
    return row


def _numeric_sums(conn: psycopg.Connection, table: str) -> tuple:
    cols = [
        r[0]
        for r in conn.execute(
            "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 "
            "AND NOT attisdropped AND atttypid IN ('int4'::regtype, 'int8'::regtype, "
            "'float8'::regtype, 'numeric'::regtype) ORDER BY attnum",
            (table,),
        ).fetchall()
    ]
    parts = ", ".join(f'sum("{c}")' for c in cols)
    row = conn.execute(f"SELECT count(*), {parts} FROM {table}").fetchone()  # type: ignore[call-overload]
    assert row is not None
    return row


def test_install_twice_and_privileges(guarded: psycopg.Connection) -> None:
    snapshot.install(guarded)
    snapshot.install(guarded)
    guard.install(guarded)
    assert guarded.execute(
        "SELECT count(*) FROM pg_namespace WHERE nspname = 'sda_snapshots'"
    ).fetchone() == (1,)
    assert _snapshots(guarded) == []
    _approve_and_run(guarded, "DELETE FROM tlc.zones WHERE location_id = 1")
    (copy,) = guarded.execute("SELECT snapshot_table FROM sda.snapshots").fetchone()  # type: ignore[misc]
    dsn = f"postgresql://postgres@{guarded.info.host}:{guarded.info.port}/{guarded.info.dbname}"
    with psycopg.connect(security.dsn_for(dsn, "uber"), autocommit=True) as uber:
        uber.execute("SET default_transaction_read_only = off")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            uber.execute(f'SELECT * FROM sda_snapshots."{copy}"')  # type: ignore[call-overload]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            uber.execute(f'DROP TABLE sda_snapshots."{copy}"')  # type: ignore[call-overload]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            uber.execute("SELECT * FROM sda.snapshots")
    reader = guarded.execute(
        "SELECT has_schema_privilege('sda_reader', 'sda_snapshots', 'USAGE')"
    ).fetchone()
    assert reader == (False,)


def test_approved_delete_snapshots_all_rows(guarded: psycopg.Connection) -> None:
    sql = "DELETE FROM tlc.trips WHERE hvfhs_license_num = 'HV0005'"
    before = _numeric_sums(guarded, "tlc.trips")
    assert before[0] == 2000
    deleted = _approve_and_run(guarded, sql)
    assert deleted > 0
    digest = guard.statement_hash(sql)
    snaps = _snapshots(guarded)
    assert len(snaps) == 1
    _, sha, source, copy, count = snaps[0]
    assert (sha, source, count) == (digest, "tlc.trips", 2000)
    assert copy == f"trips__{digest[:12]}"
    assert _numeric_sums(guarded, f'sda_snapshots."{copy}"') == before
    ddl = guarded.execute("SELECT ddl FROM sda.snapshots").fetchone()
    assert ddl is not None and "CREATE TABLE tlc.trips" in ddl[0]
    assert "CREATE POLICY company_licence" in ddl[0] and "FORCE ROW LEVEL SECURITY" in ddl[0]


def test_statement_without_tables_records_nothing(guarded: psycopg.Connection) -> None:
    _approve_and_run(guarded, "GRANT SELECT ON tlc.zones TO sda_uber")
    assert _snapshots(guarded) == []
    assert guarded.execute(
        "SELECT count(*) FROM sda.approvals WHERE used_at IS NOT NULL"
    ).fetchone() == (1,)


def test_failed_snapshot_rolls_back_and_statement_does_not_run(
    guarded: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(conn: psycopg.Connection, table: str) -> str:
        raise OSError("no space left on device")

    monkeypatch.setattr(snapshot, "_ddl", broken)
    sql = "DELETE FROM tlc.zones WHERE true"
    before = _numeric_sums(guarded, "tlc.zones")
    digest = guard.submit(guarded, guarded, sql)["sha256"]
    guard.approve(guarded, digest, "alice")
    with pytest.raises(OSError):
        guard.run_approved(guarded, sql)
    assert _numeric_sums(guarded, "tlc.zones") == before
    assert _snapshots(guarded) == []
    assert guarded.execute(
        "SELECT count(*) FROM pg_tables WHERE schemaname = 'sda_snapshots'"
    ).fetchone() == (0,)
    assert guarded.execute("SELECT used_at IS NULL FROM sda.approvals").fetchone() == (True,)


def test_restore_dropped_zones_and_truncated_trips(guarded: psycopg.Connection) -> None:
    zones, trips = _numeric_sums(guarded, "tlc.zones"), _numeric_sums(guarded, "tlc.trips")
    zone_text, trip_text = _sums(guarded, "tlc.zones"), _sums(guarded, "tlc.trips")
    _approve_and_run(guarded, "DROP TABLE tlc.zones")
    _approve_and_run(guarded, "TRUNCATE tlc.trips")
    assert _numeric_sums(guarded, "tlc.trips")[0] == 0
    ids = {src: i for i, _, src, _, _ in _snapshots(guarded)}
    assert snapshot.restore(guarded, ids["tlc.zones"]) == zones[0]
    assert snapshot.restore(guarded, ids["tlc.trips"]) == trips[0]
    assert _numeric_sums(guarded, "tlc.zones") == zones
    assert _numeric_sums(guarded, "tlc.trips") == trips
    assert _sums(guarded, "tlc.zones") == zone_text
    assert _sums(guarded, "tlc.trips") == trip_text


def test_restore_dropped_trips_brings_back_rls_policy_comments(
    guarded: psycopg.Connection,
) -> None:
    comments = guarded.execute(
        "SELECT a.attname, col_description(a.attrelid, a.attnum) FROM pg_attribute a "
        "WHERE a.attrelid = 'tlc.trips'::regclass AND a.attnum > 0 AND NOT a.attisdropped "
        "ORDER BY a.attnum"
    ).fetchall()
    assert all(c for _, c in comments)
    table_comment = guarded.execute("SELECT obj_description('tlc.trips'::regclass)").fetchone()
    _approve_and_run(guarded, "DROP TABLE tlc.trips")
    assert guarded.execute("SELECT to_regclass('tlc.trips')").fetchone() == (None,)
    ((snap_id, *_),) = _snapshots(guarded)
    assert snapshot.restore(guarded, snap_id) == 2000
    assert guarded.execute(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE oid = 'tlc.trips'::regclass"
    ).fetchone() == (True, True)
    assert guarded.execute(
        "SELECT policyname FROM pg_policies WHERE tablename = 'trips'"
    ).fetchall() == [("company_licence",)]
    assert (
        guarded.execute(
            "SELECT a.attname, col_description(a.attrelid, a.attnum) FROM pg_attribute a "
            "WHERE a.attrelid = 'tlc.trips'::regclass AND a.attnum > 0 AND NOT a.attisdropped "
            "ORDER BY a.attnum"
        ).fetchall()
        == comments
    )
    assert (
        guarded.execute("SELECT obj_description('tlc.trips'::regclass)").fetchone() == table_comment
    )
    dsn = f"postgresql://postgres@{guarded.info.host}:{guarded.info.port}/{guarded.info.dbname}"
    with psycopg.connect(security.dsn_for(dsn, "uber"), autocommit=True) as uber:
        assert uber.execute("SELECT count(*) FROM tlc.trips").fetchone() == (1000,)
        assert uber.execute(
            "SELECT count(DISTINCT hvfhs_license_num) FROM tlc.trips"
        ).fetchone() == (1,)


def test_restore_refuses_table_with_new_columns(guarded: psycopg.Connection) -> None:
    _approve_and_run(guarded, "DELETE FROM tlc.zones WHERE location_id = 1")
    guarded.execute("ALTER TABLE tlc.zones ADD COLUMN extra_one int, ADD COLUMN extra_two int")
    rows = guarded.execute("SELECT count(*) FROM tlc.zones").fetchone()
    ((snap_id, *_),) = _snapshots(guarded)
    with pytest.raises(snapshot.RestoreRefused) as err:
        snapshot.restore(guarded, snap_id)
    assert "extra_one" in str(err.value) and "extra_two" in str(err.value)
    assert guarded.execute("SELECT count(*) FROM tlc.zones").fetchone() == rows


def test_unqualified_name_is_snapshotted_through_search_path(guarded: psycopg.Connection) -> None:
    guarded.execute("SET search_path = tlc, public")
    _approve_and_run(guarded, "DELETE FROM zones WHERE location_id = 1")
    ((_, _, source, _, count),) = _snapshots(guarded)
    assert source == "tlc.zones" and count > 1


def test_unknown_table_stops_the_statement(guarded: psycopg.Connection) -> None:
    sql = "DELETE FROM nowhere.ghost"
    digest = guard.submit(guarded, guarded, sql)["sha256"]
    guard.approve(guarded, digest, "alice")
    with pytest.raises(psycopg.errors.UndefinedTable, match="cannot snapshot"):
        guard.run_approved(guarded, sql)
    assert guarded.execute("SELECT used_at IS NULL FROM sda.approvals").fetchone() == (True,)


def test_same_table_name_in_two_schemas(guarded: psycopg.Connection) -> None:
    guarded.execute("CREATE SCHEMA other")
    guarded.execute("CREATE TABLE other.zones AS SELECT * FROM tlc.zones LIMIT 3")
    _approve_and_run(guarded, "TRUNCATE tlc.zones, other.zones")
    snaps = _snapshots(guarded)
    assert sorted(s[2] for s in snaps) == ["other.zones", "tlc.zones"]
    assert len({s[3] for s in snaps}) == 2


def test_restore_leaves_session_settings_alone(guarded: psycopg.Connection) -> None:
    names = (
        "statement_timeout",
        "lock_timeout",
        "row_security",
        "client_min_messages",
        "search_path",
    )
    before = [guarded.execute("SELECT current_setting(%s)", (n,)).fetchone() for n in names]
    _approve_and_run(guarded, "DROP TABLE tlc.zones")
    ((snap_id, *_),) = _snapshots(guarded)
    snapshot.restore(guarded, snap_id)
    after = [guarded.execute("SELECT current_setting(%s)", (n,)).fetchone() for n in names]
    assert after == before


@pytest.mark.parametrize(
    "sql",
    ["DROP TABLE IF EXISTS tlc.gone", "ALTER TABLE IF EXISTS tlc.gone ADD COLUMN x int"],
)
def test_if_exists_on_missing_table_runs_and_does_nothing(
    guarded: psycopg.Connection, sql: str
) -> None:
    _approve_and_run(guarded, sql)
    assert _snapshots(guarded) == []
    assert guarded.execute(
        "SELECT count(*) FROM sda.approvals WHERE used_at IS NOT NULL"
    ).fetchone() == (1,)


def test_if_exists_still_snapshots_the_tables_that_exist(guarded: psycopg.Connection) -> None:
    _approve_and_run(guarded, "DROP TABLE IF EXISTS tlc.gone, tlc.zones")
    assert [s[2] for s in _snapshots(guarded)] == ["tlc.zones"]


def test_restore_dropped_table_moves_identity_and_serial_sequences(
    guarded: psycopg.Connection,
) -> None:
    guarded.execute(
        "CREATE TABLE tlc.seqs (id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, n serial, v text)"
    )
    guarded.execute("INSERT INTO tlc.seqs (v) SELECT 'x' FROM generate_series(1, 5)")
    _approve_and_run(guarded, "DROP TABLE tlc.seqs")
    ((snap_id, *_),) = _snapshots(guarded)
    assert snapshot.restore(guarded, snap_id) == 5
    guarded.execute("INSERT INTO tlc.seqs (v) VALUES ('new')")
    assert guarded.execute("SELECT max(id), max(n), count(*) FROM tlc.seqs").fetchone() == (
        6,
        6,
        6,
    )


def test_restore_table_with_generated_column(guarded: psycopg.Connection) -> None:
    guarded.execute("CREATE TABLE tlc.gen (a int, b int GENERATED ALWAYS AS (a * 2) STORED)")
    guarded.execute("INSERT INTO tlc.gen (a) VALUES (1), (2), (3)")
    _approve_and_run(guarded, "DROP TABLE tlc.gen")
    ((snap_id, *_),) = _snapshots(guarded)
    assert snapshot.restore(guarded, snap_id) == 3
    assert guarded.execute("SELECT sum(a), sum(b) FROM tlc.gen").fetchone() == (6, 12)


@pytest.mark.parametrize(
    "sql",
    [
        "DO $$ BEGIN DELETE FROM tlc.zones; END $$",
        "CALL some_proc()",
        "DROP SCHEMA tlc CASCADE",
    ],
)
def test_statement_with_unnamed_tables_is_refused_and_does_not_run(
    guarded: psycopg.Connection, sql: str
) -> None:
    before = _numeric_sums(guarded, "tlc.zones")
    digest = guard.submit(guarded, guarded, sql)["sha256"]
    guard.approve(guarded, digest, "alice")
    with pytest.raises(snapshot.Unsnapshottable):
        guard.run_approved(guarded, sql)
    assert _numeric_sums(guarded, "tlc.zones") == before
    assert _snapshots(guarded) == []
    assert guarded.execute("SELECT used_at IS NULL FROM sda.approvals").fetchone() == (True,)


@pytest.mark.parametrize(
    "sql",
    ["TRUNCATE tlc.parent CASCADE", "DELETE FROM tlc.parent WHERE true"],
)
def test_cascading_statement_snapshots_the_referencing_table(
    guarded: psycopg.Connection, sql: str
) -> None:
    guarded.execute("CREATE TABLE tlc.parent (id int PRIMARY KEY)")
    guarded.execute(
        "CREATE TABLE tlc.child (id int PRIMARY KEY, "
        "zone int REFERENCES tlc.parent (id) ON DELETE CASCADE)"
    )
    guarded.execute("INSERT INTO tlc.parent SELECT g FROM generate_series(1, 5) g")
    guarded.execute("INSERT INTO tlc.child SELECT id, id FROM tlc.parent")
    before = _numeric_sums(guarded, "tlc.child")
    _approve_and_run(guarded, sql)
    assert guarded.execute("SELECT count(*) FROM tlc.child").fetchone() == (0,)
    by_source = {s[2]: s for s in _snapshots(guarded)}
    assert set(by_source) == {"tlc.parent", "tlc.child"}
    copy = by_source["tlc.child"][3]
    assert _numeric_sums(guarded, f'sda_snapshots."{copy}"') == before
    assert by_source["tlc.child"][4] == 5


def test_restore_refuses_table_that_lost_columns(guarded: psycopg.Connection) -> None:
    _approve_and_run(guarded, "DELETE FROM tlc.zones WHERE location_id = 1")
    guarded.execute("ALTER TABLE tlc.zones DROP COLUMN borough")
    ((snap_id, *_),) = _snapshots(guarded)
    with pytest.raises(snapshot.RestoreRefused, match="borough"):
        snapshot.restore(guarded, snap_id)
