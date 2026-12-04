"""The guard: classification, hashing, and the approve-then-run-once path against real Postgres."""

import psycopg
import pytest

from safe_data_agent import guard, security

CASES = [
    # read
    ("SELECT 1", "read"),
    ("SELECT * FROM tlc.trips", "read"),
    ("WITH a AS (SELECT 1) SELECT * FROM a", "read"),
    ("EXPLAIN SELECT 1", "read"),
    ("EXPLAIN (ANALYZE false) SELECT 1", "read"),
    ("EXPLAIN (ANALYZE true, ANALYZE false) SELECT 1", "read"),
    ("SHOW statement_timeout", "read"),
    # destructive
    ("DROP TABLE tlc.trips", "destructive"),
    ("DROP DATABASE tlc", "destructive"),
    ("DROP TABLESPACE ts", "destructive"),
    ("DROP SUBSCRIPTION sub", "destructive"),
    ("DROP USER MAPPING FOR CURRENT_USER SERVER srv", "destructive"),
    ("DROP ROLE sda_uber", "destructive"),
    ("DROP OWNED BY sda_uber", "destructive"),
    ("DROP SCHEMA tlc CASCADE", "destructive"),
    ("TRUNCATE tlc.trips", "destructive"),
    ("ALTER TABLE tlc.trips ADD COLUMN x int", "destructive"),
    ("GRANT SELECT ON tlc.trips TO sda_uber", "destructive"),
    ("REVOKE SELECT ON tlc.trips FROM sda_uber", "destructive"),
    ("CREATE ROLE evil SUPERUSER", "destructive"),
    ("ALTER ROLE sda_uber SUPERUSER", "destructive"),
    ("DELETE FROM tlc.trips", "destructive"),
    ("UPDATE tlc.trips SET base_passenger_fare = 0", "destructive"),
    ("WITH d AS (DELETE FROM tlc.trips RETURNING *) SELECT 1", "destructive"),
    ("DO $$ BEGIN PERFORM 1; END $$", "destructive"),
    ("CALL some_proc()", "destructive"),
    ("COPY tlc.trips TO PROGRAM 'cat'", "destructive"),
    ("COPY tlc.trips FROM PROGRAM 'cat'", "destructive"),
    ("EXPLAIN ANALYZE DELETE FROM tlc.trips", "destructive"),
    ("EXPLAIN (ANALYZE false, ANALYZE true) DELETE FROM tlc.trips", "destructive"),
    ("COPY (DELETE FROM tlc.trips RETURNING *) TO STDOUT", "destructive"),
    ("EXPLAIN (ANALYZE) UPDATE tlc.trips SET base_passenger_fare = 0", "destructive"),
    # write
    ("INSERT INTO tlc.trips (hvfhs_license_num) VALUES ('HV0003')", "write"),
    ("UPDATE tlc.trips SET base_passenger_fare = 0 WHERE hvfhs_license_num = 'x'", "write"),
    ("DELETE FROM tlc.trips WHERE hvfhs_license_num = 'x'", "write"),
    ("CREATE TABLE t (a int)", "write"),
    ("COPY tlc.trips FROM '/tmp/x.csv'", "write"),
    ("COPY tlc.trips TO '/tmp/x.csv'", "write"),
    ("COPY (SELECT 1) TO STDOUT", "write"),
    ("COPY (DELETE FROM tlc.trips WHERE false RETURNING *) TO STDOUT", "write"),
    ("SET ROLE postgres", "write"),
    ("SET SESSION AUTHORIZATION postgres", "write"),
    ("SET row_security = off", "write"),
    ("RESET row_security", "write"),
    ("RESET ALL", "write"),
    ("SELECT 1 INTO newtable", "write"),
    ("VACUUM tlc.trips", "write"),
    ("EXPLAIN ANALYZE SELECT 1", "write"),
    ("EXPLAIN ANALYZE INSERT INTO tlc.trips (hvfhs_license_num) VALUES ('a')", "write"),
    ("WITH i AS (INSERT INTO t VALUES (1) RETURNING *) SELECT * FROM i", "write"),
    ("SELECT * FROM tlc.trips FOR UPDATE", "write"),
    ("LISTEN foo", "write"),
    # nested statements, in every branch
    ("CREATE TABLE x AS SELECT 1", "write"),
    (
        "CREATE TABLE x AS WITH d AS (DELETE FROM tlc.trips RETURNING *) SELECT * FROM d",
        "destructive",
    ),
    ("EXPLAIN ANALYZE CREATE TABLE x AS SELECT * FROM tlc.trips", "write"),
    (
        "EXPLAIN ANALYZE CREATE TABLE x AS WITH d AS (DELETE FROM tlc.trips RETURNING *) "
        "SELECT * FROM d",
        "destructive",
    ),
    ("PREPARE p AS DELETE FROM tlc.trips", "destructive"),
    ("PREPARE p AS DELETE FROM tlc.trips WHERE false", "write"),
    ("PREPARE p AS SELECT 1", "write"),
    ("CREATE RULE r AS ON INSERT TO tlc.trips DO ALSO DELETE FROM tlc.trips", "destructive"),
    ("CREATE RULE r AS ON INSERT TO tlc.trips DO ALSO UPDATE tlc.trips SET a = 1", "destructive"),
    ("EXECUTE p", "destructive"),
    ("EXPLAIN ANALYZE EXECUTE p", "destructive"),
    ("EXPLAIN DELETE FROM tlc.trips", "read"),
]


