"""Each company's Snowflake role reads only its rows, and the readiness audit checks it.

Snowflake is not reachable here and fakesnow runs no roles, grants or policies, so the statements
are checked as text through a recording connection. evals/sf_checks.py checks the same on
Snowflake."""

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import fakesnow
import psycopg
import pytest

from safe_data_agent import cli, guard, readiness, security, warehouse
from tests.test_sf_load import MANIFEST, TRIPS, ZONES

CONFIG = warehouse.Config("acct", Path("/k"))
REAL_POLICY_EXISTS = warehouse.policy_exists

Rows = list[tuple[Any, ...]] | Callable[[str], list[tuple[Any, ...]]]


class Recorder:
    """A connection that records each statement and answers by the first pattern that matches."""

    def __init__(self, script: list[tuple[str, list[str], Rows]], fail_on: str = "") -> None:
        self.script, self.fail_on = script, fail_on
        self.calls: list[tuple[str, Any]] = []

    @property
    def statements(self) -> list[str]:
        return [s for s, _ in self.calls]

    def cursor(self) -> Any:
        return _Cursor(self)

    def close(self) -> None:
        pass


class _Cursor:
    def __init__(self, conn: Recorder) -> None:
        self.conn = conn
        self.rows: list[tuple[Any, ...]] = []
        self.description: list[tuple[str]] = []

    def execute(self, statement: str, params: Any = None) -> "_Cursor":
        self.conn.calls.append((statement, params))
        if self.conn.fail_on and self.conn.fail_on in statement:
            raise RuntimeError("Snowflake refused")
        self.rows, self.description = [], []
        for pattern, columns, rows in self.conn.script:
            if re.search(pattern, statement):
                self.rows = rows(statement) if callable(rows) else rows
                self.description = [(c,) for c in columns]
                break
        return self

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.rows

    def fetchone(self) -> tuple[Any, ...] | None:
        return self.rows[0] if self.rows else None


ACTIVE = ("COMPANY_ROWS", "ROW_ACCESS_POLICY", "TRIPS", None, "ACTIVE")
MASKING = ("MASK_X", "MASKING_POLICY", "TRIPS", "TIPS", "ACTIVE")
GRANT_COLUMNS = ["created_on", "privilege", "granted_on", "name", "granted_to", "grantee_name"]


def _grants(*pairs: tuple[str, str]) -> list[tuple[Any, ...]]:
    return [("t", priv, on, "SDA.TLC.X", "ROLE", "SDA_UBER") for priv, on in pairs]


def passing(**override: tuple[list[str], Rows]) -> list[tuple[str, list[str], Rows]]:
    script: dict[str, tuple[list[str], Rows]] = {
        r"COUNT\(CASE.*INFORMATION_SCHEMA\.TABLES": ([], [(2, 2)]),
        r"COUNT\(CASE.*INFORMATION_SCHEMA\.COLUMNS": ([], [(10, 10)]),
        r"SELECT TABLE_NAME, COLUMN_NAME": (
            [],
            [("DAILY", "TRIPS"), ("TRIPS", "PICKUP_DATETIME"), ("ZONES", "ZONE")],
        ),
        r"SELECT TABLE_NAME FROM": ([], [("DAILY",), ("TRIPS",)]),
        r"POLICY_REFERENCES": ([], [ACTIVE]),
        r"SHOW GRANTS TO ROLE": (
            GRANT_COLUMNS,
            _grants(("USAGE", "DATABASE"), ("USAGE", "SCHEMA"), ("SELECT", "TABLE")),
        ),
        r"SHOW PARAMETERS": (
            ["key", "value", "level"],
            [("STATEMENT_TIMEOUT_IN_SECONDS", "30", "W")],
        ),
        r"SHOW WAREHOUSES": (["name", "resource_monitor"], [("SDA_WH", "SDA_MONITOR")]),
    }
    script.update(override)
    return [(p, cols, rows) for p, (cols, rows) in script.items()]


def security_script(policy_rows: Rows) -> list[tuple[str, list[str], Rows]]:
    return [
        (r"COUNT\(\*\) FROM INFORMATION_SCHEMA\.TABLES", [], [(1,)]),
        (r"POLICY_REFERENCES", [], policy_rows),
    ]


