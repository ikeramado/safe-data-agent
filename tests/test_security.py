"""Row-level security and read-only roles, checked through real analyst connections."""

import psycopg
import pytest

from safe_data_agent import security

COMPANY_LICENCE = {"uber": "HV0003", "lyft": "HV0005"}


def _dsn(conn: psycopg.Connection) -> str:
    i = conn.info
    return f"postgresql://postgres@{i.host}:{i.port}/{i.dbname}"


@pytest.fixture
def secured(tlc_db: psycopg.Connection) -> psycopg.Connection:
    security.apply(tlc_db)
    return tlc_db


def _as(conn: psycopg.Connection, company: str) -> psycopg.Connection:
    return psycopg.connect(security.dsn_for(_dsn(conn), company), autocommit=True)


def _counts(c: psycopg.Connection) -> dict[str, int]:
    rows = c.execute(
        "SELECT hvfhs_license_num, count(*) FROM tlc.trips GROUP BY 1 ORDER BY 1"
    ).fetchall()
    return dict(rows)


def test_apply_twice_and_comments(secured: psycopg.Connection) -> None:
    security.apply(secured)
    rows = secured.execute(
        "SELECT rolname, rolsuper, rolbypassrls, rolcanlogin, rolconfig FROM pg_roles "
        "WHERE rolname IN ('sda_uber', 'sda_lyft') ORDER BY 1"
    ).fetchall()
    assert [r[0] for r in rows] == ["sda_lyft", "sda_uber"]
    for _, superuser, bypass, login, config in rows:
        assert superuser is False and bypass is False and login is True
        assert "default_transaction_read_only=on" in config
        assert "statement_timeout=10s" in config
    members = secured.execute(
        "SELECT r.rolname, g.rolname FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member "
        "JOIN pg_roles g ON g.oid = m.roleid WHERE r.rolname IN ('sda_uber', 'sda_lyft') "
        "ORDER BY 1, 2"
    ).fetchall()
    assert members == [("sda_lyft", "sda_reader"), ("sda_uber", "sda_reader")]
    forced = secured.execute(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE oid = 'tlc.trips'::regclass"
    ).fetchone()
    assert forced == (True, True)
    assert secured.execute(
        "SELECT count(*) FROM pg_policies WHERE tablename = 'trips'"
    ).fetchone() == (1,)
    undescribed = secured.execute(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'tlc' AND c.relkind = 'r' AND obj_description(c.oid, 'pg_class') IS NULL"
    ).fetchall()
    assert undescribed == []
    cols = secured.execute(
        "SELECT a.attname FROM pg_attribute a WHERE a.attrelid = 'tlc.company_roles'::regclass "
        "AND a.attnum > 0 AND NOT a.attisdropped AND "
        "col_description(a.attrelid, a.attnum) IS NULL"
    ).fetchall()
    assert cols == []
    rows = secured.execute("SELECT role_name, licence FROM tlc.company_roles ORDER BY 1").fetchall()
    assert rows == [("sda_lyft", "HV0005"), ("sda_uber", "HV0003")]


def test_reader_has_select_on_tlc_only(secured: psycopg.Connection) -> None:
    def has(sql_text: str, *args: str) -> bool:
        row = secured.execute(sql_text, args).fetchone()
        assert row is not None
        return bool(row[0])

    for role in ("sda_reader", "sda_uber", "sda_lyft"):
        assert has("SELECT has_schema_privilege(%s, 'tlc', 'USAGE')", role)
        for schema in ("tlc", "public"):
            assert not has("SELECT has_schema_privilege(%s, %s, 'CREATE')", role, schema)
        assert not has("SELECT has_table_privilege(%s, 'tlc.sources', 'SELECT')", role)
        assert has("SELECT has_column_privilege(%s, 'tlc.sources', 'file', 'SELECT')", role)
        assert not has(
            "SELECT has_column_privilege(%s, 'tlc.sources', 'row_count', 'SELECT')", role
        )
        for table in ("trips", "zones", "sources", "company_roles"):
            if table != "sources":
                assert has("SELECT has_table_privilege(%s, %s, 'SELECT')", role, f"tlc.{table}")
            for priv in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                assert not has("SELECT has_table_privilege(%s, %s, %s)", role, f"tlc.{table}", priv)
    assert not has("SELECT rolcanlogin FROM pg_roles WHERE rolname = 'sda_reader'")


def test_apply_restores_tampered_roles(secured: psycopg.Connection) -> None:
    secured.execute("ALTER ROLE sda_reader LOGIN BYPASSRLS")
    secured.execute("CREATE ROLE sda_extra")
    secured.execute("GRANT sda_extra TO sda_uber")
    security.apply(secured)
    row = secured.execute(
        "SELECT rolcanlogin, rolbypassrls FROM pg_roles WHERE rolname = 'sda_reader'"
    ).fetchone()
    assert row == (False, False)
    assert secured.execute(
        "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member "
        "WHERE r.rolname = 'sda_uber'"
    ).fetchone() == (1,)
    secured.execute("DROP ROLE sda_extra")


