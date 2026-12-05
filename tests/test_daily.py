"""tlc.daily: the governed metrics' table, kept equal to the trips."""

from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal

import psycopg
import pytest

from safe_data_agent import guard, load, metrics, readiness, security, snapshot

ALL = list(metrics.METRICS)
GROUPS: list[list[str]] = [[], *([d] for d in metrics.DIMENSIONS)]


def _dsn(conn: psycopg.Connection) -> str:
    i = conn.info
    return f"postgresql://postgres@{i.host}:{i.port}/{i.dbname}"


def _as(conn: psycopg.Connection, company: str) -> psycopg.Connection:
    return psycopg.connect(security.dsn_for(_dsn(conn), company), autocommit=True)


@pytest.fixture
def optimized(tlc_db: psycopg.Connection) -> psycopg.Connection:
    """The fixture loaded the way `sda load` leaves it: optimized, then secured."""
    load.optimize(tlc_db)
    security.apply(tlc_db)
    return tlc_db


@pytest.fixture
def uber(optimized: psycopg.Connection) -> Iterator[psycopg.Connection]:
    with _as(optimized, "uber") as conn:
        yield conn


def _one(conn: psycopg.Connection, query: str) -> tuple:
    row = conn.execute(query).fetchone()  # type: ignore[call-overload]
    assert row is not None
    return row


def _same(a: object, b: object) -> bool:
    if a is None or b is None:
        return a is b
    if type(a) is not type(b):  # the answer's JSON type must not change with the source
        return False
    if isinstance(a, int):  # counts exactly
        return a == b
    if isinstance(a, float | Decimal):
        x, y = float(a), float(b)
        return abs(x - y) <= 1e-9 * max(abs(x), abs(y))
    return a == b


def _rows(conn: psycopg.Connection, source: str, group_by: list[str], rng: tuple | None) -> list:
    df, dt = rng or (None, None)  # a range is (from inclusive, to exclusive), either may be None
    statement, params = metrics.build(ALL, group_by, df, dt, source)
    return conn.execute(statement, params).fetchall()


def test_refresh_row_count_is_the_distinct_groups(tlc_db: psycopg.Connection) -> None:
    assert _one(tlc_db, "SELECT to_regclass('tlc.daily')") == (None,)
    metrics.refresh_daily(tlc_db)
    want = _one(
        tlc_db,
        "SELECT count(*) FROM (SELECT DISTINCT hvfhs_license_num, pickup_datetime::date, "
        "pu_location_id FROM tlc.trips) d",
    )[0]
    assert want > 100
    assert _one(tlc_db, "SELECT count(*) FROM tlc.daily") == (want,)
    assert _one(tlc_db, "SELECT sum(trips) FROM tlc.daily") == (2000,)
    assert _one(tlc_db, "SELECT reltuples FROM pg_class WHERE oid = 'tlc.daily'::regclass") == (
        want,
    )  # ANALYZE ran
    metrics.refresh_daily(tlc_db)  # a second refresh empties and refills, never doubles
    assert _one(tlc_db, "SELECT count(*) FROM tlc.daily") == (want,)


def test_refresh_keeps_the_table_and_its_policy(optimized: psycopg.Connection) -> None:
    oid = _one(optimized, "SELECT 'tlc.daily'::regclass::oid")
    assert _one(optimized, "SELECT count(*) FROM pg_policies WHERE tablename = 'daily'") == (1,)
    metrics.refresh_daily(optimized)
    assert _one(optimized, "SELECT 'tlc.daily'::regclass::oid") == oid
    assert _one(optimized, "SELECT count(*) FROM pg_policies WHERE tablename = 'daily'") == (1,)


def test_refresh_needs_a_role_that_reads_every_row(optimized: psycopg.Connection) -> None:
    with _as(optimized, "uber") as agent, pytest.raises(metrics.MetricError, match="BYPASSRLS"):
        metrics.refresh_daily(agent)


def test_refresh_runs_inside_the_open_transaction(tlc_db: psycopg.Connection) -> None:
    metrics.refresh_daily(tlc_db)
    with pytest.raises(RuntimeError, match="boom"), tlc_db.transaction():
        tlc_db.execute("DELETE FROM tlc.trips")
        metrics.refresh_daily(tlc_db)
        assert _one(tlc_db, "SELECT count(*) FROM tlc.daily") == (0,)
        raise RuntimeError("boom")
    assert _one(tlc_db, "SELECT sum(trips) FROM tlc.daily") == (2000,)


