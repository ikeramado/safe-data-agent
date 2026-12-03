"""Makes zones.json: each taxi zone's outline and its July 2026 trips by company.

  uv run python docs/map/build.py <fhvhv_tripdata_2026-07.parquet> <folder of taxi_zones.zip>

Sources: the TLC's trip file (see docs/data.md) and its taxi zone shapefile,
https://d37ci6vzurychx.cloudfront.net/misc/taxi_zones.zip
(SHA-256 f6d711917bb4340f8f644d5366c51665489eb2d426dd1a4a55677721ae5adf17).
"""

import json
import struct
import sys
from pathlib import Path

import pyarrow.parquet as pq

SCALE = 727  # the city's width in the drawing's units
MIN_STEP = 1.0  # outline points closer than this are dropped


def read_dbf(path):
    raw = path.read_bytes()
    count, header, size = struct.unpack("<IHH", raw[4:12])
    fields, at = [], 32
    while raw[at] != 13:
        fields.append((raw[at : at + 11].split(b"\0")[0].decode(), raw[at + 16]))
        at += 32
    for i in range(count):
        at, row = header + i * size + 1, {}
        for name, length in fields:
            row[name] = raw[at : at + length].decode("latin1").strip()
            at += length
        yield row


def read_shp(path):
    raw, at = path.read_bytes(), 100
    while at < len(raw):
        length = struct.unpack(">I", raw[at + 4 : at + 8])[0] * 2
        shape = raw[at + 8 : at + 8 + length]
        at += 8 + length
        n_parts, n_points = struct.unpack("<II", shape[36:44])
        parts = [*struct.unpack(f"<{n_parts}I", shape[44 : 44 + 4 * n_parts]), n_points]
        start = 44 + 4 * n_parts
        points = [struct.unpack_from("<2d", shape, start + 16 * i) for i in range(n_points)]
        yield [points[a:b] for a, b in zip(parts, parts[1:], strict=False)]


def main(trips, folder):
    shp = next(Path(folder).rglob("*.shp"))
    zones = {}
    for row, rings in zip(read_dbf(shp.with_suffix(".dbf")), read_shp(shp), strict=True):
        zone = zones.setdefault(int(row["LocationID"]), {"name": row["zone"], "rings": []})
        zone["rings"] += rings
    xs = [p[0] for z in zones.values() for r in z["rings"] for p in r]
    ys = [p[1] for z in zones.values() for r in z["rings"] for p in r]
    west, north = min(xs), max(ys)
    k = SCALE / (max(xs) - west)
    for zone in zones.values():
        small = []
        for ring in zone["rings"]:
            out = []
            for x, y in ring:
                p = (round((x - west) * k, 1), round((north - y) * k, 1))
                if not out or abs(p[0] - out[-1][0]) + abs(p[1] - out[-1][1]) >= MIN_STEP:
                    out.append(p)
            if len(out) >= 3:
                small.append(out)
        zone["rings"] = small
    table = pq.read_table(trips, columns=["hvfhs_license_num", "PULocationID"])
    counts = table.group_by(["PULocationID", "hvfhs_license_num"]).aggregate([([], "count_all")])
    names = {"HV0003": "uber", "HV0005": "lyft"}
    for row in counts.to_pylist():
        if row["PULocationID"] in zones:  # 264 and 265 are the TLC's "unknown"
            zones[row["PULocationID"]][names[row["hvfhs_license_num"]]] = row["count_all"]
    keep = [z for _, z in sorted(zones.items()) if z["rings"]]
    out = Path(__file__).with_name("zones.json")
    out.write_text(json.dumps(keep, separators=(",", ":")) + "\n")
    print(len(keep), "zones", out.stat().st_size, "bytes")


if __name__ == "__main__":
    main(*sys.argv[1:])