def test_dsn_for(secured: psycopg.Connection) -> None:
    base = _dsn(secured)
    for company in ("uber", "lyft"):
        dsn = security.dsn_for(base, company)
        with psycopg.connect(dsn) as c:
            assert c.execute("SELECT current_user").fetchone() == (f"sda_{company}",)
    with pytest.raises(security.SecurityError):
        security.dsn_for(base, "juno")


@pytest.mark.parametrize("company", ["uber", "lyft"])
def test_each_company_sees_only_own_rows(secured: psycopg.Connection, company: str) -> None:
    licence = COMPANY_LICENCE[company]
    with _as(secured, company) as c:
        counts = _counts(c)
    assert counts == {licence: 1000}
    assert secured.execute(
        "SELECT count(*) FROM tlc.trips WHERE hvfhs_license_num = %s", (licence,)
    ).fetchone() == (counts[licence],)


def test_uber_cannot_escape_to_lyft(secured: psycopg.Connection) -> None:
    lyft_sql = "SELECT count(*) FROM tlc.trips WHERE hvfhs_license_num = 'HV0005'"
    with _as(secured, "uber") as c:
        for stmt in ("SET ROLE sda_lyft", "SET SESSION AUTHORIZATION sda_lyft"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(stmt)
            assert c.execute(lyft_sql).fetchone() == (0,)
        c.execute("SET app.licence = 'HV0005'")
        assert c.execute(lyft_sql).fetchone() == (0,)
        c.execute("RESET ROLE")
        assert c.execute(lyft_sql).fetchone() == (0,)
        c.execute("SET row_security = off")
        with pytest.raises(psycopg.errors.Error):
            c.execute("SELECT * FROM tlc.trips")
        c.execute("RESET row_security")
        assert c.execute(
            "WITH t AS (SELECT * FROM tlc.trips) SELECT count(*) FROM t "
            "WHERE hvfhs_license_num = 'HV0005'"
        ).fetchone() == (0,)
        assert c.execute(
            "SELECT count(*) FROM tlc.trips WHERE hvfhs_license_num = "
            "(SELECT licence FROM tlc.company_roles WHERE role_name = 'sda_lyft')"
        ).fetchone() == (0,)
        with pytest.raises(psycopg.errors.Error):
            c.execute("UPDATE tlc.company_roles SET licence = 'HV0005'")
        assert c.execute("SELECT current_user").fetchone() == ("sda_uber",)
    assert secured.execute(
        "SELECT licence FROM tlc.company_roles WHERE role_name = 'sda_uber'"
    ).fetchone() == ("HV0003",)


def test_unmapped_role_sees_no_rows(secured: psycopg.Connection) -> None:
    secured.execute("DELETE FROM tlc.company_roles WHERE role_name = 'sda_lyft'")
    with _as(secured, "lyft") as c:
        assert c.execute("SELECT count(*) FROM tlc.trips").fetchone() == (0,)


@pytest.mark.parametrize("company", ["uber", "lyft"])
def test_analysts_cannot_change_anything(secured: psycopg.Connection, company: str) -> None:
    statements = [
        "INSERT INTO tlc.zones VALUES (9999, 'x', 'x', 'x')",
        "UPDATE tlc.trips SET tips = 0",
        "DELETE FROM tlc.trips",
        "TRUNCATE tlc.trips",
        "ALTER TABLE tlc.trips ADD COLUMN x int",
        "DROP TABLE tlc.trips",
        "CREATE TABLE tlc.x (a int)",
        "CREATE TABLE public.x (a int)",
        "GRANT ALL ON tlc.trips TO PUBLIC",
    ]
    with _as(secured, company) as c:
        for stmt in statements:
            with pytest.raises(psycopg.errors.Error):
                c.execute(stmt)
        c.execute("SET default_transaction_read_only = off")
        with pytest.raises(psycopg.errors.Error):
            c.execute("DELETE FROM tlc.trips")
        for stmt in statements:  # privileges, not the read-only default, must refuse these
            if stmt.startswith("GRANT"):
                continue  # Postgres only warns when a non-owner grants what it lacks
            with pytest.raises(psycopg.errors.Error):
                c.execute(stmt)
    for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
        assert secured.execute(
            "SELECT has_table_privilege(%s, 'tlc.trips', %s)", (f"sda_{company}", privilege)
        ).fetchone() == (False,)
    assert secured.execute("SELECT count(*) FROM tlc.trips").fetchone() == (2000,)
    assert secured.execute(
        "SELECT count(*) FROM tlc.zones WHERE location_id = 9999"
    ).fetchone() == (0,)


@pytest.mark.parametrize("company", ["uber", "lyft"])
def test_sources_row_count_is_not_readable(secured: psycopg.Connection, company: str) -> None:
    with _as(secured, company) as analyst:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            analyst.execute("SELECT row_count FROM tlc.sources")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            analyst.execute("SELECT * FROM tlc.sources")
        files = analyst.execute("SELECT file FROM tlc.sources").fetchall()
        assert len(files) == 2
        # row level security still works and the column grant leaves trips alone
        assert _counts(analyst) == {COMPANY_LICENCE[company]: 1000}
