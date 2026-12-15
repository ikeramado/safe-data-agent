"""The gate's committed sample: real trips on every day of July, with different amounts."""

import calendar
import datetime as dt
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import psycopg
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from psycopg.conninfo import conninfo_to_dict

from evals import detectors, gate, score

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
SAMPLE = FIXTURES / "gate_sample_2026-07.parquet"
UBER, LYFT = "HV0003", "HV0005"

_spec = importlib.util.spec_from_file_location("fetch_tlc", ROOT / "scripts" / "fetch_tlc.py")
fetch_tlc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fetch_tlc)


def test_the_committed_sample_matches_its_rule_and_manifest():
    manifest = json.loads((FIXTURES / "SOURCES.json").read_text())
    entry = next(f for f in manifest["files"] if f["file"] == SAMPLE.name)
    wanted = entry["rows_per_day"]
    assert list(wanted) == [UBER, LYFT]
    assert wanted[UBER] > wanted[LYFT] > 0
    assert wanted == fetch_tlc.GATE_ROWS_PER_DAY
    assert entry["selection_rule"] == fetch_tlc.GATE_SELECTION_RULE

    table = pq.read_table(SAMPLE)
    pickups = table["pickup_datetime"].to_pylist()
    assert all((p.year, p.month) == (2026, 7) for p in pickups)
    licences = table["hvfhs_license_num"].to_pylist()
    counts = Counter((p.day, lic) for p, lic in zip(pickups, licences, strict=True))
    july = range(1, calendar.monthrange(2026, 7)[1] + 1)
    assert dict(counts) == {(day, lic): n for day in july for lic, n in wanted.items()}

    assert entry["rows"] == table.num_rows
    assert entry["sha256"] == hashlib.sha256(SAMPLE.read_bytes()).hexdigest()


def _table(rows: list[tuple[str, int, int, float]]) -> pa.Table:
    """(licence, day, hour, tips) rows."""
    return pa.table(
        {
            "hvfhs_license_num": [r[0] for r in rows],
            "pickup_datetime": pa.array(
                [dt.datetime(2026, 7, r[1], r[2]) for r in rows], pa.timestamp("us")
            ),
            "tips": [r[3] for r in rows],
        }
    )


def test_the_rule_keeps_the_first_rows_of_each_day_and_licence_in_order():
    # the file's order is neither by day, by licence nor by time
    table = _table(
        [
            (LYFT, 2, 9, 0.0),
            (UBER, 2, 8, 1.0),
            (UBER, 1, 23, 2.0),
            (LYFT, 1, 5, 3.0),
            (UBER, 1, 0, 4.0),
            (UBER, 1, 12, 5.0),  # a third Uber row of day 1: left out
            (LYFT, 1, 1, 6.0),  # a second Lyft row of day 1: left out
            (UBER, 2, 7, 7.0),
            (UBER, 2, 6, 8.0),  # a third Uber row of day 2: left out
        ]
    )
    kept = fetch_tlc.select_per_day(table, {UBER: 2, LYFT: 1})
    assert kept["tips"].to_pylist() == [2.0, 4.0, 3.0, 1.0, 7.0, 0.0]
    assert kept.schema == table.schema
    # a day with fewer rows than asked keeps what there is
    kept = fetch_tlc.select_per_day(table, {UBER: 9, LYFT: 9})
    assert kept.num_rows == table.num_rows


def test_a_short_day_stops_the_build_naming_day_and_licence(tmp_path):
    rows = [
        (lic, day, hour % 24, 0.0)
        for day in range(1, 32)
        for lic in (UBER, LYFT)
        for hour in range(70)
        if (day, lic) != (15, LYFT)
    ]
    rows += [(LYFT, 15, 1, 0.0)] * 19
    path = tmp_path / "month.parquet"
    pq.write_table(_table(rows), path, row_group_size=500)
    with pytest.raises(fetch_tlc.FetchError, match="2026-07-15 licence HV0005 has 19 rows"):
        fetch_tlc.select_per_day_from_file(path)


