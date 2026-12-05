"""The readiness rubric, scored on a real database and with one control removed at a time."""

from collections.abc import Callable
from pathlib import Path

import psycopg
import pytest

from safe_data_agent import cli, readiness, security

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def secured(tlc_db: psycopg.Connection) -> psycopg.Connection:
    security.apply(tlc_db)
    tlc_db.execute("ANALYZE")  # a fresh load has no statistics; the audit wants them
    return tlc_db


def _one(conn: psycopg.Connection, name: str) -> readiness.Result:
    return {r.name: r for r in readiness.score(conn)}[name]


def _dsn(conn: psycopg.Connection) -> str:
    i = conn.info
    return f"postgresql://postgres@{i.host}:{i.port}/{i.dbname}"


def _scores(conn: psycopg.Connection) -> dict[str, float]:
    return {r.name: r.score for r in readiness.score(conn)}


def test_rubric_items_and_sources(secured: psycopg.Connection) -> None:
    results = readiness.score(secured)
    assert [r.name for r in results] == [
        "table_descriptions",
        "column_descriptions",
        "no_sensitive_columns",
        "rls_on_company_tables",
        "agent_cannot_write",
        "large_tables_indexed",
        "statistics_current",
    ]
    assert readiness.ITEMS == tuple(r.name for r in results) and len(readiness.ITEMS) == 7
    assert readiness.SOURCES["large_tables_indexed"] == readiness.PG_DOCS + "indexes.html"
    assert readiness.SOURCES["statistics_current"] == readiness.PG_DOCS + "sql-analyze.html"
    for r in results:
        assert r.source.startswith("http") and r.query.startswith("SELECT")


def test_pattern_matches_no_loaded_column(secured: psycopg.Connection) -> None:
    cols = secured.execute(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema = 'tlc' AND table_name IN ('trips', 'zones')"
    ).fetchall()
    assert len(cols) > 10
    assert [c for c in cols if readiness.is_sensitive(c[1])] == []
    assert not readiness.is_sensitive("base_passenger_fare")
    assert readiness.is_sensitive("rider_email") and readiness.is_sensitive("Driver_Name")


def test_not_personal_allow_list_is_exactly_two_columns(secured: psycopg.Connection) -> None:
    assert set(readiness.NOT_PERSONAL) == {"company_roles.role_name", "sources.licence_name"}
    assert len(readiness.NOT_PERSONAL) == 2
    for entry in readiness.NOT_PERSONAL:
        table, column = entry.split(".")
        assert readiness.is_sensitive(column)  # the exception is needed
        found = secured.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_schema = 'tlc' "
            "AND table_name = %s AND column_name = %s",
            (table, column),
        ).fetchone()
        assert found is not None  # and it names a real column


def test_new_name_column_in_tlc_is_flagged(secured: psycopg.Connection) -> None:
    secured.execute("ALTER TABLE tlc.zones ADD COLUMN customer_name text")
    secured.execute("COMMENT ON COLUMN tlc.zones.customer_name IS 'The customer.'")
    results = {r.name: r for r in readiness.score(secured)}
    assert results["no_sensitive_columns"].score == 0
    assert "zones.customer_name" in results["no_sensitive_columns"].reason


def test_score_100_after_apply(secured: psycopg.Connection) -> None:
    results = readiness.score(secured)
    assert {r.name: r.score for r in results} == {r.name: 100 for r in results}
    assert readiness.total(results) == 100


def test_without_security_apply_scores_below_100(tlc_db: psycopg.Connection) -> None:
    scores = _scores(tlc_db)
    assert scores["rls_on_company_tables"] == 0
    assert readiness.total(readiness.score(tlc_db)) < 100


def _drop_comment(c: psycopg.Connection) -> None:
    c.execute("COMMENT ON COLUMN tlc.trips.hvfhs_license_num IS NULL")