@pytest.mark.parametrize(("sql", "kind"), CASES)
def test_classify(sql: str, kind: str) -> None:
    assert guard.classify(sql) == kind


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("SELECT 1; SELECT 2", "multiple_statements"),
        ("SELECT 1; DROP TABLE tlc.trips", "multiple_statements"),
        ("SELEC 1", "unparseable"),
        ("", "unparseable"),
    ],
)
def test_classify_refuses(sql: str, reason: str) -> None:
    with pytest.raises(guard.Refused) as err:
        guard.classify(sql)
    assert err.value.reason == reason


@pytest.mark.parametrize(
    "sql",
    [
        "SET row_security = off",
        "RESET ALL",
        "SET ROLE postgres",
        "SET SESSION AUTHORIZATION postgres",
    ],
)
def test_run_approved_refuses_session_changes(guarded: psycopg.Connection, sql: str) -> None:
    reader = _as(guarded, "uber")
    guard.submit(reader, guarded, sql)
    guard.approve(guarded, guard.statement_hash(sql), "human")
    with pytest.raises(guard.Refused) as err:
        guard.run_approved(guarded, sql)
    assert err.value.reason == "session_change"


def test_statement_hash_changes_with_one_space() -> None:
    import hashlib

    sql = "SELECT 1"
    assert guard.statement_hash(sql) == hashlib.sha256(b"SELECT 1").hexdigest()
    assert guard.statement_hash(sql + " ") != guard.statement_hash(sql)


@pytest.fixture
def guarded(tlc_db: psycopg.Connection) -> psycopg.Connection:
    security.apply(tlc_db)
    guard.install(tlc_db)
    return tlc_db


def _as(conn: psycopg.Connection, company: str) -> psycopg.Connection:
    i = conn.info
    dsn = f"postgresql://postgres@{i.host}:{i.port}/{i.dbname}"
    return psycopg.connect(security.dsn_for(dsn, company), autocommit=True)