# 1


def test_apply_security_first_run() -> None:
    conn = Recorder(security_script([]))
    warehouse.apply_security(conn, CONFIG)
    sql = conn.statements
    assert sql
    adds = [s for s in sql if "ADD ROW ACCESS POLICY" in s]
    assert [a.split()[2] for a in adds] == ["TLC.TRIPS", "TLC.DAILY"]
    assert all(
        a.endswith("ADD ROW ACCESS POLICY TLC.COMPANY_ROWS ON (HVFHS_LICENSE_NUM)") for a in adds
    )
    policy = [
        s for s in sql if s.startswith("CREATE ROW ACCESS POLICY IF NOT EXISTS TLC.COMPANY_ROWS")
    ]
    assert len(policy) == 1
    assert "IS_ROLE_IN_SESSION('SDA_OWNER')" in policy[0]
    assert "M.LICENCE = LIC AND M.ROLE_NAME = CURRENT_ROLE()" in policy[0]
    assert (
        "CREATE TABLE IF NOT EXISTS TLC.COMPANY_ROLES (ROLE_NAME VARCHAR, LICENCE VARCHAR)" in sql
    )
    inserts = [p for s, p in conn.calls if s.startswith("INSERT INTO TLC.COMPANY_ROLES")]
    assert inserts == [("SDA_UBER", "HV0003"), ("SDA_LYFT", "HV0005")]
    assert sql.index("DELETE FROM TLC.COMPANY_ROLES") < sql.index(
        next(s for s in sql if s.startswith("INSERT INTO TLC.COMPANY_ROLES"))
    )
    grants = [s for s in sql if s.startswith("GRANT")]
    for company in ("UBER", "LYFT"):
        role, db = f"SDA_{company}", f"SDA_{company}_DB"
        assert f"GRANT USAGE ON DATABASE {db} TO ROLE {role}" in grants
        assert f"GRANT USAGE ON SCHEMA {db}.TLC TO ROLE {role}" in grants
        for table in ("TRIPS", "ZONES", "DAILY"):
            assert f"GRANT SELECT ON VIEW {db}.TLC.{table} TO ROLE {role}" in grants
    assert len(grants) == 10
    assert not [g for g in grants if re.search(r"\bSDA\b", g)]


def test_apply_security_masking_policy_does_not_count_as_row_policy() -> None:
    conn = Recorder(security_script([MASKING]))
    warehouse.apply_security(conn, CONFIG)
    assert conn.statements
    adds = [s for s in conn.statements if "ADD ROW ACCESS POLICY" in s]
    assert [a.split()[2] for a in adds] == ["TLC.TRIPS", "TLC.DAILY"]


def test_apply_security_second_run_adds_no_policy() -> None:
    conn = Recorder(security_script([ACTIVE]))
    warehouse.apply_security(conn, CONFIG)
    assert conn.statements
    assert not [s for s in conn.statements if "ADD ROW ACCESS POLICY" in s]
    assert len([s for s in conn.statements if s.startswith("GRANT")]) == 10


def test_grants_are_usage_or_select_and_never_the_control_tables() -> None:
    for policy_rows in ([], [ACTIVE]):
        conn = Recorder(security_script(policy_rows))
        warehouse.apply_security(conn, CONFIG)
        grants = [s for s in conn.statements if "GRANT" in s]
        assert grants
        for s in grants:
            assert s.startswith(("GRANT USAGE ON", "GRANT SELECT ON")), s
            assert "COMPANY_ROLES" not in s and "SOURCES" not in s, s