def _drop_table_comment(c: psycopg.Connection) -> None:
    c.execute("COMMENT ON TABLE tlc.zones IS NULL")


def _disable_rls(c: psycopg.Connection) -> None:
    c.execute("ALTER TABLE tlc.trips DISABLE ROW LEVEL SECURITY")


def _grant_insert(c: psycopg.Connection) -> None:
    c.execute("GRANT INSERT ON tlc.trips TO sda_reader")


def _add_rider_email(c: psycopg.Connection) -> None:
    c.execute("ALTER TABLE tlc.zones ADD COLUMN rider_email text")
    c.execute("COMMENT ON COLUMN tlc.zones.rider_email IS 'The rider contact.'")


@pytest.mark.parametrize(
    ("breaker", "item"),
    [
        (_drop_comment, "column_descriptions"),
        (_drop_table_comment, "table_descriptions"),
        (_disable_rls, "rls_on_company_tables"),
        (_grant_insert, "agent_cannot_write"),
        (_add_rider_email, "no_sensitive_columns"),
    ],
)
def test_removing_one_control_drops_only_its_item(
    secured: psycopg.Connection, breaker: Callable[[psycopg.Connection], None], item: str
) -> None:
    breaker(secured)
    scores = _scores(secured)
    assert scores[item] < 100
    assert {k: v for k, v in scores.items() if k != item} == {k: 100 for k in scores if k != item}


def test_force_rls_off_also_drops_rls_item(secured: psycopg.Connection) -> None:
    secured.execute("ALTER TABLE tlc.trips NO FORCE ROW LEVEL SECURITY")
    assert _scores(secured)["rls_on_company_tables"] < 100


def test_ownership_counts_as_write(secured: psycopg.Connection) -> None:
    secured.execute("ALTER TABLE tlc.zones OWNER TO sda_uber")
    assert _scores(secured)["agent_cannot_write"] < 100


def test_no_tlc_schema_scores_zero_with_reason(pg: psycopg.Connection) -> None:
    results = readiness.score(pg)
    assert len(results) == 7
    for r in results:
        assert r.score == 0 and "tlc" in r.reason


