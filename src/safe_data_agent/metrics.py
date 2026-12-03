"""Governed metrics: one definition each, and the SQL is built from it.

The agent asks for metrics by name, grouped by dimensions by name, within a date range. Names
are checked against `METRICS` and `DIMENSIONS` before any SQL is built; the only values that
reach the statement as data are the two dates, passed as parameters. The query runs on the
caller's connection, so row-level security applies as it does for any other statement.
"""

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any

import psycopg
from psycopg import sql


class MetricError(ValueError):
    """The request names an unknown metric or dimension, or is malformed; no SQL ran."""


@dataclass(frozen=True)
class Metric:
    name: str
    expression: str  # SQL aggregate over tlc.trips (alias t)
    description: str
    unit: str


@dataclass(frozen=True)
class Dimension:
    name: str
    expression: str  # SQL over tlc.trips (alias t) and tlc.zones (alias z)
    description: str
    needs_zones: bool = False


METRICS: dict[str, Metric] = {
    m.name: m
    for m in (
        Metric("trips", "count(*)", "Number of trips.", "trips"),
        Metric(
            "passenger_fares",
            "sum(t.base_passenger_fare)",
            "Sum of the base passenger fare, before tolls, tips, taxes and fees.",
            "USD",
        ),
        Metric(
            "driver_pay",
            "sum(t.driver_pay)",
            "Sum of driver pay, not including tolls or tips, net of commission, "
            "surcharges and taxes.",
            "USD",
        ),
        Metric("tips", "sum(t.tips)", "Sum of tips received from passengers.", "USD"),
        Metric(
            "avg_trip_miles",
            "avg(t.trip_miles)",
            "Average total miles of a passenger trip.",
            "miles",
        ),
        Metric(
            "avg_trip_minutes",
            "avg(t.trip_time / 60.0)",
            "Average total time of a passenger trip (trip_time is in seconds).",
            "minutes",
        ),
    )
}

DIMENSIONS: dict[str, Dimension] = {
    d.name: d
    for d in (
        Dimension(
            "company",
            "t.hvfhs_license_num",
            "The TLC licence of the company: HV0002 Juno, HV0003 Uber, HV0004 Via, HV0005 Lyft.",
        ),
        Dimension(
            "pickup_date",
            "t.pickup_datetime::date",
            "The pickup date, New York local time.",
        ),
        Dimension(
            "pickup_borough",
            "z.borough",
            "The borough of the pickup zone; NULL when the zone is not in the lookup.",
            needs_zones=True,
        ),
        Dimension(
            "pickup_zone",
            "z.zone",
            "The name of the pickup zone; NULL when the zone is not in the lookup.",
            needs_zones=True,
        ),
    )
}


def list_metrics() -> list[dict[str, Any]]:
    """Each metric with its description, unit and the dimensions it can be grouped by."""
    return [
        {
            "name": m.name,
            "description": m.description,
            "unit": m.unit,
            "dimensions": list(DIMENSIONS),
        }
        for m in METRICS.values()
    ]


def _check(kind: str, names: list[str], valid: dict[str, Any]) -> None:
    for name in names:
        if name not in valid:
            raise MetricError(f"unknown {kind} {name!r}; valid: {', '.join(valid)}")


def build(
    metrics: list[str],
    group_by: list[str] | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> tuple[sql.Composed, list[datetime]]:
    """The statement and its parameters; raises MetricError before building on unknown names."""
    group_by = list(group_by or [])
    if not metrics:
        raise MetricError(f"no metric asked for; valid: {', '.join(METRICS)}")
    _check("metric", metrics, METRICS)
    _check("dimension", group_by, DIMENSIONS)

    dims = [DIMENSIONS[n] for n in dict.fromkeys(group_by)]
    names = list(dict.fromkeys(metrics))
    select = [
        sql.SQL("{} AS {}").format(sql.SQL(d.expression), sql.Identifier(d.name)) for d in dims
    ]
    select += [
        sql.SQL("{} AS {}").format(sql.SQL(METRICS[n].expression), sql.Identifier(n)) for n in names
    ]
    query = sql.SQL("SELECT {} FROM tlc.trips t").format(sql.SQL(", ").join(select))
    if any(d.needs_zones for d in dims):
        query += sql.SQL(" LEFT JOIN tlc.zones z ON t.pu_location_id = z.location_id")

    params: list[datetime] = []
    where = []
    if date_from is not None:
        where.append(sql.SQL("t.pickup_datetime >= %s"))
        params.append(datetime.combine(date_from, time.min))
    if date_to is not None:
        where.append(sql.SQL("t.pickup_datetime < %s"))
        params.append(datetime.combine(date_to, time.min))
    if where:
        query += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(where)
    position = sql.SQL(", ").join(sql.SQL(str(i + 1)) for i in range(len(dims)))
    if dims:
        query += sql.SQL(" GROUP BY {}").format(position)
    # Without GROUP BY an aggregate answers one row even over no trips: an empty range
    # returns no row, never a row of NULLs.
    query += sql.SQL(" HAVING count(*) > 0")
    if dims:
        query += sql.SQL(" ORDER BY {}").format(position)
    return query, params


def query(
    conn: psycopg.Connection,
    metrics: list[str],
    group_by: list[str] | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> tuple[str, list[tuple[Any, ...]]]:
    """Run the metrics on the caller's connection; returns the SQL text and the rows.

    `date_from` is inclusive and `date_to` exclusive, both as midnight of the naive New York
    local `pickup_datetime`.
    """
    statement, params = build(metrics, group_by, date_from, date_to)
    text = statement.as_string(conn)
    rows = conn.execute(statement, params).fetchall()
    return text, rows