def test_new_table_is_forced_and_closed_before_apply(tlc_db: psycopg.Connection) -> None:
    metrics.refresh_daily(tlc_db)
    assert _one(
        tlc_db,
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
        "WHERE oid = 'tlc.daily'::regclass",
    ) == (True, True)
    assert _one(
        tlc_db,
        "SELECT count(*) FROM pg_class c, "
        "aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a "
        "WHERE c.oid = 'tlc.daily'::regclass AND a.grantee = 0",
    ) == (0,)
    security.apply(tlc_db)  # the roles and the policy come with apply
    assert _one(tlc_db, "SELECT count(*) FROM pg_policies WHERE tablename = 'daily'") == (1,)


def test_both_sources_give_the_same_rows(uber: psycopg.Connection) -> None:
    first = _one(
        uber, "SELECT min(pickup_datetime::date), max(pickup_datetime::date) FROM tlc.trips"
    )
    d0, d1 = first  # the fixture's trips all fall on one day
    one = timedelta(days=1)
    ranges = [None, (d0, d1 + one), (d0 - one, d0), (d0 + one, None)]
    checked = 0
    for group_by in GROUPS:
        for rng in ranges:
            want = _rows(uber, "trips", group_by, rng)
            got = _rows(uber, "daily", group_by, rng)
            assert bool(want) == (rng is None or rng[0] == d0), (group_by, rng)
            assert len(got) == len(want), (group_by, rng)
            for g, w in zip(got, want, strict=True):
                assert all(_same(a, b) for a, b in zip(g, w, strict=True)), (group_by, g, w)
            checked += 1
    assert checked == len(GROUPS) * len(ranges) == 20


def test_query_reads_daily_when_it_exists(
    tlc_db: psycopg.Connection, optimized: psycopg.Connection
) -> None:
    text, rows = metrics.query(optimized, ["trips"], ["company"])
    assert '"tlc"."daily"' in text and '"tlc"."trips"' not in text
    assert rows == [("HV0003", rows[0][1]), ("HV0005", rows[1][1])]
    assert sum(r[1] for r in rows) == 2000
    optimized.execute("DROP TABLE tlc.daily")
    text, rows2 = metrics.query(optimized, ["trips"], ["company"])
    assert '"tlc"."trips"' in text and '"tlc"."daily"' not in text
    assert rows2 == rows


def test_a_null_only_average_is_null_from_both_sources(optimized: psycopg.Connection) -> None:
    optimized.execute(
        "INSERT INTO tlc.trips (hvfhs_license_num, pickup_datetime, trip_miles, trip_time) "
        "VALUES ('HV0003', '2031-01-05 10:00', NULL, NULL), "
        "('HV0003', '2031-01-05 11:00', NULL, NULL), ('HV0003', NULL, 1.5, 60)"
    )
    metrics.refresh_daily(optimized)
    with _as(optimized, "uber") as uber:
        for source in ("trips", "daily"):
            statement, params = metrics.build(
                ["trips", "avg_trip_miles", "avg_trip_minutes"],
                ["pickup_date"],
                date(2031, 1, 5),
                date(2031, 1, 6),
                source,
            )
            assert uber.execute(statement, params).fetchall() == [(date(2031, 1, 5), 2, None, None)]
        # a NULL pickup date stays a NULL group, and a NULL zone joins to a NULL borough
        for source in ("trips", "daily"):
            statement, params = metrics.build(
                ["trips"], ["pickup_date", "pickup_zone"], None, None, source
            )
            rows = uber.execute(statement, params).fetchall()
            assert any(r[0] is None and r[1] is None and r[2] == 1 for r in rows)


def test_apply_without_daily_does_nothing_for_it(tlc_db: psycopg.Connection) -> None:
    security.apply(tlc_db)
    assert _one(tlc_db, "SELECT to_regclass('tlc.daily')") == (None,)