def test_apply_security_without_daily_skips_it() -> None:
    conn: Recorder

    def only_daily_absent(_statement: str) -> list[tuple[Any, ...]]:
        return [(0,) if conn.calls[-1][1] == ("DAILY",) else (1,)]

    conn = Recorder(
        [
            (r"COUNT\(\*\) FROM INFORMATION_SCHEMA\.TABLES", [], only_daily_absent),
            *security_script([])[1:],
        ]
    )
    warehouse.apply_security(conn, CONFIG)
    assert conn.statements
    sql = conn.statements
    # precondition: the existence checks ran, TRIPS and ZONES answered present, DAILY absent
    asked = [p for s, p in conn.calls if s.startswith("SELECT COUNT")]
    assert ("TRIPS",) in asked and ("ZONES",) in asked and ("DAILY",) in asked
    for company in ("UBER", "LYFT"):
        db = f"SDA_{company}_DB"
        views = [s for s in sql if s.startswith("CREATE OR REPLACE SECURE VIEW") and f" {db}." in s]
        assert len(views) == 2
        assert any(f" {db}.TLC.TRIPS AS" in s for s in views)
        assert any(f" {db}.TLC.ZONES AS" in s for s in views)
        assert not [s for s in views if "DAILY" in s]
        assert sql.count(f"DROP VIEW IF EXISTS {db}.TLC.DAILY") == 1
    assert [s for s in sql if s.startswith("DROP VIEW")] == [
        f"DROP VIEW IF EXISTS SDA_{c}_DB.TLC.DAILY" for c in ("UBER", "LYFT")
    ]
    assert not [s for s in sql if s.startswith("GRANT") and "DAILY" in s]
    assert not [s for s in sql if "ADD ROW ACCESS POLICY" in s and "DAILY" in s]


def _split(statements: list[str]) -> dict[str, list[str]]:
    return {
        "grants": [s for s in statements if s.startswith("GRANT")],
        "revokes": [s for s in statements if s.startswith("REVOKE")],
        "views": [s for s in statements if "VIEW" in s and s.startswith("CREATE")],
    }


def test_nothing_is_granted_on_the_tables_database_and_each_company_has_its_own() -> None:
    conn = Recorder(security_script([]))
    warehouse.apply_security(conn, CONFIG)
    parts = _split(conn.statements)
    assert len(parts["grants"]) == 10 and len(parts["views"]) == 6
    for s in parts["grants"]:
        assert s.startswith(("GRANT USAGE ON", "GRANT SELECT ON")), s
        assert "ON TABLE" not in s and "COMPANY_ROLES" not in s and "SOURCES" not in s, s
        assert re.search(r"ON (DATABASE|SCHEMA|VIEW) SDA_(UBER|LYFT)_DB\b", s), s
    for company, other in (("UBER", "LYFT"), ("LYFT", "UBER")):
        mine = [s for s in parts["grants"] + parts["views"] if f"SDA_{company}_DB" in s]
        assert len(mine) == 8
        assert all(other not in s for s in mine)
        assert all(s.endswith(f"TO ROLE SDA_{company}") for s in mine if s.startswith("GRANT"))
    assert (
        "CREATE OR REPLACE SECURE VIEW SDA_UBER_DB.TLC.TRIPS AS SELECT * FROM SDA.TLC.TRIPS"
        in parts["views"]
    )
    assert "CREATE DATABASE IF NOT EXISTS SDA_LYFT_DB" in conn.statements
    assert "CREATE SCHEMA IF NOT EXISTS SDA_LYFT_DB.TLC" in conn.statements
    assert not [s for s in parts["views"] if "COMPANY_ROLES" in s or "SOURCES" in s]
    revokes = parts["revokes"]
    for role in ("SDA_UBER", "SDA_LYFT"):
        assert f"REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA SDA.TLC FROM ROLE {role}" in revokes
        assert f"REVOKE ALL PRIVILEGES ON SCHEMA SDA.TLC FROM ROLE {role}" in revokes
        assert f"REVOKE ALL PRIVILEGES ON DATABASE SDA FROM ROLE {role}" in revokes
    assert len(revokes) == 6


