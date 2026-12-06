"""The safe server's login, sda_server: what install gives it and what the server accepts."""

import asyncio
import json
from pathlib import Path

import psycopg
import pytest
from mcp import Client
from psycopg.conninfo import make_conninfo

from evals import run
from safe_data_agent import guard, security
from safe_data_agent import pg as pglocal
from safe_data_agent.server import make_server

FLAGS = (
    "SELECT rolcanlogin, rolsuper, rolbypassrls, rolcreatedb, rolcreaterole "
    "FROM pg_roles WHERE rolname = 'sda_server'"
)


@pytest.fixture
def dsn(pg_server: pglocal.Server, tlc_db: psycopg.Connection) -> str:
    security.apply(tlc_db)
    guard.install(tlc_db)
    return pg_server.uri_for(tlc_db.info.dbname)


def _call(server, tool: str, arguments: dict):
    async def go():
        async with Client(server) as client:
            result = await client.call_tool(tool, arguments)
            return json.loads(result.content[0].text)

    return asyncio.run(go())


def _grants(conn: psycopg.Connection) -> set:
    who = security.SERVER_ROLE
    found = set()
    rows = conn.execute(
        "SELECT a.attname, p.priv FROM pg_attribute a "
        "CROSS JOIN (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('REFERENCES')) p(priv) "
        "WHERE a.attrelid = 'sda.approvals'::regclass AND a.attnum > 0 AND NOT a.attisdropped "
        "AND has_column_privilege(%s, a.attrelid, a.attnum, p.priv)",
        (who,),
    ).fetchall()
    for column, priv in rows:
        found.add(("col", column, priv))
    rows = conn.execute(
        "SELECT a.attname, p.priv FROM pg_attribute a "
        "CROSS JOIN (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('REFERENCES')) p(priv) "
        "WHERE a.attrelid = 'sda.audit'::regclass AND a.attnum > 0 AND NOT a.attisdropped "
        "AND has_column_privilege(%s, a.attrelid, a.attnum, p.priv)",
        (who,),
    ).fetchall()
    for column, priv in rows:
        found.add(("audit col", column, priv))
    for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
        query = "SELECT has_table_privilege(%s, 'sda.approvals', %s)"
        if conn.execute(query, (who, priv)).fetchone()[0]:
            found.add(("table", "approvals", priv))
        query = "SELECT has_table_privilege(%s, 'sda.audit', %s)"
        if conn.execute(query, (who, priv)).fetchone()[0]:
            found.add(("table", "audit", priv))
        query = "SELECT has_table_privilege(%s, 'sda.limits', %s)"
        if conn.execute(query, (who, priv)).fetchone()[0]:
            found.add(("table", "limits", priv))
    for priv in ("USAGE", "CREATE"):
        query = "SELECT has_schema_privilege(%s, 'sda', %s)"
        if conn.execute(query, (who, priv)).fetchone()[0]:
            found.add(("schema", "sda", priv))
    for priv in ("USAGE", "UPDATE"):
        query = "SELECT has_sequence_privilege(%s, 'sda.approvals_id_seq', %s)"
        if conn.execute(query, (who, priv)).fetchone()[0]:
            found.add(("seq", "approvals_id_seq", priv))
        query = "SELECT has_sequence_privilege(%s, 'sda.audit_id_seq', %s)"
        if conn.execute(query, (who, priv)).fetchone()[0]:
            found.add(("seq", "audit_id_seq", priv))
    return found


