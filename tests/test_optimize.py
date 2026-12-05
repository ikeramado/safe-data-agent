"""load.optimize and `sda optimize`: the index, the statistics, and agent roles without JIT."""

from datetime import date
from pathlib import Path

import psycopg
import pytest

from safe_data_agent import cli, load, metrics, security

FIXTURES = Path(__file__).parent / "fixtures"
INDEX = "trips_company_pickup"


def _dsn(conn: psycopg.Connection) -> str:
    i = conn.info
    return f"postgresql://postgres@{i.host}:{i.port}/{i.dbname}"


def _indexes(conn: psycopg.Connection) -> int:
    row = conn.execute(
        "SELECT count(*) FROM pg_indexes WHERE schemaname = 'tlc' AND indexname = %s", (INDEX,)
    ).fetchone()
    assert row is not None
    return row[0]


def _reltuples(conn: psycopg.Connection) -> float:
    row = conn.execute(
        "SELECT reltuples FROM pg_class WHERE oid = 'tlc.trips'::regclass"
    ).fetchone()
    assert row is not None
    return row[0]


def test_optimize_twice_one_index_and_statistics(tlc_db: psycopg.Connection) -> None:
    assert _indexes(tlc_db) == 0
    assert _reltuples(tlc_db) == -1
    stats = "SELECT count(*) FROM pg_stats WHERE schemaname = 'tlc' AND tablename = 'trips'"
    assert tlc_db.execute(stats).fetchone() == (0,)  # CREATE INDEX alone sets no column stats
    load.optimize(tlc_db)
    load.optimize(tlc_db)
    row = tlc_db.execute(stats).fetchone()
    assert row is not None
    assert row[0] > 0
    assert _indexes(tlc_db) == 1
    assert _reltuples(tlc_db) != -1
    assert _reltuples(tlc_db) > 0


def test_optimize_analyzes_every_table_of_tlc(tlc_db: psycopg.Connection) -> None:
    tlc_db.execute("CREATE TABLE tlc.other (day date, n bigint)")
    tlc_db.execute("INSERT INTO tlc.other VALUES ('2026-07-01', 1), ('2026-07-02', 2)")
    query = "SELECT reltuples FROM pg_class WHERE oid = 'tlc.other'::regclass"
    assert tlc_db.execute(query).fetchone() == (-1,)
    load.optimize(tlc_db)
    assert tlc_db.execute(query).fetchone() == (2,)


def test_optimize_drops_an_invalid_index_and_rebuilds(tlc_db: psycopg.Connection) -> None:
    load.optimize(tlc_db)
    tlc_db.execute(
        "UPDATE pg_index SET indisvalid = false "
        "WHERE indexrelid = 'tlc.trips_company_pickup'::regclass"
    )
    load.optimize(tlc_db)
    row = tlc_db.execute(
        "SELECT indisvalid FROM pg_index WHERE indexrelid = 'tlc.trips_company_pickup'::regclass"
    ).fetchone()
    assert row == (True,)


def test_optimize_without_trips_raises_load_error(pg: psycopg.Connection) -> None:
    with pytest.raises(load.LoadError, match="tlc"):
        load.optimize(pg)


def _plan(conn: psycopg.Connection) -> str:
    query, params = metrics.build(["trips"], None, date(2026, 7, 15), date(2026, 7, 16))
    rows = conn.execute(b"EXPLAIN " + query.as_bytes(conn), params).fetchall()  # type: ignore[arg-type]
    return "\n".join(r[0] for r in rows)


def _big(tlc_db: psycopg.Connection) -> None:
    tlc_db.execute("DELETE FROM tlc.trips")
    tlc_db.execute(
        "INSERT INTO tlc.trips (hvfhs_license_num, pickup_datetime) "
        "SELECT CASE WHEN g % 2 = 0 THEN 'HV0003' ELSE 'HV0005' END, "
        "timestamp '2026-07-01' + (g % 31) * interval '1 day' + (g % 86400) * interval '1 second' "
        "FROM generate_series(1, 200000) g"
    )