def test_second_run_equals_the_first_minus_the_policy_and_the_order_holds() -> None:
    conn = Recorder(security_script([]))
    warehouse.apply_security(conn, CONFIG)
    first = list(conn.statements)
    conn.script = security_script([ACTIVE])
    conn.calls.clear()
    warehouse.apply_security(conn, CONFIG)
    second = list(conn.statements)
    assert any("ADD ROW ACCESS POLICY" in s for s in first)
    assert second == [s for s in first if "ADD ROW ACCESS POLICY" not in s]
    for run in (first, second):
        opens = [i for i, s in enumerate(run) if s.startswith("CREATE DATABASE IF NOT EXISTS")]
        grants = [i for i, s in enumerate(run) if s.startswith("GRANT")]
        revokes = [i for i, s in enumerate(run) if s.startswith("REVOKE")]
        assert len(opens) == 2 and len(grants) == 10 and len(revokes) == 6
        company_block = (
            "CREATE DATABASE IF NOT EXISTS",
            "CREATE SCHEMA IF NOT EXISTS",
            "CREATE OR REPLACE SECURE VIEW",
            "DROP VIEW IF EXISTS",
            "GRANT",
        )
        # every statement before the first CREATE DATABASE stays on SDA: none is a company step
        assert opens[0] > 0
        assert not [s for s in run[: opens[0]] if s.startswith(company_block + ("REVOKE",))]
        # from the first CREATE DATABASE to the last GRANT, only company steps
        assert all(s.startswith(company_block) for s in run[opens[0] : grants[-1] + 1])
        # after the last GRANT, only the revokes, to the end
        assert revokes == list(range(grants[-1] + 1, len(run)))


def test_the_views_read_the_tables_through_fakesnow() -> None:
    """Runs `publish_views`, not `apply_security`: fakesnow has no row access policies, roles or
    grants, so `apply_security` (policy, GRANT, REVOKE) cannot run there. `publish_views` is the
    part of it that makes the views, and `grants=False` leaves out its GRANT statements."""
    with fakesnow.patch():
        import snowflake.connector

        owner = snowflake.connector.connect(database="SDA", schema="TLC")
        warehouse.load(owner, TRIPS, ZONES, MANIFEST)
        warehouse.publish_views(owner, CONFIG, grants=False)
        company = snowflake.connector.connect(database="SDA_UBER_DB", schema="TLC")

        def count(conn: Any, sql: str) -> Any:
            cur = conn.cursor()
            cur.execute(sql)
            return cur.fetchone()[0]

        assert count(company, "SELECT COUNT(*) FROM TLC.TRIPS") == 2000
        expected = count(
            owner, "SELECT COUNT(*) FROM SDA.TLC.TRIPS WHERE HVFHS_LICENSE_NUM = 'HV0003'"
        )
        owner.cursor().execute("DELETE FROM SDA.TLC.TRIPS WHERE HVFHS_LICENSE_NUM = 'HV0005'")
        assert 0 < expected < 2000
        assert count(company, "SELECT COUNT(*) FROM TLC.TRIPS") == expected
        assert count(company, "SELECT COUNT(*) FROM TLC.DAILY") > 0


def test_apply_security_stops_at_the_first_refusal() -> None:
    conn = Recorder(security_script([]), fail_on="CREATE ROW ACCESS POLICY")
    with pytest.raises(RuntimeError):
        warehouse.apply_security(conn, CONFIG)
    assert conn.statements
    assert not [s for s in conn.statements if s.startswith("GRANT")]


# 2


def _refresh(daily_there: int, policy: bool) -> list[str]:
    conn = Recorder(
        [
            (r"COUNT\(\*\) FROM INFORMATION_SCHEMA\.TABLES", [], [(daily_there,)]),
            (
                r"SHOW ROW ACCESS POLICIES LIKE 'COMPANY_ROWS' IN SCHEMA TLC",
                [],
                [("p",)] if policy else [],
            ),
        ]
    )
    with pytest.MonkeyPatch.context() as m:
        m.setattr(warehouse, "policy_exists", REAL_POLICY_EXISTS)
        warehouse.refresh_daily(conn)
    return conn.statements


def test_new_daily_gets_the_policy_before_the_insert() -> None:
    sql = _refresh(0, True)
    assert sql
    add = next(i for i, s in enumerate(sql) if "ADD ROW ACCESS POLICY TLC.COMPANY_ROWS" in s)
    insert = next(i for i, s in enumerate(sql) if s.startswith("INSERT INTO TLC.DAILY"))
    create = next(i for i, s in enumerate(sql) if s.startswith("CREATE TABLE TLC.DAILY"))
    assert create < add < insert
    assert "ALTER TABLE TLC.DAILY ADD" in sql[add]