def test_large_tables_indexed(secured: psycopg.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    assert readiness.LARGE_TABLE_BYTES == 100 * 1024 * 1024
    assert _one(secured, "large_tables_indexed").score == 100
    assert _one(secured, "large_tables_indexed").reason == "no table over 100 MB"
    row = secured.execute("SELECT pg_relation_size('tlc.trips') - 1").fetchone()
    assert row is not None and row[0] > 0
    monkeypatch.setattr(readiness, "LARGE_TABLE_BYTES", row[0])  # only trips is larger
    bad = _one(secured, "large_tables_indexed")
    assert bad.score == 0
    assert bad.reason == "0 of 1 tables over 100 MB have an index"
    secured.execute("CREATE INDEX t_idx ON tlc.trips (hvfhs_license_num)")
    good = _one(secured, "large_tables_indexed")
    assert good.score == 100
    assert good.reason == "1 of 1 tables over 100 MB have an index"


def test_large_tables_indexed_at_threshold_zero(
    secured: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(readiness, "LARGE_TABLE_BYTES", 0)
    others = secured.execute(
        "SELECT relname FROM pg_class WHERE relnamespace = 'tlc'::regnamespace "
        "AND relkind = 'r' AND relname <> 'trips'"
    ).fetchall()
    assert len(others) > 0
    for (name,) in others:
        secured.execute(f"TRUNCATE tlc.{name}")  # an empty table is not larger than 0
    row = secured.execute("SELECT pg_relation_size('tlc.trips')").fetchone()
    assert row is not None and row[0] > 0
    bad = _one(secured, "large_tables_indexed")
    assert bad.score == 0
    assert bad.reason == "0 of 1 tables over 100 MB have an index"
    secured.execute("CREATE INDEX t_idx ON tlc.trips (hvfhs_license_num)")
    assert _one(secured, "large_tables_indexed").score == 100


def test_statistics_current_with_no_plain_table_scores_zero(pg: psycopg.Connection) -> None:
    pg.execute("CREATE SCHEMA tlc")
    r = _one(pg, "statistics_current")
    assert r.score == 0
    assert r.reason == "no tables found in schema tlc"


def test_partitioned_parent_is_left_out(
    secured: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    secured.execute("CREATE TABLE tlc.part (d date) PARTITION BY RANGE (d)")
    secured.execute("COMMENT ON TABLE tlc.part IS 'A partitioned parent.'")
    monkeypatch.setattr(readiness, "LARGE_TABLE_BYTES", -1)  # every relation counts as large
    n = secured.execute(
        "SELECT count(*) FROM pg_class WHERE relnamespace = 'tlc'::regnamespace AND relkind = 'r'"
    ).fetchone()
    assert n is not None and n[0] > 0
    assert f"of {n[0]} tables over 100 MB" in _one(secured, "large_tables_indexed").reason
    assert f"of {n[0]} tables have" in _one(secured, "statistics_current").reason


def test_statistics_current_fresh_load_then_analyze(tlc_db: psycopg.Connection) -> None:
    fresh = _one(tlc_db, "statistics_current")
    assert fresh.score < 100
    assert "tables have a row estimate" in fresh.reason and not fresh.reason.startswith("0 of 0")
    tlc_db.execute("ANALYZE")
    done = _one(tlc_db, "statistics_current")
    assert done.score == 100
    count = done.reason.split(" ")[2]
    assert done.reason == f"{count} of {count} tables have a row estimate"


def test_optimize_then_all_new_items_and_rls_are_100(
    tlc_db: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    security.apply(tlc_db)  # no ANALYZE: the load left every table without statistics
    before = _scores(tlc_db)
    assert before["statistics_current"] < 100
    assert before["large_tables_indexed"] == 100  # nothing is over 100 MB yet
    assert cli.main(["optimize", "--dsn", _dsn(tlc_db)]) == 0
    capsys.readouterr()
    scores = _scores(tlc_db)
    assert scores["large_tables_indexed"] == 100
    assert scores["statistics_current"] == 100
    assert scores["rls_on_company_tables"] == 100


def test_sda_load_scores_statistics_current_100(
    pg: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    args = [
        "load", "--dsn", _dsn(pg),
        "--trips", str(FIXTURES / "fhvhv_2026-07_sample.parquet"),
        "--zones", str(FIXTURES / "taxi_zone_lookup.csv"),
        "--manifest", str(FIXTURES / "SOURCES.json"),
    ]  # fmt: skip
    assert cli.main(args) == 0
    capsys.readouterr()
    roles = pg.execute("SELECT reltuples FROM pg_class WHERE oid = 'tlc.company_roles'::regclass")
    row = roles.fetchone()
    assert row is not None and row[0] >= 0  # apply analyzed the table it created
    assert _one(pg, "statistics_current").score == 100


def test_report_lists_new_items(secured: psycopg.Connection) -> None:
    lines = readiness.report(readiness.score(secured)).splitlines()
    for item in ("large_tables_indexed", "statistics_current"):
        assert [ln for ln in lines if ln.startswith(item + ": ")]


def test_report_format(secured: psycopg.Connection) -> None:
    _grant_insert(secured)
    results = readiness.score(secured)
    lines = readiness.report(results).splitlines()
    assert lines[-1] == "total: 85.7/100"
    assert len(lines) == 3 * len(results) + 1
    for i, r in enumerate(results):
        head, source, query = lines[3 * i : 3 * i + 3]
        assert head.startswith(f"{r.name}: {r.score:g}/100 - ")
        assert source == f"  source: {r.source}"
        assert query == f"  query: {r.query}"
    assert lines[12].startswith("agent_cannot_write: 0/100 - ")
