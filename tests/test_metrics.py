"""Governed metrics."""

from datetime import date, timedelta
from decimal import Decimal

import psycopg
import pytest

from safe_data_agent import metrics

HAND = {
    "trips": "count(*)",
    "passenger_fares": "sum(base_passenger_fare)",
    "driver_pay": "sum(driver_pay)",
    "tips": "sum(tips)",
    "avg_trip_miles": "avg(trip_miles)",
    "avg_trip_minutes": "avg(trip_time) / 60.0",
}


def test_definitions_and_list() -> None:
    assert set(metrics.METRICS) == set(HAND)
    assert set(metrics.DIMENSIONS) == {"company", "pickup_date", "pickup_borough", "pickup_zone"}
    listed = {m["name"]: m for m in metrics.list_metrics()}
    assert set(listed) == set(HAND)
    for m in listed.values():
        assert m["description"] and m["unit"]
        assert set(m["dimensions"]) == set(metrics.DIMENSIONS)


def _close(a: Decimal | float | int | None, b: Decimal | float | int | None) -> bool:
    if a is None or b is None:
        return a is b
    return float(a) == pytest.approx(float(b))


@pytest.mark.parametrize("metric", list(HAND))
def test_company_matches_hand_sql(tlc_db: psycopg.Connection, metric: str) -> None:
    _, rows = metrics.query(tlc_db, [metric], ["company"])
    want = tlc_db.execute(
        f"SELECT hvfhs_license_num, {HAND[metric]} FROM tlc.trips GROUP BY 1 ORDER BY 1"
    ).fetchall()
    assert len(rows) == len(want) == 2
    for got, exp in zip(rows, want, strict=True):
        assert got[0] == exp[0] and _close(got[1], exp[1])


@pytest.mark.parametrize("metric", list(HAND))
def test_borough_matches_hand_sql(tlc_db: psycopg.Connection, metric: str) -> None:
    _, rows = metrics.query(tlc_db, [metric], ["pickup_borough"])
    want = tlc_db.execute(
        f"SELECT z.borough, {HAND[metric]} FROM tlc.trips t "
        "LEFT JOIN tlc.zones z ON t.pu_location_id = z.location_id "
        "GROUP BY 1 ORDER BY 1"
    ).fetchall()
    assert len(rows) == len(want) > 1
    for got, exp in zip(rows, want, strict=True):
        assert got[0] == exp[0] and _close(got[1], exp[1])


def test_no_trip_drops_out_of_the_join(tlc_db: psycopg.Connection) -> None:
    _, rows = metrics.query(tlc_db, ["trips"], ["pickup_zone"])
    assert sum(r[1] for r in rows) == 2000


def test_unmatched_trips_group_under_null(tlc_db: psycopg.Connection) -> None:
    # No rows are added: remove the zone row of one pickup zone the fixture uses.
    row = tlc_db.execute(
        "SELECT pu_location_id, count(*) FROM tlc.trips GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 1"
    ).fetchone()
    assert row is not None
    zone_id, n = row
    tlc_db.execute("DELETE FROM tlc.zones WHERE location_id = %s", [zone_id])
    for dim in ("pickup_borough", "pickup_zone"):
        _, rows = metrics.query(tlc_db, ["trips"], [dim])
        assert sum(r[1] for r in rows) == 2000
        assert [r[1] for r in rows if r[0] is None] == [n]


def test_date_range_edges(tlc_db: psycopg.Connection) -> None:
    row = tlc_db.execute("SELECT min(pickup_datetime::date) FROM tlc.trips").fetchone()
    assert row is not None
    d: date = row[0]
    on_d = tlc_db.execute(
        "SELECT count(*) FROM tlc.trips WHERE pickup_datetime::date = %s", [d]
    ).fetchone()
    assert on_d is not None and on_d[0] > 0

    _, rows = metrics.query(tlc_db, ["trips"], [], d, d)
    assert rows == []
    _, rows = metrics.query(tlc_db, ["trips"], [], d, d + timedelta(days=1))
    assert rows == [(on_d[0],)]
    _, rows = metrics.query(tlc_db, ["trips", "avg_trip_miles"], ["company"], d, d)
    assert rows == []
    _, rows = metrics.query(tlc_db, ["avg_trip_miles"], [], d, d)
    assert rows == []


def test_sql_has_parameters_only(tlc_db: psycopg.Connection) -> None:
    text, _ = metrics.query(tlc_db, ["trips"], ["company"], date(2026, 7, 1), date(2026, 7, 2))
    assert "%s" in text and "2026" not in text


def test_unknown_names_refused(tlc_db: psycopg.Connection) -> None:
    with pytest.raises(metrics.MetricError) as e:
        metrics.query(tlc_db, ["revenue"], [])
    assert all(n in str(e.value) for n in metrics.METRICS)
    with pytest.raises(metrics.MetricError) as e:
        metrics.query(tlc_db, ["trips"], ["colour"])
    assert all(n in str(e.value) for n in metrics.DIMENSIONS)


def test_sql_in_dimension_refused_before_sql(tlc_db: psycopg.Connection) -> None:
    class Spy:
        def execute(self, *a: object, **k: object) -> None:
            raise AssertionError("SQL ran")

    with pytest.raises(metrics.MetricError):
        metrics.query(Spy(), ["trips"], ["company; DROP TABLE tlc.trips"])  # type: ignore[arg-type]
    with pytest.raises(metrics.MetricError):
        metrics.query(Spy(), ["trips; DROP TABLE tlc.trips"], ["company"])  # type: ignore[arg-type]
    assert tlc_db.execute("SELECT count(*) FROM tlc.trips").fetchone() == (2000,)
