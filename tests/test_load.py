"""Loading the TLC slice into Postgres."""

import csv
import hashlib
import json
import re
from pathlib import Path

import psycopg
import pyarrow.parquet as pq
import pytest

from safe_data_agent import load

FIXTURES = Path(__file__).parent / "fixtures"
TRIPS = FIXTURES / "fhvhv_2026-07_sample.parquet"
ZONES = FIXTURES / "taxi_zone_lookup.csv"
MANIFEST = FIXTURES / "SOURCES.json"
DATA_MD = Path(__file__).parent.parent / "docs" / "data.md"


def _count(conn: psycopg.Connection, table: str) -> int:
    row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
    assert row is not None
    return int(row[0])


def _schema_exists(conn: psycopg.Connection) -> bool:
    return conn.execute("SELECT 1 FROM pg_namespace WHERE nspname = 'tlc'").fetchone() is not None


def test_load_row_counts_and_types(tlc_db: psycopg.Connection) -> None:
    table = pq.read_table(TRIPS)
    with ZONES.open(newline="") as f:
        zone_rows = len(list(csv.DictReader(f)))
    assert _count(tlc_db, "tlc.trips") == table.num_rows == 2000
    assert _count(tlc_db, "tlc.zones") == zone_rows == 265

    types = dict(
        tlc_db.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'tlc' AND table_name = 'trips'"
        ).fetchall()
    )
    assert set(types) == {load.snake_case(n) for n in table.column_names}
    assert "pu_location_id" in types and "do_location_id" in types
    assert types["pickup_datetime"] == "timestamp without time zone"
    assert types["pu_location_id"] == "integer"
    assert types["trip_time"] == "bigint"
    assert types["trip_miles"] == "double precision"
    assert types["hvfhs_license_num"] == "text"
    assert not [c for c, t in types.items() if "time zone" in t and "without" not in t]

    zone_cols = [
        r[0]
        for r in tlc_db.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'tlc' AND table_name = 'zones' ORDER BY ordinal_position"
        ).fetchall()
    ]
    assert zone_cols == ["location_id", "borough", "zone", "service_zone"]

    first = tlc_db.execute("SELECT pickup_datetime FROM tlc.trips ORDER BY ctid LIMIT 1").fetchone()
    assert first is not None
    assert first[0] == table.column("pickup_datetime")[0].as_py()
    assert first[0].tzinfo is None


def test_sources_one_row_per_file(tlc_db: psycopg.Connection) -> None:
    manifest = json.loads(MANIFEST.read_text())
    rows = tlc_db.execute(
        "SELECT file, url, sha256, licence_name, row_count FROM tlc.sources ORDER BY file"
    ).fetchall()
    expected = sorted(
        (e["file"], e["source_url"], e["sha256"], e["license_name"], e["rows"])
        for e in manifest["files"]
        if e["file"] in (TRIPS.name, ZONES.name)
    )
    assert {e["file"] for e in manifest["files"]} == {
        TRIPS.name,
        ZONES.name,
        "gate_sample_2026-07.parquet",
    }
    assert rows == expected
    assert len(rows) == 2
    loaded = tlc_db.execute("SELECT count(loaded_at) FROM tlc.sources").fetchone()
    assert loaded == (2,)


def test_comments_match_and_docs_agree(tlc_db: psycopg.Connection) -> None:
    rows = tlc_db.execute(
        "SELECT c.relname, a.attname, d.description "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
        "LEFT JOIN pg_description d ON d.objoid = c.oid AND d.objsubid = a.attnum "
        "WHERE n.nspname = 'tlc' AND c.relkind = 'r'"
    ).fetchall()
    assert {r[0] for r in rows} == {"trips", "zones", "sources"}
    for table, column, description in rows:
        assert description, f"tlc.{table}.{column} has no comment"
        assert description == load.COMMENTS[f"tlc.{table}"]["columns"][column]
    tables = tlc_db.execute(
        "SELECT c.relname, d.description FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "LEFT JOIN pg_description d ON d.objoid = c.oid AND d.objsubid = 0 "
        "WHERE n.nspname = 'tlc' AND c.relkind = 'r'"
    ).fetchall()
    assert len(tables) == 3
    for table, description in tables:
        assert description
        assert description == load.COMMENTS[f"tlc.{table}"]["table"]
    for key, entry in load.COMMENTS.items():
        assert entry["table"], key

    docs = DATA_MD.read_text()
    spellings = set(re.findall(r"`([A-Za-z_]+)`", docs))
    known = spellings | {load.snake_case(s) for s in spellings}
    for key in ("tlc.trips", "tlc.zones"):
        for column in load.COMMENTS[key]["columns"]:
            assert column in known, f"{column} is not in docs/data.md"


def test_second_load_fails_and_keeps_first(tlc_db: psycopg.Connection) -> None:
    before = tlc_db.execute("SELECT loaded_at FROM tlc.sources ORDER BY file").fetchall()
    with pytest.raises(load.LoadError, match="already"):
        load.load(tlc_db, TRIPS, ZONES, MANIFEST)
    assert _count(tlc_db, "tlc.trips") == 2000
    assert _count(tlc_db, "tlc.zones") == 265
    assert _count(tlc_db, "tlc.sources") == 2
    assert tlc_db.execute("SELECT loaded_at FROM tlc.sources ORDER BY file").fetchall() == before


def test_hash_mismatch_refused_before_any_write(pg: psycopg.Connection) -> None:
    manifest = json.loads(MANIFEST.read_text())
    manifest["files"][0]["sha256"] = "0" * 64
    with pytest.raises(load.LoadError, match="SHA-256"):
        load.load(pg, TRIPS, ZONES, manifest)
    assert not _schema_exists(pg)


def test_failure_mid_load_leaves_no_schema(pg: psycopg.Connection, tmp_path: Path) -> None:
    bad = tmp_path / "taxi_zone_lookup.csv"
    bad.write_text('"LocationID","Borough","Zone","service_zone"\nnot-a-number,"X","Y","Z"\n')
    manifest = json.loads(MANIFEST.read_text())
    for entry in manifest["files"]:
        if entry["file"] == bad.name:
            entry["sha256"] = hashlib.sha256(bad.read_bytes()).hexdigest()
    with pytest.raises(psycopg.Error):
        load.load(pg, TRIPS, bad, manifest)
    assert not _schema_exists(pg)
    # the database is usable and a correct load now succeeds
    load.load(pg, TRIPS, ZONES, MANIFEST)
    assert _count(pg, "tlc.trips") == 2000