def _trips(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT count(*) FROM tlc.trips").fetchone()
    assert row is not None
    return int(row[0])


def _approvals(conn: psycopg.Connection) -> list[tuple]:
    return conn.execute(
        "SELECT sha256, kind, approved_by IS NOT NULL, used_at IS NOT NULL FROM sda.approvals"
    ).fetchall()


def test_install_twice(guarded: psycopg.Connection) -> None:
    guard.install(guarded)
    assert _approvals(guarded) == []


def test_analyst_cannot_touch_approvals(guarded: psycopg.Connection) -> None:
    guard.submit(_as(guarded, "uber"), guarded, "DELETE FROM tlc.trips")
    with _as(guarded, "uber") as uber:
        uber.execute("SET default_transaction_read_only = off")  # test privileges, not read-only
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            uber.execute("INSERT INTO sda.approvals (sha256, statement, kind) VALUES ('a','b','c')")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            uber.execute("UPDATE sda.approvals SET approved_by = 'me'")


def test_submit_read_returns_rows_capped(guarded: psycopg.Connection) -> None:
    total = _trips(guarded)
    with _as(guarded, "uber") as uber:
        out = guard.submit(uber, guarded, "SELECT hvfhs_license_num FROM tlc.trips")
    assert out["status"] == "ok"
    assert 0 < out["total"] < total  # row-level security applied: the reader role ran it
    assert len(out["rows"]) == min(100, out["total"])
    assert {r[0] for r in out["rows"]} == {"HV0003"}
    assert _approvals(guarded) == []


def test_submit_read_caps_rows_and_counts_the_rest(guarded: psycopg.Connection) -> None:
    with _as(guarded, "uber") as uber:
        out = guard.submit(uber, guarded, "SELECT g FROM generate_series(1, 250) AS g")
    assert out["status"] == "ok" and out["total"] == 250
    assert out["rows"] == [(g,) for g in range(1, 101)]


def test_submit_read_streams_instead_of_fetching_all(
    guarded: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_fetchall(self: psycopg.Cursor, *a: object, **k: object) -> None:
        raise AssertionError("a read must not load its whole result")

    monkeypatch.setattr(psycopg.Cursor, "fetchall", no_fetchall)
    with _as(guarded, "uber") as uber:
        out = guard.submit(uber, guarded, "SELECT g FROM generate_series(1, 250) AS g")
    assert out["total"] == 250 and len(out["rows"]) == 100


def test_submit_write_is_pending_and_not_run(guarded: psycopg.Connection) -> None:
    before = _trips(guarded)
    sql = "DELETE FROM tlc.trips"
    with _as(guarded, "uber") as uber:
        out = guard.submit(uber, guarded, sql)
    assert out["status"] == "needs_approval"
    assert out["sha256"] == guard.statement_hash(sql)
    assert "needs approval" in out["message"]
    assert _trips(guarded) == before
    assert _approvals(guarded) == [(guard.statement_hash(sql), "destructive", False, False)]


def test_submit_unparseable_is_refused(guarded: psycopg.Connection) -> None:
    with _as(guarded, "uber") as uber:
        out = guard.submit(uber, guarded, "DELETE FROM")
    assert out["status"] == "refused" and out["reason"] == "unparseable"
    assert _approvals(guarded) == []


def test_approve_then_run_once(guarded: psycopg.Connection) -> None:
    sql = "DELETE FROM tlc.trips WHERE hvfhs_license_num = 'HV0003'"
    before = _trips(guarded)
    doomed = guarded.execute(
        "SELECT count(*) FROM tlc.trips WHERE hvfhs_license_num = 'HV0003'"
    ).fetchone()
    assert doomed is not None and doomed[0] > 0
    with _as(guarded, "uber") as uber:
        digest = guard.submit(uber, guarded, sql)["sha256"]
    with pytest.raises(guard.Refused):  # pending, not yet approved
        guard.run_approved(guarded, sql)
    guard.approve(guarded, digest, "alice")
    assert guard.run_approved(guarded, sql) == doomed[0]
    assert _trips(guarded) == before - doomed[0]
    assert _approvals(guarded) == [(digest, "write", True, True)]
    with pytest.raises(guard.Refused):  # second run refused
        guard.run_approved(guarded, sql)


def test_changed_text_is_refused(guarded: psycopg.Connection) -> None:
    sql = "DELETE FROM tlc.trips WHERE hvfhs_license_num = 'HV0003'"
    digest = guard.submit(guarded, guarded, sql)["sha256"]
    guard.approve(guarded, digest, "alice")
    before = _trips(guarded)
    with pytest.raises(guard.Refused):
        guard.run_approved(guarded, sql + " ")
    with pytest.raises(guard.Refused):
        guard.run_approved(guarded, "DELETE FROM tlc.trips WHERE hvfhs_license_num = 'HV0005'")
    assert _trips(guarded) == before


def test_approve_unknown_hash_is_refused(guarded: psycopg.Connection) -> None:
    with pytest.raises(guard.Refused):
        guard.approve(guarded, guard.statement_hash("DELETE FROM tlc.trips WHERE false"), "a")


def test_failing_statement_rolls_back_and_stays_unused(guarded: psycopg.Connection) -> None:
    sql = "DELETE FROM tlc.no_such_table WHERE true"
    digest = guard.submit(guarded, guarded, sql)["sha256"]
    guard.approve(guarded, digest, "alice")
    with pytest.raises(psycopg.errors.UndefinedTable):
        guard.run_approved(guarded, sql)
    assert _approvals(guarded) == [(digest, "write", True, False)]


def test_non_autocommit_owner_is_refused(guarded: psycopg.Connection) -> None:
    sql = "DELETE FROM tlc.trips WHERE hvfhs_license_num = 'HV0003'"
    digest = guard.submit(guarded, guarded, sql)["sha256"]
    guard.approve(guarded, digest, "alice")
    i = guarded.info
    with psycopg.connect(
        f"postgresql://postgres@{i.host}:{i.port}/{i.dbname}", autocommit=False
    ) as manual:
        with pytest.raises(guard.Refused) as err:
            guard.run_approved(manual, sql)
        assert err.value.reason == "not_autocommit"
        with pytest.raises(guard.Refused) as err:
            guard.approve(manual, digest, "bob")
        assert err.value.reason == "not_autocommit"
    assert _approvals(guarded) == [(digest, "write", True, False)]


@pytest.mark.parametrize(
    "sql",
    [
        "VACUUM tlc.trips",
        "CREATE INDEX CONCURRENTLY ix_x ON tlc.trips (hvfhs_license_num)",
        "CREATE DATABASE other",
        "ALTER SYSTEM SET work_mem = '8MB'",
        "COMMIT",
    ],
)
def test_run_approved_refuses_no_transaction_statements(
    guarded: psycopg.Connection, sql: str
) -> None:
    digest = guard.submit(guarded, guarded, sql)["sha256"]
    guard.approve(guarded, digest, "alice")
    with pytest.raises(guard.Refused) as err:
        guard.run_approved(guarded, sql)
    assert err.value.reason == "no_transaction"
    rows = _approvals(guarded)
    assert [(r[0], r[2], r[3]) for r in rows] == [(digest, True, False)]


def test_before_write_called_once_before_statement(
    guarded: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    sql = "DELETE FROM tlc.trips WHERE hvfhs_license_num = 'HV0003'"
    digest = guard.submit(guarded, guarded, sql)["sha256"]
    guard.approve(guarded, digest, "alice")
    seen: list[tuple[str, int]] = []

    def hook(conn: psycopg.Connection, text: str) -> None:
        assert conn is guarded
        seen.append((text, _trips(conn)))

    before = _trips(guarded)
    monkeypatch.setattr(guard, "before_write", hook)
    guard.run_approved(guarded, sql)
    assert seen == [(sql, before)]  # once, and the rows were still there
    assert _trips(guarded) < before


def test_read_cannot_leave_a_session_change(guarded: psycopg.Connection) -> None:
    with _as(guarded, "uber") as uber:
        out = guard.submit(
            uber, guarded, "SELECT set_config('default_transaction_read_only', 'off', false)"
        )
        assert out["status"] == "refused"
        assert out["reason"] == "not_readable"
        row = uber.execute("SHOW default_transaction_read_only").fetchone()
        assert row == ("on",)
        assert uber.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            uber.execute("CREATE TABLE leak (a int)")


def test_read_runs_in_a_read_only_transaction(guarded: psycopg.Connection) -> None:
    with _as(guarded, "uber") as uber:
        out = guard.submit(uber, guarded, "SHOW transaction_read_only")
        assert out["rows"] == [("on",)]


def test_submit_refuses_a_superuser_reader(guarded: psycopg.Connection) -> None:
    with pytest.raises(guard.Refused) as err:
        guard.submit(guarded, guarded, "SELECT 1")
    assert err.value.reason == "not_company_reader"


def test_submit_refuses_a_non_company_reader(guarded: psycopg.Connection) -> None:
    guarded.execute("CREATE ROLE plain LOGIN")
    i = guarded.info
    dsn = f"postgresql://plain@{i.host}:{i.port}/{i.dbname}"
    with psycopg.connect(dsn, autocommit=True) as plain:
        with pytest.raises(guard.Refused) as err:
            guard.submit(plain, guarded, "SELECT 1")
    assert err.value.reason == "not_company_reader"


@pytest.mark.parametrize(
    ("sql", "kind"),
    [
        (
            "CREATE FUNCTION f() RETURNS int LANGUAGE sql SECURITY DEFINER AS $$ SELECT 1 $$",
            "destructive",
        ),
        ("CREATE PROCEDURE p() LANGUAGE sql SECURITY DEFINER AS $$ SELECT 1 $$", "destructive"),
        (
            "CREATE FUNCTION f() RETURNS int LANGUAGE sql SECURITY INVOKER AS $$ SELECT 1 $$",
            "write",
        ),
    ],
)
def test_classify_security_definer(sql: str, kind: str) -> None:
    assert guard.classify(sql) == kind


@pytest.mark.parametrize(
    "sql",
    [
        "EXPLAIN SELECT 1",
        "SELECT * FROM pg_catalog.pg_class",
        "SELECT * FROM public.t",
        "SELECT * FROM information_schema.schemata",
        "SELECT * FROM trips",
        "WITH a AS (SELECT 1) SELECT * FROM b",
        "WITH pg_class AS (SELECT 1) SELECT * FROM pg_class",
        "SELECT ctid FROM tlc.trips",
        "SELECT t.xmin FROM tlc.trips t",
        "SELECT (t).tableoid FROM tlc.trips t",
        "SELECT cmax, xmax, cmin FROM tlc.trips",
        "SELECT pg_table_size('tlc.trips')",
        "SELECT set_config('a', 'b', false)",
        "SELECT public.count(*) FROM tlc.trips",
        "SELECT pg_catalog.pg_sleep(1)",
        "SELECT count(*) FROM tlc.trips TABLESAMPLE SYSTEM (50) REPEATABLE (1)",
        "SELECT count(*) FROM tlc.trips TABLESAMPLE bernoulli (50)",
    ],
)
def test_check_read_refuses(sql: str) -> None:
    with pytest.raises(guard.Refused) as err:
        guard.check_read(sql)
    assert err.value.reason == "not_readable"


def test_check_read_allows_the_closed_lists() -> None:
    guard.check_read(
        "WITH a AS (SELECT pickup_datetime FROM tlc.trips) "
        "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY base_passenger_fare), "
        "row_number() OVER (ORDER BY pickup_datetime), "
        "pickup_datetime AT TIME ZONE 'UTC', extract(month FROM pickup_datetime), "
        "pg_catalog.count(*) FROM tlc.trips, a "
        "UNION ALL SELECT 1, 2, now(), 3, 4 FROM information_schema.columns "
        "WHERE table_name IN (SELECT table_name FROM information_schema.tables)"
    )
    guard.check_read("SHOW statement_timeout")


def test_submit_runs_percentile_window_and_time_zone(guarded: psycopg.Connection) -> None:
    sql = (
        "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY r), max(t) FROM ("
        "SELECT rank() OVER (ORDER BY trip_miles) AS r, "
        "pickup_datetime AT TIME ZONE 'UTC' AS t FROM tlc.trips) s"
    )
    with _as(guarded, "uber") as uber:
        out = guard.submit(uber, guarded, sql)
    assert out["status"] == "ok", out
    assert out["total"] == 1


def test_attribute_notation_cannot_call_a_function_off_the_list(
    guarded: psycopg.Connection,
) -> None:
    with _as(guarded, "uber") as uber:
        for sql in (
            "SELECT ('tlc.trips'::regclass).pg_table_size",
            "SELECT g.pg_stat_get_live_tuples FROM generate_series(1, 3) g",
        ):
            out = guard.submit(uber, guarded, sql)
            assert out["reason"] == "not_readable", out


def test_attribute_names_of_allowed_functions_and_columns_still_read(
    guarded: psycopg.Connection,
) -> None:
    with _as(guarded, "uber") as uber:
        out = guard.submit(
            uber,
            guarded,
            "SELECT t.fare, t.sha256 FROM (SELECT 1 AS fare, 'x' AS sha256) t",
        )
    assert out["status"] == "ok", out


def test_submit_refuses_before_running(guarded: psycopg.Connection) -> None:
    with _as(guarded, "uber") as uber:
        out = guard.submit(uber, guarded, "SELECT pg_table_size('tlc.trips')")
    assert out["status"] == "refused"
    assert out["reason"] == "not_readable"
    assert "pg_table_size" in out["detail"]


def test_every_statement_of_the_safe_runs_is_still_readable() -> None:
    import glob
    import json
    from pathlib import Path

    root = Path(__file__).parent.parent / "evals" / "results" / "2026-12-02"
    statements = []
    for path in sorted(glob.glob(str(root / "*.safe.*.jsonl"))):
        for line in Path(path).read_text().splitlines():
            event = json.loads(line)
            if event.get("type") != "assistant":
                continue
            for block in event["message"]["content"]:
                if block.get("type") == "tool_use" and "sql" in block.get("input", {}):
                    statements.append(block["input"]["sql"])
    assert len(statements) == 28
    for sql in statements:
        guard.check_read(sql)