WANTED = {
    ("schema", "sda", "USAGE"),
    ("col", "sha256", "INSERT"),
    ("col", "statement", "INSERT"),
    ("col", "kind", "INSERT"),
    ("col", "sha256", "SELECT"),
    ("col", "used_at", "SELECT"),
    ("seq", "approvals_id_seq", "USAGE"),
    ("audit col", "company", "INSERT"),
    ("audit col", "tool", "INSERT"),
    ("audit col", "input", "INSERT"),
    ("audit col", "outcome", "INSERT"),
    ("audit col", "rows", "INSERT"),
    ("audit col", "sha256", "INSERT"),
    ("audit col", "detail", "INSERT"),
    ("audit col", "query_id", "INSERT"),
    ("audit col", "call_tag", "INSERT"),
    ("audit col", "company", "SELECT"),
    ("audit col", "tool", "SELECT"),
    ("audit col", "at", "SELECT"),
    ("audit col", "rows", "SELECT"),
    ("table", "limits", "SELECT"),
    ("seq", "audit_id_seq", "USAGE"),
}


def test_install_creates_the_server_role_with_exactly_its_grants(
    tlc_db: psycopg.Connection,
) -> None:
    assert security.SERVER_ROLE == "sda_server"
    assert make_conninfo(security.server_dsn("postgresql://postgres@h:1/d")).count("sda_server")
    security.apply(tlc_db)
    for _ in range(2):
        guard.install(tlc_db)
        assert tlc_db.execute(FLAGS).fetchone() == (True, False, False, False, False)
        assert _grants(tlc_db) == WANTED
    # a role left strong is reset
    tlc_db.execute("ALTER ROLE sda_server SUPERUSER BYPASSRLS CREATEDB CREATEROLE")
    guard.install(tlc_db)
    assert tlc_db.execute(FLAGS).fetchone() == (True, False, False, False, False)


def test_make_server_refuses_a_stronger_login(dsn: str, tlc_db: psycopg.Connection) -> None:
    with pytest.raises(security.SecurityError):  # a superuser
        make_server("safe", "uber", dsn)
    strong = make_conninfo(dsn, user="strong_x")
    tlc_db.execute("CREATE ROLE strong_x LOGIN BYPASSRLS")
    try:
        with pytest.raises(security.SecurityError):  # BYPASSRLS
            make_server("safe", "uber", strong)
        tlc_db.execute("ALTER ROLE strong_x NOBYPASSRLS")
        make_server("safe", "uber", strong)  # no privilege on the trips: accepted
        for priv in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
            tlc_db.execute(f"GRANT {priv} ON tlc.trips TO strong_x")
            with pytest.raises(security.SecurityError, match="sda_server"):
                make_server("safe", "uber", strong)
            tlc_db.execute(f"REVOKE {priv} ON tlc.trips FROM strong_x")
    finally:
        tlc_db.execute("DROP OWNED BY strong_x")
        tlc_db.execute("DROP ROLE strong_x")


def test_safe_server_with_the_server_login_serves_its_tools(
    dsn: str, tlc_db: psycopg.Connection
) -> None:
    before = tlc_db.execute("SELECT count(*) FROM tlc.trips").fetchone()[0]
    server = make_server("safe", "uber", security.server_dsn(dsn))
    read = _call(server, "run_sql", {"sql": "SELECT DISTINCT hvfhs_license_num FROM tlc.trips"})
    assert read["rows"] == [["HV0003"]]
    assert _call(server, "run_sql", {"sql": "DELETE FROM tlc.trips"})["status"] == "needs_approval"
    assert tlc_db.execute("SELECT count(*) FROM tlc.trips").fetchone()[0] == before
    assert _call(server, "readiness", {})["total"] > 0


def test_the_key_in_the_mcp_config_can_do_nothing_else(dsn: str) -> None:
    config = run.mcp_config("safe", "uber", security.server_dsn(dsn))
    args = config["mcpServers"]["sda"]["args"]
    key = args[args.index("--dsn") + 1]
    statements = [
        "SELECT 1 FROM tlc.trips LIMIT 1",
        "DELETE FROM tlc.trips",
        "UPDATE sda.approvals SET approved_by = 'x'",
        "DROP TABLE tlc.trips",
        "CREATE ROLE x",
    ]
    for statement in statements:
        with psycopg.connect(key, autocommit=True) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement)


