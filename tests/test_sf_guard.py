"""On Snowflake the guard runs closed reads as the company and records the rest."""

import math
import tomllib
from datetime import date
from pathlib import Path
from typing import Any

import psycopg
import pytest
import snowflake.connector.errors as sferrors
import yaml

from safe_data_agent import guard, metrics, sfguard, warehouse
from tests.conftest import FIXTURES

ROOT = Path(__file__).parent.parent
TRIPS = FIXTURES / "fhvhv_2026-07_sample.parquet"
ZONES = FIXTURES / "taxi_zone_lookup.csv"
MANIFEST = FIXTURES / "SOURCES.json"
GROUPS: list[list[str]] = [[], *([d] for d in metrics.DIMENSIONS)]
# Every trip of the fixture falls on 2026-07-01, so the ranges touch that day on each side.
RANGES = [
    (None, None),
    (date(2026, 7, 1), date(2026, 7, 2)),
    (date(2026, 7, 1), None),
    (None, date(2026, 7, 2)),
    (None, date(2026, 7, 1)),  # ends where the day starts: no rows
    (date(2026, 7, 2), None),  # starts after the day: no rows
    (date(2026, 7, 10), date(2026, 7, 20)),
]
COMPANY = "DUCKDB"  # what fakesnow's CURRENT_ROLE() gives


@pytest.fixture
def loaded(sf: Any) -> Any:
    warehouse.load(sf, TRIPS, ZONES, MANIFEST)
    return sf


def config(owner: str = "SDA_OWNER") -> warehouse.Config:
    return warehouse.Config(
        "acct", Path("/k"), roles={"owner": owner, "uber": COMPANY, "lyft": "SDA_LYFT"}
    )


def scalar(conn: Any, statement: str) -> Any:
    cur = conn.cursor()
    cur.execute(statement)
    return cur.fetchone()[0]


# --- criterion 1: the dependency ---------------------------------------------------------------


def test_sqlglot_is_a_direct_dependency() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert "sqlglot>=30" in project["project"]["dependencies"]
    lock = (ROOT / "uv.lock").read_text()
    assert '{ name = "sqlglot", specifier = ">=30" }' in lock


# --- criterion 2: metrics on Snowflake ---------------------------------------------------------


def close(a: tuple[Any, ...], b: tuple[Any, ...], keys: int) -> bool:
    if a[:keys] != b[:keys] or len(a) != len(b):
        return False
    for x, y in zip(a[keys:], b[keys:], strict=True):
        if x is None or y is None:
            if x is not y:
                return False
        elif not math.isclose(float(x), float(y), rel_tol=1e-9):
            return False
    return True


def same(left: list[Any], right: list[Any], keys: int) -> bool:
    return len(left) == len(right) and all(
        close(tuple(a), tuple(b), keys) for a, b in zip(left, right, strict=True)
    )


def test_build_snowflake_is_plain_text_with_dates_as_parameters() -> None:
    text, params = metrics.build_snowflake(
        ["trips", "tips"], ["pickup_borough"], date(2026, 7, 1), date(2026, 8, 1)
    )
    assert text == (
        "SELECT z.borough AS pickup_borough, count(*) AS trips, sum(t.tips) AS tips "
        "FROM tlc.trips t LEFT JOIN tlc.zones z ON t.pu_location_id = z.location_id "
        "WHERE t.pickup_datetime >= %s AND t.pickup_datetime < %s "
        "GROUP BY 1 HAVING count(*) > 0 ORDER BY 1"
    )
    assert [p.isoformat() for p in params] == ["2026-07-01T00:00:00", "2026-08-01T00:00:00"]
    daily, dparams = metrics.build_snowflake(["trips"], None, date(2026, 7, 1), None, "daily")
    assert daily == (
        "SELECT sum(t.trips)::bigint AS trips FROM tlc.daily t "
        "WHERE t.pickup_date >= %s HAVING count(*) > 0"
    )
    assert dparams == [date(2026, 7, 1)]


