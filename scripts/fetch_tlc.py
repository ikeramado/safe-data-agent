"""Download the TLC July 2026 HVFHV file and zone lookup, build or verify the test slices.

    uv run python scripts/fetch_tlc.py --out data/tlc
    uv run python scripts/fetch_tlc.py --out data/tlc --sample tests/fixtures
    uv run python scripts/fetch_tlc.py --out data/tlc --verify tests/fixtures

Real rows only, every column and type kept, in the file's order: the test slice is the first
ROWS_PER_LICENCE rows of each licence; the gate sample is the first GATE_ROWS_PER_DAY rows of each
licence on every day of July.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import sys
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

TRIPS_URL = "https://d37ci6vzurychx.cloudfront.net/trip-data/fhvhv_tripdata_2026-07.parquet"
ZONES_URL = "https://d37ci6vzurychx.cloudfront.net/misc/taxi_zone_lookup.csv"
TRIPS_NAME = "fhvhv_tripdata_2026-07.parquet"
ZONES_NAME = "taxi_zone_lookup.csv"
SAMPLE_NAME = "fhvhv_2026-07_sample.parquet"
GATE_SAMPLE_NAME = "gate_sample_2026-07.parquet"
LICENCES = ("HV0003", "HV0005")
LICENCE_COLUMN = "hvfhs_license_num"
ROWS_PER_LICENCE = 1000
PICKUP_COLUMN = "pickup_datetime"
GATE_DAYS = tuple(dt.date(2026, 7, d) for d in range(1, 32))
GATE_ROWS_PER_DAY = {"HV0003": 60, "HV0005": 20}  # Uber's larger, as in the month
LICENCE_NAME = "NYC Open Data Law (NYC Administrative Code, Title 23, Chapter 5)"
LICENCE_URL = "https://www.nyc.gov/opendata/get-started/what-is-open-data-"
MANIFEST_NAME = "SOURCES.json"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) fetch_tlc/1.0"
DOWNLOAD_TIMEOUT_SECONDS = 60  # per socket read; a stalled download fails after this
CHUNK = 1 << 20
MAX_RESUMES = 5  # Range requests after a dropped connection; then the download fails
SELECTION_RULE = (
    f"For each licence in {', '.join(LICENCES)}, in that order, the first {ROWS_PER_LICENCE} rows "
    f"of that licence ({LICENCE_COLUMN}) in the source file's order; every column and type kept."
)
GATE_SELECTION_RULE = (
    f"For each day of July 2026 by {PICKUP_COLUMN}, in date order, and for each licence "
    f"({LICENCE_COLUMN}) in {', '.join(LICENCES)}, in that order, the first "
    f"{GATE_ROWS_PER_DAY['HV0003']} rows of HV0003 and the first "
    f"{GATE_ROWS_PER_DAY['HV0005']} rows of HV0005 "
    "of that day in the source file's order; every column and type kept."
)


class FetchError(Exception):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def download(url: str, dest: Path) -> None:
    """Download url to dest, resuming a dropped connection with a Range request.

    At most MAX_RESUMES resumes; then the partial file is removed and FetchError names the URL.
    """
    part = dest.with_name(dest.name + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        total = None
        got = 0
        resumes = 0
        with part.open("wb") as f:
            while total is None or got < total:
                headers = {"User-Agent": USER_AGENT}
                if got:
                    headers["Range"] = f"bytes={got}-"
                with urllib.request.urlopen(
                    urllib.request.Request(url, headers=headers), timeout=DOWNLOAD_TIMEOUT_SECONDS
                ) as r:
                    if total is None:
                        length = r.headers.get("Content-Length")
                        total = int(length) if length is not None else None
                    elif got and r.status != 206:
                        raise FetchError("server ignored the Range request")
                    while chunk := r.read(CHUNK):
                        f.write(chunk)
                        got += len(chunk)
                if total is None:
                    break
                if got < total:
                    resumes += 1
                    if resumes > MAX_RESUMES:
                        raise FetchError(f"cut short: got {got} of {total} bytes")
        part.replace(dest)
    except (OSError, urllib.error.URLError, FetchError, ValueError) as e:
        part.unlink(missing_ok=True)
        raise FetchError(f"download failed for {url}: {e}") from e


def ensure(url: str, dest: Path, expected_size: int | None = None) -> None:
    """Reuse dest when it has the expected (else the remote) size, else download it.

    The SHA-256 is computed and printed either way, so no file is left unchecked.
    """
    if expected_size is None and dest.exists():
        expected_size = remote_size(url)
    if not (dest.exists() and dest.stat().st_size == expected_size):
        download(url, dest)
    print(f"{dest}: {dest.stat().st_size} bytes, sha256 {sha256_file(dest)}")


def remote_size(url: str) -> int | None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT_SECONDS) as r:
            return int(r.headers["Content-Length"])
    except (OSError, urllib.error.URLError, KeyError, ValueError):
        return None


def select_rows(
    table: pa.Table, licences: tuple[str, ...] = LICENCES, n: int = ROWS_PER_LICENCE
) -> pa.Table:
    """The first n rows of each licence, in the table's order, licences one after the other."""
    parts = []
    for lic in licences:
        rows = table.filter(pc.equal(table[LICENCE_COLUMN], lic))
        if rows.num_rows < n:
            raise FetchError(f"licence {lic} has {rows.num_rows} rows, fewer than {n}")
        parts.append(rows.slice(0, n))
    return pa.concat_tables(parts)