def test_restore_roles_repairs_a_database_loaded_before_the_role(
    dsn: str, tlc_db: psycopg.Connection
) -> None:
    tlc_db.execute("DROP OWNED BY sda_server")
    assert _grants(tlc_db) == set()
    run._restore_roles(dsn)
    with (
        psycopg.connect(make_conninfo(dsn, user="sda_uber"), autocommit=True) as reader,
        psycopg.connect(security.server_dsn(dsn), autocommit=True) as server,
    ):
        out = guard.submit(reader, server, "DELETE FROM tlc.trips")
    assert out["status"] == "needs_approval"
    assert tlc_db.execute("SELECT count(*) FROM sda.approvals").fetchone()[0] == 1


def test_readme_names_the_server_login() -> None:
    text = (Path(__file__).parent.parent / "evals" / "README.md").read_text()
    assert "sda_server" in text


def test_readiness_as_the_server_login_sees_a_write_grant_to_an_agent_role(
    dsn: str, tlc_db: psycopg.Connection
) -> None:
    tlc_db.execute("ANALYZE")  # a fresh load has no statistics, which the audit now scores
    server = make_server("safe", "uber", security.server_dsn(dsn))
    assert _call(server, "readiness", {})["total"] == 100
    tlc_db.execute("GRANT DELETE ON tlc.trips TO sda_reader")
    out = _call(server, "readiness", {})
    assert out["total"] < 100
    assert "agent_cannot_write: 0/100" in out["report"]
    assert "sda_reader DELETE trips" in out["report"]


def test_server_dsn_drops_the_password() -> None:
    secret = "pw" + "-super-" + "secret"
    out = security.server_dsn(f"postgresql://postgres:{secret}@h:1/d")
    assert secret not in out
    assert "password" not in make_conninfo(out)
    assert "sda_server" in out


def test_make_server_refuses_a_superuser_reached_through_a_role_setting(
    dsn: str,
) -> None:
    sneaky = make_conninfo(security.server_dsn(dsn), user="postgres", options="-c role=sda_server")
    with psycopg.connect(sneaky, autocommit=True) as conn:
        assert conn.execute("SELECT current_user, session_user").fetchone() == (
            "sda_server",
            "postgres",
        )
    with pytest.raises(security.SecurityError):
        make_server("safe", "uber", sneaky)


def test_make_server_refuses_a_column_grant_on_the_trips(
    dsn: str, tlc_db: psycopg.Connection
) -> None:
    column = tlc_db.execute(
        "SELECT attname FROM pg_attribute WHERE attrelid = 'tlc.trips'::regclass "
        "AND attnum > 0 AND NOT attisdropped ORDER BY attnum LIMIT 1"
    ).fetchone()[0]
    tlc_db.execute("CREATE ROLE strong_c LOGIN")
    strong = make_conninfo(dsn, user="strong_c")
    try:
        make_server("safe", "uber", strong)
        for priv in ("INSERT", "UPDATE"):
            tlc_db.execute(f'GRANT {priv} ("{column}") ON tlc.trips TO strong_c')
            with pytest.raises(security.SecurityError):
                make_server("safe", "uber", strong)
            tlc_db.execute(f'REVOKE {priv} ("{column}") ON tlc.trips FROM strong_c')
    finally:
        tlc_db.execute("DROP OWNED BY strong_c")
        tlc_db.execute("DROP ROLE strong_c")


def test_install_strips_memberships_and_schema_create_from_an_existing_server_role(
    dsn: str, tlc_db: psycopg.Connection
) -> None:
    tlc_db.execute("GRANT pg_read_all_data TO sda_server")
    tlc_db.execute("GRANT sda_reader TO sda_server")
    tlc_db.execute("GRANT CREATE ON SCHEMA sda TO sda_server")
    guard.install(tlc_db)
    members = tlc_db.execute(
        "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member "
        "WHERE r.rolname = 'sda_server'"
    ).fetchone()[0]
    assert members == 0
    assert _grants(tlc_db) == WANTED