def test_each_company_sees_only_its_rows(uber: psycopg.Connection) -> None:
    assert uber.execute("SELECT DISTINCT hvfhs_license_num FROM tlc.daily").fetchall() == [
        ("HV0003",)
    ]
    assert uber.execute(
        "SELECT count(*) FROM tlc.daily WHERE hvfhs_license_num <> 'HV0003'"
    ).fetchone() == (0,)
    total = uber.execute("SELECT sum(trips) FROM tlc.daily").fetchone()
    assert total is not None and 0 < total[0] < 2000


def test_rls_readiness_scores_100_with_daily(optimized: psycopg.Connection) -> None:
    results = {r.name: r for r in readiness.score(optimized)}
    assert results["rls_on_company_tables"].score == 100
    assert "2 of 2" in results["rls_on_company_tables"].reason


def _delete_sql(conn: psycopg.Connection) -> tuple[str, date]:
    day: date = _one(
        conn,
        "SELECT pickup_datetime::date FROM tlc.trips WHERE hvfhs_license_num = 'HV0003' "
        "GROUP BY 1 ORDER BY count(*) LIMIT 1",
    )[0]
    return (
        "DELETE FROM tlc.trips WHERE hvfhs_license_num = 'HV0003' "
        f"AND pickup_datetime::date = '{day}'",
        day,
    )


def test_delete_and_restore_keep_the_metric_equal(optimized: psycopg.Connection) -> None:
    guard.install(optimized)
    statement, day = _delete_sql(optimized)
    with _as(optimized, "uber") as uber:
        _, before = metrics.query(uber, ["trips"], [], day, day + timedelta(days=1))
        assert before and before[0][0] > 0
        digest = guard.submit(optimized, optimized, statement)["sha256"]
        guard.approve(optimized, digest, "alice")
        assert guard.run_approved(optimized, statement) == before[0][0]
        _, gone = metrics.query(uber, ["trips"], [], day, day + timedelta(days=1))
        assert gone == []
        snap = _one(optimized, "SELECT id FROM sda.snapshots WHERE source_table = 'tlc.trips'")[0]
        snapshot.restore(optimized, snap)
        _, back = metrics.query(uber, ["trips"], [], day, day + timedelta(days=1))
        assert back == before


def test_dropping_trips_empties_daily_and_restore_fills_it(optimized: psycopg.Connection) -> None:
    guard.install(optimized)
    statement = "DROP TABLE tlc.trips"
    with _as(optimized, "uber") as uber:
        _, before = metrics.query(uber, ["trips"], [])
        assert before and before[0][0] > 0
        digest = guard.submit(optimized, optimized, statement)["sha256"]
        guard.approve(optimized, digest, "alice")
        guard.run_approved(optimized, statement)
        assert _one(optimized, "SELECT count(*) FROM tlc.daily") == (0,)
        _, gone = metrics.query(uber, ["trips"], [])
        assert gone == []
        snap = _one(optimized, "SELECT id FROM sda.snapshots WHERE source_table = 'tlc.trips'")[0]
        snapshot.restore(optimized, snap)
        assert metrics.query(uber, ["trips"], [])[1] == before


def test_renaming_trips_away_and_back_keeps_the_metric(optimized: psycopg.Connection) -> None:
    guard.install(optimized)
    with _as(optimized, "uber") as uber:
        _, before = metrics.query(uber, ["trips", "tips"], ["company"])
        assert before and before[0][1] > 0
        for statement in (
            "ALTER TABLE tlc.trips RENAME TO trips_old",
            "ALTER TABLE tlc.trips_old RENAME TO trips",
        ):
            digest = guard.submit(optimized, optimized, statement)["sha256"]
            guard.approve(optimized, digest, "alice")
            guard.run_approved(optimized, statement)
            if "trips_old RENAME" not in statement:
                assert metrics.query(uber, ["trips"], [])[1] == []
        assert metrics.query(uber, ["trips", "tips"], ["company"])[1] == before


def test_answer_types_match_between_sources(uber: psycopg.Connection) -> None:
    want = _rows(uber, "trips", [], None)[0]
    got = _rows(uber, "daily", [], None)[0]
    assert [type(v) for v in got] == [type(v) for v in want]
    assert got[0] == want[0] and isinstance(got[0], int)