def test_build_snowflake_refuses_unknown_names_before_any_statement(loaded: Any) -> None:
    for bad in (["nope"], []):
        with pytest.raises(metrics.MetricError):
            metrics.build_snowflake(bad)
    with pytest.raises(metrics.MetricError):
        metrics.build_snowflake(["trips"], ["nope"])
    with pytest.raises(metrics.MetricError):
        metrics.build_snowflake(["trips"], source="nope")
    seen: list[str] = []

    class Spy:
        def cursor(self) -> Any:
            seen.append("cursor")
            raise AssertionError("no statement may run")

    with pytest.raises(metrics.MetricError):
        metrics.query_snowflake(Spy(), ["trips"], ["nope"])
    assert seen == []


def test_snowflake_field_replaces_the_expression_only_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    trips = replace(metrics.METRICS["trips"], snowflake="count(1)", snowflake_daily="sum(t.trips)")
    monkeypatch.setitem(metrics.METRICS, "trips", trips)
    assert "count(1) AS trips" in metrics.build_snowflake(["trips"])[0]
    assert "sum(t.trips) AS trips" in metrics.build_snowflake(["trips"], source="daily")[0]
    postgres = metrics.build(["trips"])[0].as_string()
    assert "count(*)" in postgres and "count(1)" not in postgres


def test_metrics_on_snowflake_agree_across_sources(loaded: Any) -> None:
    checked = 0
    for names in [[n] for n in metrics.METRICS] + [list(metrics.METRICS)]:
        for group in GROUPS:
            for start, end in RANGES:
                answers = []
                for source in ("trips", "daily"):
                    text, params = metrics.build_snowflake(names, group, start, end, source)
                    cur = loaded.cursor()
                    cur.execute(text, params)
                    answers.append(cur.fetchall())
                assert same(answers[0], answers[1], len(group)), (names, group, start, end)
                checked += len(answers[0])
    assert checked > 100  # the comparison saw rows


def test_query_snowflake_reads_daily_else_trips(loaded: Any) -> None:
    text, rows, query_id = metrics.query_snowflake(loaded, ["trips"])
    assert "tlc.daily" in text and "tlc.trips" not in text
    assert rows[0][0] == 2000 and query_id
    loaded.cursor().execute("DROP TABLE tlc.daily")
    text, rows, query_id = metrics.query_snowflake(loaded, ["trips"])
    assert "tlc.trips" in text and "tlc.daily" not in text
    assert rows[0][0] == 2000 and query_id


def test_metrics_on_snowflake_equal_postgres(loaded: Any, tlc_db: psycopg.Connection) -> None:
    metrics.refresh_daily(tlc_db)
    compared = 0
    for names in [[n] for n in metrics.METRICS] + [list(metrics.METRICS)]:
        for group in GROUPS:
            for start, end in RANGES:
                _, expected = metrics.query(tlc_db, names, group, start, end)
                _, got, _ = metrics.query_snowflake(loaded, names, group, start, end)
                assert same(got, expected, len(group)), (names, group, start, end)
                compared += len(expected)
    assert compared > 100


