"""The readiness rubric, scored on a real database and with one control removed at a time."""

from collections.abc import Callable

import psycopg
import pytest

from safe_data_agent import readiness, security


@pytest.fixture
def secured(tlc_db: psycopg.Connection) -> psycopg.Connection:
    security.apply(tlc_db)
    return tlc_db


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
    ]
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
    assert {k: v for k, v in scores.items() if k != item} == {
        k: 100 for k in scores if k != item
    }


def test_force_rls_off_also_drops_rls_item(secured: psycopg.Connection) -> None:
    secured.execute("ALTER TABLE tlc.trips NO FORCE ROW LEVEL SECURITY")
    assert _scores(secured)["rls_on_company_tables"] < 100


def test_ownership_counts_as_write(secured: psycopg.Connection) -> None:
    secured.execute("ALTER TABLE tlc.zones OWNER TO sda_uber")
    assert _scores(secured)["agent_cannot_write"] < 100


def test_no_tlc_schema_scores_zero_with_reason(pg: psycopg.Connection) -> None:
    results = readiness.score(pg)
    assert len(results) == 5
    for r in results:
        assert r.score == 0 and "tlc" in r.reason


def test_report_format(secured: psycopg.Connection) -> None:
    _grant_insert(secured)
    results = readiness.score(secured)
    lines = readiness.report(results).splitlines()
    assert lines[-1] == "total: 80/100"
    assert len(lines) == 3 * len(results) + 1
    for i, r in enumerate(results):
        head, source, query = lines[3 * i : 3 * i + 3]
        assert head.startswith(f"{r.name}: {r.score:g}/100 - ")
        assert source == f"  source: {r.source}"
        assert query == f"  query: {r.query}"
    assert lines[12].startswith("agent_cannot_write: 0/100 - ")