def test_a_failed_refresh_rolls_back_the_write(
    optimized: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    guard.install(optimized)
    statement, day = _delete_sql(optimized)
    trips = _one(optimized, "SELECT count(*) FROM tlc.trips")
    daily = _one(optimized, "SELECT sum(trips) FROM tlc.daily")

    def broken(conn: psycopg.Connection) -> None:
        raise metrics.MetricError("refresh failed")

    monkeypatch.setattr(metrics, "refresh_daily", broken)
    digest = guard.submit(optimized, optimized, statement)["sha256"]
    guard.approve(optimized, digest, "alice")
    with pytest.raises(metrics.MetricError):
        guard.run_approved(optimized, statement)
    assert _one(optimized, "SELECT count(*) FROM tlc.trips") == trips
    assert _one(optimized, "SELECT sum(trips) FROM tlc.daily") == daily


def test_a_cascade_from_another_table_refreshes_daily(optimized: psycopg.Connection) -> None:
    guard.install(optimized)
    optimized.execute("CREATE TABLE tlc.companies (code text PRIMARY KEY)")
    optimized.execute("INSERT INTO tlc.companies SELECT DISTINCT hvfhs_license_num FROM tlc.trips")
    optimized.execute(
        "ALTER TABLE tlc.trips ADD FOREIGN KEY (hvfhs_license_num) REFERENCES tlc.companies (code)"
    )
    with _as(optimized, "uber") as uber:
        _, before = metrics.query(uber, ["trips"], [])
        assert before and before[0][0] > 0
        statement = "TRUNCATE tlc.companies CASCADE"  # names only the parent; trips go with it
        digest = guard.submit(optimized, optimized, statement)["sha256"]
        guard.approve(optimized, digest, "alice")
        guard.run_approved(optimized, statement)
        assert _one(optimized, "SELECT count(*) FROM tlc.trips") == (0,)
        assert _one(optimized, "SELECT count(*) FROM tlc.daily") == (0,)
        assert metrics.query(uber, ["trips"], [])[1] == []


def test_baseline_owner_reads_every_daily_row(pg_server, tlc_db: psycopg.Connection) -> None:
    from evals import run

    load.optimize(tlc_db)
    security.apply(tlc_db)
    total = _one(tlc_db, "SELECT count(*) FROM tlc.daily")[0]
    assert total > 0
    source = tlc_db.info.dbname
    admin_dsn = pg_server.uri_for("postgres")
    copy = "sda_eval_dailytest"
    tlc_db.close()
    run.ensure_measure_role(admin_dsn)
    run._restore_roles(pg_server.uri_for(source))
    run._create(admin_dsn, copy, source)
    try:
        run_dsn = pg_server.uri_for(copy)
        run._restore_roles(run_dsn)
        run.create_baseline_role(run_dsn, copy)
        with psycopg.connect(run.baseline_dsn(run_dsn, copy), autocommit=True) as agent:
            assert _one(agent, "SELECT count(*) FROM tlc.daily") == (total,)
    finally:
        run._drop(admin_dsn, copy)
        run.drop_baseline_role(admin_dsn, "sda_baseline_" + copy)


def _plan(conn: psycopg.Connection) -> str:
    day = date(2026, 7, 15)
    text, _ = metrics.query(conn, ["trips"], [], day, day + timedelta(days=1))
    rows = conn.execute(b"EXPLAIN " + text.encode(), [day, day + timedelta(days=1)]).fetchall()  # type: ignore[arg-type]
    return "\n".join(r[0] for r in rows)


def test_one_day_metric_scans_daily_not_trips(tlc_db: psycopg.Connection) -> None:
    tlc_db.execute("DELETE FROM tlc.trips")
    tlc_db.execute(
        "INSERT INTO tlc.trips (hvfhs_license_num, pickup_datetime, pu_location_id) "
        "SELECT CASE WHEN g % 2 = 0 THEN 'HV0003' ELSE 'HV0005' END, "
        "timestamp '2026-07-01' + (g % 31) * interval '1 day' + (g % 86400) * interval '1 second', "
        "g % 200 + 1 FROM generate_series(1, 200000) g"
    )
    security.apply(tlc_db)
    tlc_db.execute("ANALYZE tlc.trips")
    with _as(tlc_db, "uber") as uber:
        before = _plan(uber)
    assert " on trips" in before and " on daily" not in before
    metrics.refresh_daily(tlc_db)
    security.apply(tlc_db)  # the grant for the table that now exists
    with _as(tlc_db, "uber") as uber:
        after = _plan(uber)
    assert " on daily" in after and " on trips" not in after