def select_from_file(path: Path) -> pa.Table:
    """select_rows over a parquet file, reading row groups until every licence has enough."""
    f = pq.ParquetFile(path)
    seen = dict.fromkeys(LICENCES, 0)
    groups = []
    for i in range(f.num_row_groups):
        g = f.read_row_group(i)
        groups.append(g)
        for lic in LICENCES:
            seen[lic] += pc.sum(pc.equal(g[LICENCE_COLUMN], lic)).as_py() or 0
        if all(c >= ROWS_PER_LICENCE for c in seen.values()):
            break
    return select_rows(pa.concat_tables(groups))


def select_per_day(table: pa.Table, rows_per_day: dict[str, int] = GATE_ROWS_PER_DAY) -> pa.Table:
    """Day by day in date order, licence by licence in the mapping's order, the first rows.

    The rows are the first rows_per_day[licence] of that licence and day in the table's order.
    A day with fewer rows than asked keeps what it has, with no error.
    """
    pickups = table[PICKUP_COLUMN]
    days = sorted({d for d in pc.cast(pickups, pa.date32()).unique().to_pylist() if d})
    parts = [table.slice(0, 0)]
    for day in days:
        start = dt.datetime.combine(day, dt.time.min)
        end = start + dt.timedelta(days=1)
        on_day = table.filter(pc.and_(pc.greater_equal(pickups, start), pc.less(pickups, end)))
        for lic, n in rows_per_day.items():
            parts.append(on_day.filter(pc.equal(on_day[LICENCE_COLUMN], lic)).slice(0, n))
    return pa.concat_tables(parts)


def select_per_day_from_file(path: Path) -> pa.Table:
    """select_per_day over the days of July in a parquet file, one row group at a time.

    Stops reading when every day is full. FetchError names the first day and licence that
    stays short once the file is read through: a sample with a short day is never built.
    """
    f = pq.ParquetFile(path)
    full = len(GATE_DAYS) * sum(GATE_ROWS_PER_DAY.values())
    first, last = GATE_DAYS[0], GATE_DAYS[-1] + dt.timedelta(days=1)
    kept = f.schema_arrow.empty_table()
    for i in range(f.num_row_groups):
        group = f.read_row_group(i)
        pickups = group[PICKUP_COLUMN]
        in_july = pc.and_(
            pc.greater_equal(pickups, dt.datetime.combine(first, dt.time.min)),
            pc.less(pickups, dt.datetime.combine(last, dt.time.min)),
        )
        kept = select_per_day(pa.concat_tables([kept, group.filter(in_july)]))
        if kept.num_rows == full:
            break
    pickups = pc.cast(kept[PICKUP_COLUMN], pa.date32()).to_pylist()
    got = Counter(zip(pickups, kept[LICENCE_COLUMN].to_pylist(), strict=True))
    for day in GATE_DAYS:
        for lic, n in GATE_ROWS_PER_DAY.items():
            if got[(day, lic)] < n:
                raise FetchError(f"{day} licence {lic} has {got[(day, lic)]} rows, fewer than {n}")
    return kept


