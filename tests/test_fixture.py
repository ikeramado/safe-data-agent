"""The fixture is a real slice of the TLC July 2026 HVFHV file, with its sources recorded."""

import datetime as dt
import hashlib
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.parquet as pq
import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
SAMPLE = FIXTURES / "fhvhv_2026-07_sample.parquet"
ZONES = FIXTURES / "taxi_zone_lookup.csv"

_spec = importlib.util.spec_from_file_location("fetch_tlc", ROOT / "scripts" / "fetch_tlc.py")
fetch_tlc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fetch_tlc)

REQUIRED = {
    "file",
    "source_url",
    "source_sha256",
    "source_size_bytes",
    "license_name",
    "license_url",
    "selection_rule",
    "sha256",
    "rows",
}


@pytest.fixture(scope="module")
def manifest() -> dict:
    return json.loads((FIXTURES / "SOURCES.json").read_text())


@pytest.fixture(scope="module")
def trips() -> pa.Table:
    return pq.read_table(SAMPLE)


def test_manifest_fields_and_fixture_hashes(manifest):
    files = {f["file"]: f for f in manifest["files"]}
    assert set(files) == {SAMPLE.name, "gate_sample_2026-07.parquet", ZONES.name}
    for name, entry in files.items():
        assert REQUIRED <= set(entry), name
        for key in REQUIRED:
            assert entry[key] not in ("", None), (name, key)
        assert len(entry["source_sha256"]) == 64
        assert isinstance(entry["source_size_bytes"], int) and entry["source_size_bytes"] > 0
        assert entry["sha256"] == hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest()
    assert files[SAMPLE.name]["rows"] == pq.ParquetFile(SAMPLE).metadata.num_rows
    gate_sample = FIXTURES / "gate_sample_2026-07.parquet"
    assert files[gate_sample.name]["rows"] == pq.ParquetFile(gate_sample).metadata.num_rows
    assert files[ZONES.name]["rows"] == pacsv.read_csv(ZONES).num_rows


def test_sample_has_1000_rows_per_licence_and_only_july_2026(trips):
    counts = {}
    for lic in trips["hvfhs_license_num"].to_pylist():
        counts[lic] = counts.get(lic, 0) + 1
    assert counts == {"HV0003": 1000, "HV0005": 1000}
    # The script that rebuilds the slice asks for the same licences and count.
    assert fetch_tlc.LICENCES == ("HV0003", "HV0005") and fetch_tlc.ROWS_PER_LICENCE == 1000
    lo, hi = dt.datetime(2026, 7, 1), dt.datetime(2026, 8, 1)
    pickups = trips["pickup_datetime"]
    assert pa.types.is_timestamp(pickups.type) and pickups.type.tz is None  # local time
    assert pc.all(pc.and_(pc.greater_equal(pickups, lo), pc.less(pickups, hi))).as_py()


def test_selection_function_returns_per_licence_first_rows_in_order(trips):
    # Interleave the licences so that order within each licence matters.
    head = trips.slice(0, 5).to_pylist()
    other = trips.slice(1000, 5).to_pylist()
    rows = [r for pair in zip(other, head, strict=True) for r in pair]
    small = pa.Table.from_pylist(rows, schema=trips.schema)
    got = fetch_tlc.select_rows(small, ("HV0003", "HV0005"), 3)
    assert got.to_pylist() == head[:3] + other[:3]
    # The other licence order comes out in that order.
    got = fetch_tlc.select_rows(small, ("HV0005", "HV0003"), 2)
    assert got.to_pylist() == other[:2] + head[:2]


def test_selection_fails_naming_a_licence_with_too_few_rows(trips):
    small = trips.slice(0, 3)
    with pytest.raises(fetch_tlc.FetchError, match="HV0005"):
        fetch_tlc.select_rows(small, ("HV0003", "HV0005"), 3)


def test_docs_data_holds_sources_licence_columns_and_rebuild(manifest, trips):
    doc = (ROOT / "docs" / "data.md").read_text()
    for entry in manifest["files"]:
        assert entry["source_url"] in doc
        assert entry["license_url"] in doc
        assert entry["source_sha256"] in doc
    for column in trips.column_names:
        assert f"`{column}`" in doc, column
    for column in pacsv.read_csv(ZONES).column_names:
        assert f"`{column}`" in doc, column
    assert "uv run python scripts/fetch_tlc.py --out data/tlc --sample tests/fixtures" in doc
    assert "Open Data Law" in doc
    flat = " ".join(doc.split())
    assert (
        "New York City’s Open Data Law requires that data created by government agencies be "
        "‘open by default.’"
    ) in flat
    assert "https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page" in doc
    assert (
        "The trip data was not created by the TLC, and TLC makes no representations as to the "
        "accuracy of these data."
    ) in flat


def test_verify_comparison_passes_on_itself_and_names_row_and_column_on_change(trips):
    assert fetch_tlc.first_difference(trips, trips) is None
    rows = trips.to_pylist()
    rows[7]["tips"] = rows[7]["tips"] + 1.0
    changed = pa.Table.from_pylist(rows, schema=trips.schema)
    message = fetch_tlc.first_difference(trips, changed)
    assert message is not None
    assert "row 7" in message and "column tips" in message


def test_verify_comparison_reports_the_earliest_row_across_columns(trips):
    rows = trips.to_pylist()
    rows[900]["tolls"] = rows[900]["tolls"] + 1.0
    rows[3]["bcf"] = rows[3]["bcf"] + 1.0
    changed = pa.Table.from_pylist(rows, schema=trips.schema)
    message = fetch_tlc.first_difference(trips, changed)
    assert "row 3" in message and "column bcf" in message


class _Cut(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "100")
        self.end_headers()
        self.wfile.write(b"x" * 10)  # then the connection closes: cut short

    def log_message(self, *args):
        pass


def test_cut_short_download_removes_partial_file_and_names_url(tmp_path):
    server = HTTPServer(("127.0.0.1", 0), _Cut)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/f.parquet"
    dest = tmp_path / "f.parquet"
    try:
        with pytest.raises(fetch_tlc.FetchError, match="127.0.0.1"):
            fetch_tlc.download(url, dest)
    finally:
        server.shutdown()
    assert list(tmp_path.iterdir()) == []


class _CutWithRange(BaseHTTPRequestHandler):
    hits = 0

    def do_GET(self):
        type(self).hits += 1
        start = 0
        range_header = self.headers.get("Range")
        if range_header:
            start = int(range_header.split("=")[1].rstrip("-"))
            self.send_response(206)
        else:
            self.send_response(200)
        self.send_header("Content-Length", str(100 - start))
        self.end_headers()
        self.wfile.write(b"x" * 10)  # every response is cut after 10 bytes

    def log_message(self, *args):
        pass


def test_download_that_keeps_being_cut_short_stops_at_max_resumes(tmp_path):
    _CutWithRange.hits = 0
    server = HTTPServer(("127.0.0.1", 0), _CutWithRange)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/f.parquet"
    dest = tmp_path / "f.parquet"
    try:
        with pytest.raises(fetch_tlc.FetchError, match="cut short") as err:
            fetch_tlc.download(url, dest)
    finally:
        server.shutdown()
    assert url in str(err.value)
    assert _CutWithRange.hits == fetch_tlc.MAX_RESUMES + 1
    assert list(tmp_path.iterdir()) == []