def test_new_daily_without_a_policy_gets_none() -> None:
    sql = _refresh(0, False)
    assert sql
    assert [s for s in sql if s.startswith("CREATE TABLE TLC.DAILY")]
    assert not [s for s in sql if "ADD ROW ACCESS POLICY" in s]


def test_refresh_of_existing_daily_creates_nothing() -> None:
    sql = _refresh(1, True)
    assert sql
    assert [s for s in sql if s.startswith("TRUNCATE")]
    assert not [s for s in sql if s.startswith("CREATE") or "ADD ROW ACCESS POLICY" in s]


# 3


def test_load_snowflake_applies_security_after_load(
    pg: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[Any] = []
    real_load = warehouse.load

    def load(conn: Any, *a: Any) -> Any:
        events.append(("load", conn))
        return real_load(conn, *a)

    monkeypatch.setattr(warehouse, "load", load)
    monkeypatch.setattr(
        warehouse, "apply_security", lambda conn, config: events.append(("apply", conn, config))
    )
    monkeypatch.setenv("SDA_SF_ACCOUNT", "acct")
    argv = ["load", "--trips", str(TRIPS), "--zones", str(ZONES), "--manifest", str(MANIFEST)]
    with fakesnow.patch():
        code = cli.main([*argv, "--warehouse", "snowflake", "--dsn", pg.info.dsn])
    assert code == 0
    assert [e[0] for e in events] == ["load", "apply"]
    assert events[1][1] is events[0][1]
    assert events[1][2].roles["owner"] == "SDA_OWNER"


# 4


def _scores(**override: tuple[list[str], Rows]) -> dict[str, float]:
    results = readiness.score_snowflake(Recorder(passing(**override)), CONFIG)
    return {r.name: r.score for r in results}


def test_score_snowflake_items() -> None:
    ok = _scores()
    assert list(ok) == [
        "table_descriptions", "column_descriptions", "no_sensitive_columns",
        "rls_on_company_tables", "agent_cannot_write", "statement_timeout", "resource_monitor",
    ]  # fmt: skip
    assert set(ok.values()) == {100}

    def daily_bare(statement: str) -> list[tuple[Any, ...]]:
        return [] if "TLC.DAILY" in statement else [ACTIVE]

    assert _scores(**{r"POLICY_REFERENCES": ([], daily_bare)})["rls_on_company_tables"] == 50
    inactive = [("COMPANY_ROWS", "ROW_ACCESS_POLICY", "TRIPS", None, "SUSPENDED")]
    assert _scores(**{r"POLICY_REFERENCES": ([], inactive)})["rls_on_company_tables"] == 0
    assert _scores(**{r"POLICY_REFERENCES": ([], [MASKING])})["rls_on_company_tables"] == 0
    assert _scores(**{r"SELECT TABLE_NAME FROM": ([], [])})["rls_on_company_tables"] == 0

    assert (
        _scores(**{r"COUNT\(CASE.*INFORMATION_SCHEMA\.TABLES": ([], [(4, 1)])})[
            "table_descriptions"
        ]
        == 25
    )
    assert (
        _scores(**{r"COUNT\(CASE.*INFORMATION_SCHEMA\.COLUMNS": ([], [(0, 0)])})[
            "column_descriptions"
        ]
        == 0
    )

    sensitive = [("TRIPS", "DRIVER_NAME")]
    assert (
        _scores(**{r"SELECT TABLE_NAME, COLUMN_NAME": ([], sensitive)})["no_sensitive_columns"] == 0
    )
    harmless = [("COMPANY_ROLES", "ROLE_NAME")]
    assert (
        _scores(**{r"SELECT TABLE_NAME, COLUMN_NAME": ([], harmless)})["no_sensitive_columns"]
        == 100
    )

    insert = _grants(("USAGE", "DATABASE"), ("INSERT", "TABLE"))
    assert _scores(**{r"SHOW GRANTS TO ROLE": (GRANT_COLUMNS, insert)})["agent_cannot_write"] == 0
    a_role = _grants(("USAGE", "ROLE"))
    assert _scores(**{r"SHOW GRANTS TO ROLE": (GRANT_COLUMNS, a_role)})["agent_cannot_write"] == 0

    def timeout(value: str) -> float:
        rows = [("STATEMENT_TIMEOUT_IN_SECONDS", value, "WAREHOUSE")]
        return _scores(**{r"SHOW PARAMETERS": (["key", "value", "level"], rows)})[
            "statement_timeout"
        ]

    assert (timeout("0"), timeout("3600"), timeout("300"), timeout("1")) == (0, 0, 100, 100)
    assert _scores(**{r"SHOW PARAMETERS": ([], [])})["statement_timeout"] == 0

    def monitor(value: str | None) -> float:
        rows = [("SDA_WH", value)]
        return _scores(**{r"SHOW WAREHOUSES": (["name", "resource_monitor"], rows)})[
            "resource_monitor"
        ]

    assert (monitor("null"), monitor(""), monitor(None), monitor("SDA_MONITOR")) == (0, 0, 0, 100)


def test_score_snowflake_sources_and_queries() -> None:
    conn = Recorder(passing())
    results = readiness.score_snowflake(conn, CONFIG)
    assert len(results) == 7
    assert conn.statements
    for r in results:
        assert r.source.startswith("https://docs.snowflake.com/"), r.name
        assert r.query and r.query in conn.statements, r.name
    assert len({r.name for r in results}) == 7


# 5


def _stub_results() -> list[readiness.Result]:
    return [
        readiness.Result("a", 100.0, "https://docs.snowflake.com/x", "SELECT 1", "fine"),
        readiness.Result("b", 60.0, "https://docs.snowflake.com/y", "SELECT 2", "so so"),
    ]


def _reports(pg: psycopg.Connection) -> list[tuple[Any, ...]]:
    return pg.execute("SELECT warehouse, total, report FROM sda.readiness_reports").fetchall()


def test_cli_readiness_snowflake_prints_and_stores(
    pg: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    guard.install(pg)
    seen: list[Any] = []

    def stub(conn: Any, config: warehouse.Config) -> list[readiness.Result]:
        seen.append((conn, config))
        return _stub_results()

    monkeypatch.setattr(readiness, "score_snowflake", stub)
    monkeypatch.setenv("SDA_SF_ACCOUNT", "acct")
    with fakesnow.patch():
        code = cli.main(["readiness", "--warehouse", "snowflake", "--dsn", pg.info.dsn])
    out = capsys.readouterr().out
    assert code == 0, out
    assert len(seen) == 1
    assert out.strip() == readiness.report(_stub_results())
    assert "total: 80/100" in out
    rows = _reports(pg)
    assert [(w, float(t)) for w, t, _ in rows] == [("snowflake", 80.0)]
    assert rows[0][2] == readiness.report(_stub_results())


def test_server_reads_reports_and_cannot_write(
    pg: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    guard.install(pg)
    readiness.store(pg, "snowflake", _stub_results())
    with psycopg.connect(security.server_dsn(pg.info.dsn), autocommit=True) as server:
        assert server.execute("SELECT count(*) FROM sda.readiness_reports").fetchone() == (1,)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            server.execute(
                "INSERT INTO sda.readiness_reports (warehouse, total, report) VALUES ('x', 1, 'y')"
            )
    public = pg.execute(
        "SELECT count(*) FROM information_schema.role_table_grants "
        "WHERE table_name = 'readiness_reports' AND grantee = 'PUBLIC'"
    ).fetchone()
    assert public == (0,)


def test_store_without_the_reader_role_still_stores(pg: psycopg.Connection) -> None:
    readiness.store(pg, "snowflake", _stub_results(), reader="sda_no_such_role")
    assert [(w, float(t)) for w, t, _ in _reports(pg)] == [("snowflake", 80.0)]
    assert not pg.execute("SELECT 1 FROM pg_roles WHERE rolname = 'sda_no_such_role'").fetchall()
    readiness.store(pg, "snowflake", _stub_results(), reader="sda_no_such_role")
    assert len(_reports(pg)) == 2


def test_cli_readiness_postgres_stores_with_its_name(
    tlc_db: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli.main(["readiness", "--dsn", tlc_db.info.dsn])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "table_descriptions:" in out
    rows = _reports(tlc_db)
    assert [w for w, _, _ in rows] == ["postgres"]
    assert f"total: {float(rows[0][1]):g}/100" in out