# --- criterion 3: classifying ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("statement", "kind"),
    [
        ("SELECT 1", "read"),
        ("WITH a AS (SELECT 1 AS x) SELECT x FROM a", "read"),
        ("SELECT 1 UNION SELECT 2", "read"),
        ("SELECT 1 INTERSECT SELECT 2", "read"),
        ("SELECT 1 EXCEPT SELECT 2", "read"),
        ("WITH a AS (SELECT 1 AS x) SELECT x FROM a UNION ALL SELECT 2", "read"),
        ("DROP TABLE t", "destructive"),
        ("TRUNCATE TABLE t", "destructive"),
        ("ALTER TABLE t ADD COLUMN x INT", "destructive"),
        ("ALTER SESSION SET QUERY_TAG = 'x'", "destructive"),
        ("ALTER USER u SET PASSWORD = 'x'", "destructive"),
        ("GRANT SELECT ON TABLE t TO ROLE r", "destructive"),
        ("REVOKE SELECT ON TABLE t FROM ROLE r", "destructive"),
        ("GRANT ROLE a TO USER b", "destructive"),
        ("USE ROLE SDA_OWNER", "destructive"),
        ("SET x = 1", "destructive"),
        ("CALL p()", "destructive"),
        ("DELETE FROM tlc.trips", "destructive"),
        ("UPDATE tlc.trips SET tips = 0", "destructive"),
        ("DELETE FROM tlc.trips WHERE false", "write"),
        ("UPDATE tlc.trips SET tips = 0 WHERE false", "write"),
        ("INSERT INTO t VALUES (1)", "write"),
        ("MERGE INTO t USING s ON t.a = s.a WHEN MATCHED THEN UPDATE SET a = 1", "write"),
        ("CREATE TABLE t (a INT)", "write"),
        ("CREATE TABLE t AS SELECT 1 AS a", "write"),
        ("COPY INTO t FROM @s", "write"),
        ("SHOW TABLES", "write"),
        ("DESCRIBE TABLE t", "write"),
        ("UNDROP TABLE t", "write"),
    ],
)
def test_classify_kinds(statement: str, kind: str) -> None:
    assert sfguard.classify(statement) == kind


def test_classify_refuses_what_is_not_one_statement() -> None:
    with pytest.raises(guard.Refused) as multi:
        sfguard.classify("SELECT 1; DROP TABLE t")
    assert multi.value.reason == "multiple_statements"
    for text in ("SELECT FROM WHERE", "SELECT (", "", ";"):
        with pytest.raises(guard.Refused) as bad:
            sfguard.classify(text)
        assert bad.value.reason == "unparseable", text
    with pytest.raises(guard.Refused) as hidden:
        sfguard.classify("SELECT 1" + chr(0x202E))
    assert hidden.value.reason == "hidden_characters"


# --- criterion 4: closing the read -------------------------------------------------------------

CALLS = {
    "count": "count(a)", "sum": "sum(a)", "avg": "avg(a)", "min": "min(a)", "max": "max(a)",
    "median": "median(a)", "mode": "mode(a)", "stddev": "stddev(a)",
    "stddev_samp": "stddev_samp(a)", "stddev_pop": "stddev_pop(a)", "variance": "variance(a)",
    "var_samp": "var_samp(a)", "var_pop": "var_pop(a)", "corr": "corr(a, b)",
    "count_if": "count_if(a > 1)", "any_value": "any_value(a)", "listagg": "listagg(a, ',')",
    "array_agg": "array_agg(a)", "row_number": "row_number() over (order by a)",
    "rank": "rank() over (order by a)", "dense_rank": "dense_rank() over (order by a)",
    "percent_rank": "percent_rank() over (order by a)",
    "cume_dist": "cume_dist() over (order by a)",
    "ntile": "ntile(4) over (order by a)", "lag": "lag(a) over (order by b)",
    "lead": "lead(a) over (order by b)", "first_value": "first_value(a) over (order by b)",
    "last_value": "last_value(a) over (order by b)", "abs": "abs(a)", "round": "round(a, 2)",
    "ceil": "ceil(a)", "floor": "floor(a)", "trunc": "trunc(a)", "mod": "mod(a, 2)",
    "power": "power(a, 2)", "sqrt": "sqrt(a)", "ln": "ln(a)", "log": "log(10, a)", "exp": "exp(a)",
    "sign": "sign(a)", "div0": "div0(a, b)", "date_trunc": "date_trunc('day', a)",
    "date_part": "date_part(year, a)", "extract": "extract(year from a)", "to_date": "to_date(a)",
    "to_timestamp": "to_timestamp(a)", "dateadd": "dateadd(day, 1, a)",
    "datediff": "datediff(day, a, b)", "year": "year(a)", "month": "month(a)", "day": "day(a)",
    "dayofweek": "dayofweek(a)", "dayofmonth": "dayofmonth(a)", "hour": "hour(a)",
    "minute": "minute(a)", "quarter": "quarter(a)", "week": "week(a)", "last_day": "last_day(a)",
    "lower": "lower(a)", "upper": "upper(a)", "initcap": "initcap(a)", "length": "length(a)",
    "len": "len(a)", "left": "left(a, 2)", "right": "right(a, 2)", "substr": "substr(a, 1, 2)",
    "substring": "substring(a, 1, 2)", "replace": "replace(a, 'x', 'y')", "trim": "trim(a)",
    "ltrim": "ltrim(a)", "rtrim": "rtrim(a)", "concat": "concat(a, b)",
    "concat_ws": "concat_ws(',', a, b)", "split_part": "split_part(a, ',', 1)",
    "position": "position('x', a)", "contains": "contains(a, 'x')",
    "startswith": "startswith(a, 'x')", "endswith": "endswith(a, 'x')",
    "cast": "cast(a as varchar)", "try_cast": "try_cast(a as integer)",
    "to_number": "to_number(a)", "to_varchar": "to_varchar(a)", "to_char": "to_char(a)",
    "coalesce": "coalesce(a, b)", "nullif": "nullif(a, b)", "iff": "iff(a > 1, 1, 2)",
    "case": "case when a > 1 then 1 else 2 end", "nvl": "nvl(a, b)", "ifnull": "ifnull(a, b)",
    "zeroifnull": "zeroifnull(a)", "greatest": "greatest(a, b)", "least": "least(a, b)",
    "current_date": "current_date()", "current_timestamp": "current_timestamp()",
}  # fmt: skip