def first_difference(a: pa.Table, b: pa.Table) -> str | None:
    """None when equal, else a text naming the first differing row and column."""
    if a.schema != b.schema:
        return f"schema differs: {a.schema.to_string()} vs {b.schema.to_string()}"
    if a.num_rows != b.num_rows:
        return f"row count differs: {a.num_rows} vs {b.num_rows}"
    best: tuple[int, str] | None = None
    for name in a.column_names:
        ca, cb = a[name].to_pylist(), b[name].to_pylist()
        for i, (x, y) in enumerate(zip(ca, cb, strict=True)):
            if x != y and not (x != x and y != y):  # NaN equals NaN
                if best is None or i < best[0]:
                    best = (i, name)
                break
    if best is None:
        return None
    row, col = best
    return f"first difference at row {row}, column {col}"


# each committed sample, the function that selects its rows from the full month, and its rule
SAMPLES = (
    (SAMPLE_NAME, select_from_file, SELECTION_RULE),
    (GATE_SAMPLE_NAME, select_per_day_from_file, GATE_SELECTION_RULE),
)


def _entry(source: Path, url: str, fixture: Path, rule: str, rows: int) -> dict:
    return {
        "file": fixture.name,
        "source_url": url,
        "source_sha256": sha256_file(source),
        "source_size_bytes": source.stat().st_size,
        "license_name": LICENCE_NAME,
        "license_url": LICENCE_URL,
        "selection_rule": rule,
        "sha256": sha256_file(fixture),
        "rows": rows,
    }


def build_manifest(out: Path, sample: Path) -> dict:
    trips, zones = out / TRIPS_NAME, out / ZONES_NAME
    files = []
    for name, _, rule in SAMPLES:
        rows = pq.ParquetFile(sample / name).metadata.num_rows
        entry = _entry(trips, TRIPS_URL, sample / name, rule, rows)
        if name == GATE_SAMPLE_NAME:
            entry["rows_per_day"] = dict(GATE_ROWS_PER_DAY)
        files.append(entry)
    rows = pacsv.read_csv(sample / ZONES_NAME).num_rows
    rule = "The whole file, copied unchanged."
    files.append(_entry(zones, ZONES_URL, sample / ZONES_NAME, rule, rows))
    return {"files": files}


def write_sample(out: Path, sample: Path) -> None:
    sample.mkdir(parents=True, exist_ok=True)
    for name, select, _ in SAMPLES:
        pq.write_table(select(out / TRIPS_NAME), sample / name, compression="zstd")
    (sample / ZONES_NAME).write_bytes((out / ZONES_NAME).read_bytes())
    manifest = build_manifest(out, sample)
    (sample / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n")


def verify(out: Path, sample: Path) -> int:
    manifest = json.loads((sample / MANIFEST_NAME).read_text())
    by_file = {f["file"]: f for f in manifest["files"]}
    trips = out / TRIPS_NAME
    for name, select, _ in SAMPLES:
        entry = by_file[name]
        ensure(entry["source_url"], trips, entry["source_size_bytes"])
        digest = sha256_file(trips)
        if digest != entry["source_sha256"]:
            print(f"FAIL: {trips} sha256 {digest} != recorded {entry['source_sha256']}")
            return 1
        diff = first_difference(select(trips), pq.read_table(sample / name))
        if diff:
            print(f"FAIL: {name}: {diff}")
            return 1
        print(f"OK: {name}: {entry['rows']} rows equal the fixture, source sha256 {digest}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--out", type=Path, required=True, help="directory for the full files")
    p.add_argument("--sample", type=Path, help="write the fixture files and SOURCES.json here")
    p.add_argument("--verify", type=Path, help="check the fixture here against the full file")
    args = p.parse_args(argv)
    try:
        if args.verify:
            return verify(args.out, args.verify)
        ensure(TRIPS_URL, args.out / TRIPS_NAME, None)
        ensure(ZONES_URL, args.out / ZONES_NAME, None)
        if args.sample:
            write_sample(args.out, args.sample)
    except FetchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