def test_index_is_used_by_the_one_day_metric(tlc_db: psycopg.Connection) -> None:
    _big(tlc_db)
    security.apply(tlc_db)
    tlc_db.execute("ANALYZE tlc.trips")
    with psycopg.connect(security.dsn_for(_dsn(tlc_db), "uber"), autocommit=True) as uber:
        assert INDEX not in _plan(uber)
    load.optimize(tlc_db)
    with psycopg.connect(security.dsn_for(_dsn(tlc_db), "uber"), autocommit=True) as uber:
        assert INDEX in _plan(uber)


def test_apply_sets_jit_off_for_agents_only(tlc_db: psycopg.Connection) -> None:
    security.apply(tlc_db)
    assert tlc_db.execute("SHOW jit").fetchone() == ("on",)
    for company in ("uber", "lyft"):
        with psycopg.connect(security.dsn_for(_dsn(tlc_db), company), autocommit=True) as c:
            assert c.execute("SHOW jit").fetchone() == ("off",)
    row = tlc_db.execute(
        "SELECT setconfig FROM pg_db_role_setting s JOIN pg_roles r ON r.oid = s.setrole "
        "WHERE r.rolname = 'sda_reader'"
    ).fetchone()
    assert row is not None
    assert "jit=off" in row[0]


def test_sda_load_optimizes_before_security(
    pg: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    real_load, real_opt, real_apply = load.load, load.optimize, security.apply

    def wrap(name: str, real):  # type: ignore[no-untyped-def]
        def inner(*a, **k):  # type: ignore[no-untyped-def]
            calls.append(name)
            return real(*a, **k)

        return inner

    monkeypatch.setattr(load, "load", wrap("load", real_load))
    monkeypatch.setattr(load, "optimize", wrap("optimize", real_opt))
    monkeypatch.setattr(security, "apply", wrap("apply", real_apply))
    args = [
        "load", "--dsn", _dsn(pg),
        "--trips", str(FIXTURES / "fhvhv_2026-07_sample.parquet"),
        "--zones", str(FIXTURES / "taxi_zone_lookup.csv"),
        "--manifest", str(FIXTURES / "SOURCES.json"),
    ]  # fmt: skip
    assert cli.main(args) == 0
    assert calls == ["load", "optimize", "apply"]
    assert _indexes(pg) == 1


def test_sda_optimize_on_a_loaded_database(
    tlc_db: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _indexes(tlc_db) == 0
    # Roles are cluster-wide: put them in a known state, jit back to the default.
    security.apply(tlc_db)
    for role in ("sda_uber", "sda_lyft", "sda_reader"):
        tlc_db.execute(f"ALTER ROLE {role} RESET jit")
    tlc_db.execute("DROP TABLE tlc.company_roles CASCADE")  # the policy on trips goes too
    with psycopg.connect(security.dsn_for(_dsn(tlc_db), "uber"), autocommit=True) as c:
        assert c.execute("SHOW jit").fetchone() == ("on",)
    assert cli.main(["optimize", "--dsn", _dsn(tlc_db)]) == 0
    assert capsys.readouterr().out.strip() == "optimized"
    assert _indexes(tlc_db) == 1
    stats = "SELECT count(*) FROM pg_stats WHERE schemaname = 'tlc' AND tablename = 'trips'"
    row = tlc_db.execute(stats).fetchone()
    assert row is not None
    assert row[0] > 0
    assert tlc_db.execute("SELECT to_regclass('tlc.company_roles')").fetchone() != (None,)
    with psycopg.connect(security.dsn_for(_dsn(tlc_db), "uber"), autocommit=True) as c:
        assert c.execute("SHOW jit").fetchone() == ("off",)


def test_sda_optimize_without_schema_tlc_fails(
    pg: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["optimize", "--dsn", _dsn(pg)]) == 1
    assert "tlc" in capsys.readouterr().err