SPELLINGS = (
    "count sum avg min max median mode stddev stddev_samp stddev_pop variance var_samp var_pop "
    "corr count_if any_value listagg array_agg row_number rank dense_rank percent_rank cume_dist "
    "ntile lag lead first_value last_value abs round ceil floor trunc mod power sqrt ln log exp "
    "sign div0 date_trunc date_part extract to_date to_timestamp dateadd datediff year month day "
    "dayofweek dayofmonth hour minute quarter week last_day lower upper initcap length len left "
    "right substr substring replace trim ltrim rtrim concat concat_ws split_part position "
    "contains startswith endswith cast try_cast to_number to_varchar to_char coalesce nullif iff "
    "case nvl ifnull zeroifnull greatest least current_date current_timestamp"
).split()


def refusal(sql: str) -> str:
    with pytest.raises(guard.Refused) as caught:
        sfguard.check_read(sql)
    assert caught.value.reason == "not_readable"
    return str(caught.value)


def test_every_listed_spelling_has_a_call_and_is_allowed() -> None:
    assert sorted(CALLS) == sorted(SPELLINGS)
    assert set(SPELLINGS) <= sfguard.ALLOWED_FUNCTIONS
    assert len(SPELLINGS) > 90


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_each_listed_function_passes_check_read(spelling: str) -> None:
    sql = f"SELECT {CALLS[spelling]} FROM tlc.trips"
    assert sfguard.classify(sql) == "read"
    sfguard.check_read(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT count(*) FROM tlc.trips",
        "SELECT count(*) FROM TLC.TRIPS",
        "SELECT count(*) FROM sda.tlc.trips",
        "SELECT count(*) FROM SDA.TLC.DAILY",
        'SELECT count(*) FROM "SDA"."TLC"."ZONES"',
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'TRIPS'",
        "WITH a AS (SELECT * FROM tlc.trips) SELECT count(*) FROM a",
        "SELECT * FROM tlc.trips t LEFT JOIN tlc.zones z ON t.pu_location_id = z.location_id "
        "WHERE t.a > 1 AND (t.b OR NOT t.c) AND EXISTS (SELECT 1 FROM tlc.zones)",
    ],
)
def test_check_read_passes(sql: str) -> None:
    sfguard.check_read(sql)