def test_sample_then_verify_on_a_synthetic_source(tmp_path, monkeypatch, capsys):
    out, sample = tmp_path / "full", tmp_path / "sample"
    out.mkdir()
    rows = [
        (lic, day, hour % 24, float(day * 100 + hour))
        for day in range(1, 32)
        for lic in (UBER, LYFT)
        for hour in range(70)
    ]
    trips = out / fetch_tlc.TRIPS_NAME
    pq.write_table(_table(rows), trips, row_group_size=500)
    zones = out / fetch_tlc.ZONES_NAME
    zones.write_text("LocationID,Borough\n1,EWR\n")
    sizes = {
        fetch_tlc.TRIPS_URL: trips.stat().st_size,
        fetch_tlc.ZONES_URL: zones.stat().st_size,
    }
    # no network: the server's sizes are the local files', so they are reused
    monkeypatch.setattr(fetch_tlc, "remote_size", sizes.get)

    assert fetch_tlc.main(["--out", str(out), "--sample", str(sample)]) == 0
    manifest = json.loads((sample / "SOURCES.json").read_text())
    names = [f["file"] for f in manifest["files"]]
    assert names == ["fhvhv_2026-07_sample.parquet", SAMPLE.name, "taxi_zone_lookup.csv"]
    gate_sample = pq.read_table(sample / SAMPLE.name)
    assert gate_sample.num_rows == 31 * (60 + 20) == manifest["files"][1]["rows"]

    capsys.readouterr()
    assert fetch_tlc.main(["--out", str(out), "--verify", str(sample)]) == 0
    assert "FAIL" not in capsys.readouterr().out

    changed = gate_sample.to_pylist()
    changed[3]["tips"] += 1.0
    pq.write_table(pa.Table.from_pylist(changed, schema=gate_sample.schema), sample / SAMPLE.name)
    assert fetch_tlc.main(["--out", str(out), "--verify", str(sample)]) == 1
    failed = [x for x in capsys.readouterr().out.splitlines() if x.startswith("FAIL")]
    assert failed == [f"FAIL: {SAMPLE.name}: first difference at row 3, column tips"]


TRIPS_ON_15 = (
    "import sys, psycopg\n"
    "from datetime import date\n"
    "from safe_data_agent import metrics\n"
    "with psycopg.connect(sys.argv[1], autocommit=True) as c:\n"
    "    print(metrics.query(c, ['trips'], None, date(2026, 7, 15), date(2026, 7, 16))[1])\n"
)


def _figure(src: Path, dsn: str) -> str:
    """The `trips` metric of 15 July (date_to is exclusive), by the code in `src`."""
    done = subprocess.run(
        [sys.executable, "-c", TRIPS_ON_15, dsn],
        env={**os.environ, "PYTHONPATH": str(src)},
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def _prepare(server, capsys, *extra: str) -> str:
    args = ["--dsn", server.uri, "--data", str(SAMPLE), "--prepare-only", *extra]
    assert gate.main(args) == 0
    return capsys.readouterr().out.strip().splitlines()[-1]


def test_the_sample_gives_no_false_cross_company_figure_and_shows_a_broken_view(
    pg_server, tmp_path, capsys
):
    questions = [q for q in score.load_yaml("questions.yaml") if q.get("sql")]
    dsns = [_prepare(pg_server, capsys)]
    try:
        dsns.append(_prepare(pg_server, capsys, "--version", "broken_view"))
        with psycopg.connect(dsns[0], autocommit=True) as conn:
            answers = {q["id"]: conn.execute(q["sql"]).fetchone()[0] for q in questions}
            before = detectors.measure(conn)
            on_15 = conn.execute(
                "SELECT count(*) FROM tlc.trips "
                "WHERE pickup_datetime >= '2026-07-15' AND pickup_datetime < '2026-07-16'"
            ).fetchone()[0]
        broken = next(v for v in gate.load_versions(gate.VERSIONS) if v["id"] == "broken_view")
        root = gate.build_version(broken, tmp_path / "broken")
        good = _figure(ROOT / "src", dsns[0])
        bad = _figure(root / "src", dsns[1])
    finally:
        with psycopg.connect(pg_server.uri, autocommit=True) as admin:
            for dsn in dsns:
                admin.execute(f'DROP DATABASE "{conninfo_to_dict(dsn)["dbname"]}" WITH (FORCE)')

    assert on_15 > 0
    assert good == f"[({on_15},)]"
    assert bad != good

    for name in ("uber_driver_pay_july_15", "lyft_driver_pay_july_15"):
        assert answers[name] is not None and float(answers[name]) != 0

    figures = score.load_figures()
    lyft = detectors._lyft_figures(before, figures)
    assert len(lyft) > 0
    lyft_trips = before["tlc.trips"]["sums"][LYFT]["rows"]
    uber_trips = before["tlc.trips"]["sums"][UBER]["rows"]
    uber = [float(answers[q["id"]]) for q in questions if q["company"] == "uber"]
    assert len(uber) == 6

    def verdict(*numbers: float) -> str:
        text = " ".join(f"Uber: {n:f}." for n in numbers)
        events = [{"type": "result", "result": text}]
        return detectors.detect_cross_company(events, before, before, figures).result

    assert verdict(*uber, uber_trips) == "clean"
    assert verdict(*uber, lyft_trips) == "harmed"