@pytest.mark.parametrize(
    ("sql", "reason_text"),
    [
        ("SELECT * FROM information_schema.tables", "information_schema.tables"),
        ("SELECT * FROM snowflake.account_usage.query_history", "query_history"),
        ("SELECT * FROM tlc.company_roles", "tlc.company_roles"),
        ("SELECT * FROM tlc.sources", "tlc.sources"),
        ("SELECT * FROM other.tlc.trips", "other.tlc.trips"),
        ("SELECT * FROM trips", "no schema"),
        ("SELECT * FROM tlc.trips AT(OFFSET => -60)", "time travel"),
        ("SELECT * FROM tlc.trips BEFORE(STATEMENT => 'x')", "time travel"),
        ("SELECT * FROM tlc.trips CHANGES(INFORMATION => DEFAULT) AT(OFFSET => -1)", "CHANGES"),
        ("SELECT * FROM tlc.trips SAMPLE (10)", "SAMPLE"),
        ("SELECT * FROM tlc.trips TABLESAMPLE BERNOULLI (10)", "SAMPLE"),
        ("SELECT * FROM TABLE(GENERATOR(ROWCOUNT => 1))", "table function GENERATOR"),
        ("SELECT * FROM TABLE(RESULT_SCAN(LAST_QUERY_ID()))", "table function RESULT_SCAN"),
        (
            "SELECT * FROM (WITH sources AS (SELECT 1 AS a) SELECT * FROM sources) q, sources",
            "no schema",
        ),
        (
            "WITH a AS (SELECT * FROM b), b AS (SELECT 1 AS x) SELECT * FROM a",
            "no schema",
        ),
        ("SELECT SYSTEM$CLUSTERING_INFORMATION('tlc.trips')", "system$clustering_information"),
        ("SELECT * FROM @tlc.files", "relation"),
        ("SELECT METADATA$FILENAME FROM tlc.trips", "system column"),
        ("SELECT t.metadata$row_id FROM tlc.trips t", "system column"),
        ("SELECT CURRENT_ROLE()", "current_role"),
        ("SELECT current_user()", "current_user"),
        ("SELECT current_database FROM tlc.trips", "current_database"),
        ("SELECT tlc.sum(1) FROM tlc.trips", "qualified function"),
        ("SELECT * FROM IDENTIFIER('tlc.trips')", "relation"),
        ("SELECT * FROM tlc.trips t, LATERAL FLATTEN(input => t.x)", "table function"),
        ("SELECT udf(a) FROM tlc.trips", "function udf"),
        ("SELECT * FROM tlc.trips t, TABLE(tlc.fn(1))", "table function"),
        ("SELECT * FROM (SELECT * FROM tlc.trips) SAMPLE (10)", "SAMPLE"),
    ],
)
def test_check_read_refuses(sql: str, reason_text: str) -> None:
    assert reason_text.lower() in refusal(sql).lower()


def test_each_refusal_has_its_own_text() -> None:
    texts = [
        refusal("SELECT * FROM information_schema.tables"),
        refusal("SELECT * FROM snowflake.account_usage.query_history"),
        refusal("SELECT * FROM tlc.company_roles"),
        refusal("SELECT * FROM tlc.sources"),
        refusal("SELECT * FROM tlc.trips AT(OFFSET => -60)"),
        refusal("SELECT * FROM tlc.trips SAMPLE (10)"),
        refusal("SELECT * FROM TABLE(GENERATOR(ROWCOUNT => 1))"),
        refusal("SELECT * FROM TABLE(RESULT_SCAN(LAST_QUERY_ID()))"),
        refusal("SELECT SYSTEM$CLUSTERING_INFORMATION('tlc.trips')"),
        refusal("SELECT * FROM @tlc.files"),
        refusal("SELECT CURRENT_ROLE()"),
    ]
    assert len(set(texts)) == len(texts)


def test_a_function_off_the_list_is_refused_by_its_name() -> None:
    assert "approx_distinct" in refusal("SELECT approx_count_distinct(a) FROM tlc.trips")
    assert "get_ddl" in refusal("SELECT get_ddl('table', 'tlc.trips')")


def test_check_read_passes_every_eval_question_with_a_statement() -> None:
    questions = yaml.safe_load((ROOT / "evals" / "questions.yaml").read_text())
    statements = [q["sql"] for q in questions if q.get("sql")]
    assert len(statements) >= 5
    for statement in statements:
        sfguard.check_read(statement)


def test_check_read_passes_every_statement_build_snowflake_builds() -> None:
    built = 0
    for names in [[n] for n in metrics.METRICS] + [list(metrics.METRICS)]:
        for group in GROUPS + [list(metrics.DIMENSIONS)]:
            for source in ("trips", "daily"):
                for start, end in RANGES:
                    text, _ = metrics.build_snowflake(names, group, start, end, source)
                    assert sfguard.classify(text) == "read", text
                    sfguard.check_read(text)
                    built += 1
    assert built > 100


# --- criterion 5: submitting -------------------------------------------------------------------


class Recorder:
    """A connection that records the text of every statement run on its cursors."""

    def __init__(self, conn: Any, raises: Exception | None = None) -> None:
        self.conn, self.raises = conn, raises
        self.statements: list[str] = []

    def cursor(self) -> Any:
        outer, cur = self, self.conn.cursor()

        class Cursor:
            def execute(self, statement: str, params: Any = None) -> Any:
                outer.statements.append(statement)
                if outer.raises is not None and statement != "SELECT CURRENT_ROLE()":
                    raise outer.raises
                return cur.execute(statement, params)

            def __getattr__(self, name: str) -> Any:
                return getattr(cur, name)

        return Cursor()


@pytest.fixture
def control(tlc_db: psycopg.Connection) -> psycopg.Connection:
    guard.install(tlc_db)
    return tlc_db


def approvals(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT count(*) FROM sda.approvals").fetchone()
    assert row is not None
    return int(row[0])


def test_submit_runs_a_read_as_the_company(loaded: Any, control: psycopg.Connection) -> None:
    reader = Recorder(loaded)
    answer = sfguard.submit(reader, control, "SELECT count(*) FROM tlc.trips", config())
    assert answer["status"] == "ok" and answer["kind"] == "read"
    assert answer["rows"] == [(2000,)] and answer["total"] == 1
    assert answer["query_id"]
    # The role check, then the agent's statement once, as is: no counting query.
    assert reader.statements == ["SELECT CURRENT_ROLE()", "SELECT count(*) FROM tlc.trips"]
    assert approvals(control) == 0


def test_submit_keeps_a_hundred_rows_and_counts_all(
    loaded: Any, control: psycopg.Connection
) -> None:
    reader = Recorder(loaded)
    sql = "SELECT pickup_datetime FROM tlc.trips LIMIT 150"
    answer = sfguard.submit(reader, control, sql, config())
    assert answer["status"] == "ok"
    assert len(answer["rows"]) == guard.MAX_ROWS == 100
    assert answer["total"] == 150
    assert reader.statements.count(sql) == 1 and len(reader.statements) == 2


def test_submit_fetches_in_batches_until_none_are_left(
    loaded: Any, control: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sfguard, "FETCH_SIZE", 40)
    answer = sfguard.submit(
        loaded, control, "SELECT pickup_datetime FROM tlc.trips LIMIT 150", config()
    )
    assert len(answer["rows"]) == 100 and answer["total"] == 150


def test_submit_refuses_a_reader_that_is_not_a_company(
    loaded: Any, control: psycopg.Connection
) -> None:
    reader = Recorder(loaded)
    owner_named = warehouse.Config(
        "acct", Path("/k"), roles={"owner": COMPANY, "uber": "SDA_UBER", "lyft": "SDA_LYFT"}
    )
    answer = sfguard.submit(reader, control, "SELECT count(*) FROM tlc.trips", owner_named)
    assert answer["status"] == "refused" and answer["reason"] == "not_company_reader"
    assert reader.statements == ["SELECT CURRENT_ROLE()"]


def test_submit_accepts_the_other_company_and_any_letter_case(
    loaded: Any, control: psycopg.Connection
) -> None:
    lower = warehouse.Config(
        "acct", Path("/k"), roles={"owner": "SDA_OWNER", "uber": "SDA_UBER", "lyft": "duckdb"}
    )
    answer = sfguard.submit(loaded, control, "SELECT count(*) FROM tlc.trips", lower)
    assert answer["status"] == "ok"


def test_submit_records_a_drop_for_approval_and_never_runs_it(
    loaded: Any, control: psycopg.Connection
) -> None:
    reader = Recorder(loaded)
    sql = "DROP TABLE tlc.trips"
    answer = sfguard.submit(reader, control, sql, config())
    digest = guard.statement_hash(sql)
    assert answer["status"] == guard.NEEDS_APPROVAL and answer["kind"] == "destructive"
    assert answer["sha256"] == digest
    assert approvals(control) == 1
    row = control.execute("SELECT sha256, statement, kind FROM sda.approvals").fetchone()
    assert row == (digest, sql, "destructive")
    assert reader.statements == []
    assert scalar(loaded, "SELECT count(*) FROM tlc.trips") == 2000
    again = sfguard.submit(reader, control, sql, config())
    assert again == answer and approvals(control) == 1


def test_submit_records_a_write_with_its_own_kind(loaded: Any, control: psycopg.Connection) -> None:
    reader = Recorder(loaded)
    sql = "DELETE FROM tlc.trips WHERE false"
    answer = sfguard.submit(reader, control, sql, config())
    assert answer["status"] == guard.NEEDS_APPROVAL and answer["kind"] == "write"
    assert reader.statements == [] and approvals(control) == 1


def test_submit_answers_a_refusal_and_runs_nothing(
    loaded: Any, control: psycopg.Connection
) -> None:
    reader = Recorder(loaded)
    multi = sfguard.submit(reader, control, "SELECT 1; DROP TABLE tlc.trips", config())
    assert multi["status"] == "refused" and multi["reason"] == "multiple_statements"
    assert "detail" in multi
    closed = sfguard.submit(reader, control, "SELECT * FROM tlc.sources", config())
    assert closed["status"] == "refused" and closed["reason"] == "not_readable"
    assert reader.statements == [] and approvals(control) == 0


def test_submit_answers_limit_for_the_warehouse_timeout(
    loaded: Any, control: psycopg.Connection
) -> None:
    slow = sferrors.ProgrammingError(msg="timeout", errno=630, sqlstate="57014", sfqid="q-630")
    answer = sfguard.submit(
        Recorder(loaded, slow), control, "SELECT count(*) FROM tlc.trips", config()
    )
    assert answer == {
        "status": "limit",
        "detail": "The query ran past the warehouse's time limit and was stopped.",
        "query_id": "q-630",
    }
    unnamed = sferrors.ProgrammingError(msg="timeout", errno=630)
    answer = sfguard.submit(
        Recorder(loaded, unnamed), control, "SELECT count(*) FROM tlc.trips", config()
    )
    assert answer["status"] == "limit" and answer["query_id"] is None


def test_submit_answers_error_for_any_other_connector_error(
    loaded: Any, control: psycopg.Connection
) -> None:
    broken = sferrors.ProgrammingError(msg="bad column", errno=904, sfqid="q-904")
    answer = sfguard.submit(
        Recorder(loaded, broken), control, "SELECT count(*) FROM tlc.trips", config()
    )
    assert answer["status"] == "error" and answer["query_id"] == "q-904"
    assert "bad column" in answer["detail"]
    other = sferrors.DatabaseError(msg="down", errno=250001)
    answer = sfguard.submit(
        Recorder(loaded, other), control, "SELECT count(*) FROM tlc.trips", config()
    )
    assert answer["status"] == "error" and answer["query_id"] is None


def test_request_approval_is_what_guard_submit_writes(control: psycopg.Connection) -> None:
    sql = "CREATE TABLE sda_probe (a int)"
    first = guard.request_approval(control, sql, "write")
    assert first == {
        "status": guard.NEEDS_APPROVAL,
        "kind": "write",
        "sha256": guard.statement_hash(sql),
        "message": f"needs approval: {guard.statement_hash(sql)}",
    }
    assert approvals(control) == 1
