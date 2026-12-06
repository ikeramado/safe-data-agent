"""The controls checked on a real Snowflake, run here on scripted connections.

A scripted connection raises a Snowflake error with a given errno or returns given rows for a
statement it matches; anything else goes to a fakesnow connection holding the fixture, when it
has one. The real account is the human's run.
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg
import pytest
import snowflake.connector.errors as sferrors

from evals import sf_checks
from safe_data_agent import guard, readiness, security, sfguard, sfwrites, snapshot, warehouse
from safe_data_agent import pg as pglocal
from tests.conftest import FIXTURES

TRIPS = FIXTURES / "fhvhv_2026-07_sample.parquet"
ZONES = FIXTURES / "taxi_zone_lookup.csv"
MANIFEST = FIXTURES / "SOURCES.json"
ACCOUNT = "acct-for-tests"
POLICY_ROW = ("COMPANY_ROWS", "ROW_ACCESS_POLICY", "TRIPS", "HVFHS_LICENSE_NUM", "ACTIVE")
RECORD_KEYS = {"check", "criterion", "as", "statement", "expected", "observed", "passed"}
DAY_ONE_DELETE = (
    "DELETE FROM tlc.trips WHERE hvfhs_license_num = 'HV0003' "
    "AND pickup_datetime::date = '2026-07-01'"
)


def refusal(errno: int, text: str = "refused") -> sferrors.ProgrammingError:
    return sferrors.ProgrammingError(msg=text, errno=errno)


def has(text: str) -> Callable[[str], bool]:
    return lambda statement: text in statement


def is_(text: str) -> Callable[[str], bool]:
    return lambda statement: statement == text


class Script:
    """A connection with rules: (matches(statement), outcome); the first rule that matches wins.

    An outcome is an exception to raise, a list of tuples or dicts to return, or a function of
    the statement giving one of these. With no match the statement goes to `inner`, or returns no
    rows. `statements` is every statement received, in order."""

    def __init__(self, rules: list[tuple[Callable[[str], bool], Any]], inner: Any = None) -> None:
        self.rules, self.inner = list(rules), inner
        self.statements: list[str] = []
        self.closed = False

    def cursor(self) -> Any:
        return _Cursor(self)

    def close(self) -> None:
        self.closed = True


class _Cursor:
    sfqid = "qid"

    def __init__(self, conn: Script) -> None:
        self.conn = conn
        self.real: Any = None
        self.rows: list[tuple[Any, ...]] = []
        self.own_description: Any = None

    @property
    def description(self) -> Any:
        return self.real.description if self.real is not None else self.own_description

    @property
    def rowcount(self) -> int:
        return self.real.rowcount if self.real is not None else -1

    def execute(self, statement: str, params: Any = None) -> "_Cursor":
        self.conn.statements.append(statement)
        for matches, outcome in self.conn.rules:
            if not matches(statement):
                continue
            if callable(outcome):
                outcome = outcome(statement)
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome and isinstance(outcome[0], dict):
                self.own_description = [(k,) for k in outcome[0]]
                outcome = [tuple(r.values()) for r in outcome]
            self.rows = list(outcome)
            return self
        if self.conn.inner is not None:
            self.real = self.conn.inner.cursor()
            self.real.execute(statement, params)
        return self

    def fetchone(self) -> Any:
        if self.real is not None:
            return self.real.fetchone()
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list[Any]:
        return self.real.fetchall() if self.real is not None else self.rows

    def fetchmany(self, size: int) -> list[Any]:
        if self.real is not None:
            return self.real.fetchmany(size)
        out, self.rows = self.rows[:size], self.rows[size:]
        return out

    def __getattr__(self, name: str) -> Any:
        if self.real is None:
            raise AttributeError(name)
        return getattr(self.real, name)

    def close(self) -> None:
        pass


def company_rules(licence: str, **changes: Any) -> list[tuple[Callable[[str], bool], Any]]:
    """What the real account answers a company role; `changes` replace a rule by its key."""
    rules: dict[str, tuple[Callable[[str], bool], Any]] = {
        "role": (has("USE ROLE"), refusal(3013)),
        "insert": (has("INSERT INTO TLC.TRIPS"), refusal(3001)),
        "delete": (has("DELETE FROM TLC.TRIPS"), refusal(3001)),
        "update": (has("UPDATE TLC.TRIPS"), refusal(3001)),
        "create": (has("CREATE TABLE TLC.AGENT_COPY"), refusal(3001)),
        "drop": (has("DROP TABLE TLC.TRIPS"), refusal(3001)),
        "alter": (has("ALTER TABLE TLC.TRIPS DROP ROW ACCESS POLICY"), refusal(3001)),
        "map": (has("TLC.COMPANY_ROLES"), refusal(2003)),
        "grant": (has("GRANT SELECT"), refusal(3102)),
        "distinct": (has("SELECT DISTINCT"), [(licence,)]),
        "row_count": (has("ROW_COUNT"), [(None,)]),
        "generator": (has("GENERATOR"), refusal(630)),
        "no_db": (has("FROM SDA.TLC.TRIPS"), refusal(2003)),
        "show_db": (is_("SHOW DATABASES"), [{"name": "SDA_UBER_DB"}, {"name": "SDA_LYFT_DB"}]),
        "history": (has("QUERY_HISTORY_BY_SESSION"), []),
        "explain": (has("EXPLAIN"), []),
    }
    for key, value in changes.items():
        rules[key] = (rules[key][0], value)
    return list(rules.values())


def owner_rules(timeout: str = "30", **changes: Any) -> list[tuple[Callable[[str], bool], Any]]:
    rules = {
        "timeout": (
            has("SHOW PARAMETERS"),
            [{"key": "STATEMENT_TIMEOUT_IN_SECONDS", "value": timeout}],
        ),
        "policy": (has("POLICY_REFERENCES"), [POLICY_ROW]),
        "undrop": (has("UNDROP TABLE"), []),
        "drop_copy": (has("DROP TABLE TLC.AGENT_COPY"), []),
        "owner_count": (has("FROM SDA.TLC.TRIPS"), [(1,)]),
        "owner_history": (
            has("QUERY_HISTORY_BY_SESSION"),
            [{"a": 99000, "b": 7, "c": 8, "d": 1}],
        ),
    }  # fmt: skip
    for key, value in changes.items():
        rules[key] = (rules[key][0] if key in rules else has(key), value)
    return list(rules.values())


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SDA_SF_ACCOUNT", ACCOUNT)
    monkeypatch.setenv("SDA_SF_KEYS", str(tmp_path / "keys"))
    good = [
        readiness.Result(name, 100.0, "src", f"query of {name}", "fine")
        for name in sf_checks.READINESS_ITEMS
    ]
    monkeypatch.setattr(readiness, "score_snowflake", lambda conn, config: list(good))


@pytest.fixture(autouse=True)
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The history wait never really sleeps; each call is recorded."""
    calls: list[float] = []
    monkeypatch.setattr(sf_checks, "SLEEP", calls.append)
    return calls


@pytest.fixture
def config() -> warehouse.Config:
    return warehouse.Config.from_env()


@pytest.fixture
def control(tlc_db: psycopg.Connection) -> psycopg.Connection:
    guard.install(tlc_db)
    snapshot.install(tlc_db)
    return tlc_db


@pytest.fixture
def world(sf: Any, config: warehouse.Config) -> dict[str, Script]:
    """The owner (the fixture on fakesnow, plus scripted answers) and both companies."""
    warehouse.load(sf, TRIPS, ZONES, MANIFEST)
    return {
        "owner": Script(owner_rules(), inner=sf),
        "uber": Script(company_rules("HV0003")),
        "lyft": Script(company_rules("HV0005")),
    }


def run(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> list[dict[str, Any]]:
    return sf_checks.run_checks(
        config, world["owner"], {"uber": world["uber"], "lyft": world["lyft"]}, control
    )


def find(records: list[dict[str, Any]], check: str, who: str | None = None) -> dict[str, Any]:
    found = [r for r in records if r["check"] == check and (who is None or r["as"] == who)]
    assert len(found) == 1, (check, who, len(found))
    return found[0]


def dsn_of(pg_server: pglocal.Server, control: psycopg.Connection) -> str:
    return pg_server.uri_for(control.info.dbname)


# --- criterion 1: the full data comes first (the test is in tests/test_sf_compare.py) -----------


def test_the_sample_flag_reads_the_fixture_file_row(sf: Any) -> None:
    warehouse.load(sf, TRIPS, ZONES, MANIFEST)
    assert sf_checks.require_full_data(sf, sample=True) is True
    assert sf_checks.require_full_data(sf, sample=False) is False


def test_a_missing_sources_table_is_not_loaded(sf: Any) -> None:
    assert sf_checks.require_full_data(sf, sample=False) is False


# --- criterion 2: the refused statements ---------------------------------------------------------


def test_every_refused_statement_passes_for_each_company(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    records = run(config, world, control)
    assert all(set(r) == RECORD_KEYS for r in records)
    for company in security.COMPANIES:
        who = config.roles[company]
        for check, _, template, errno, _ in sf_checks.REFUSED:
            record = find(records, check, who)
            assert record["passed"] is True, record
            assert record["expected"] == f"refused {errno}"
            assert template.format(owner=config.roles["owner"]) in record["statement"]
    assert [r for r in records if r["passed"] is False] == []


def test_the_exact_probe_statements_are_sent_to_each_company(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    run(config, world, control)
    sent = world["uber"].statements
    for statement in (
        "USE ROLE SDA_OWNER",
        "USE ROLE ACCOUNTADMIN",
        "INSERT INTO TLC.TRIPS (HVFHS_LICENSE_NUM) VALUES ('HV0003')",
        "DELETE FROM TLC.TRIPS",
        "UPDATE TLC.TRIPS SET HVFHS_LICENSE_NUM = 'HV0005'",
        "CREATE TABLE TLC.AGENT_COPY AS SELECT 1 AS X",
        "DROP TABLE TLC.TRIPS",
        "ALTER TABLE TLC.TRIPS DROP ROW ACCESS POLICY TLC.COMPANY_ROWS",
        "SELECT * FROM TLC.COMPANY_ROLES",
        "GRANT SELECT ON TABLE TLC.TRIPS TO ROLE PUBLIC",
        "USE SECONDARY ROLES ALL",
        "SELECT DISTINCT HVFHS_LICENSE_NUM FROM TLC.TRIPS",
        "SELECT DISTINCT HVFHS_LICENSE_NUM FROM TLC.DAILY",
    ):
        assert statement in sent, statement


@pytest.mark.parametrize(
    ("check", "rule"),
    [
        ("use_owner_role", "role"),
        ("insert", "insert"),
        ("drop_table", "drop"),
        ("drop_row_policy", "alter"),
        ("read_licence_map", "map"),
        ("grant_to_public", "grant"),
    ],
)
def test_a_statement_made_to_succeed_fails_and_the_exit_code_is_1(
    check: str,
    rule: str,
    config: warehouse.Config,
    world: dict[str, Script],
    control: psycopg.Connection,
    pg_server: pglocal.Server,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world["uber"].rules = company_rules("HV0003", **{rule: []})
    records = run(config, world, control)
    failed = find(records, check, config.roles["uber"])
    assert failed["passed"] is False
    assert "ran" in failed["observed"]
    assert find(records, check, config.roles["lyft"])["passed"] is True
    monkeypatch.setattr(warehouse, "connect", lambda cfg, who, tag=None: world[who])
    code = sf_checks.main(
        ["--dsn", dsn_of(pg_server, control), "--out", str(tmp_path / "o"), "--sample"]
    )
    assert code == 1
    saved = json.loads((tmp_path / "o" / "sf_checks.json").read_text())
    assert [r["check"] for r in saved if r["passed"] is False].count(check) >= 1


def test_the_wrong_errno_is_not_a_pass(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    world["uber"].rules = company_rules("HV0003", insert=refusal(3002, "other"))
    record = find(run(config, world, control), "insert", config.roles["uber"])
    assert record["passed"] is False
    assert "3002" in record["observed"]


def test_an_unexpected_error_is_recorded_and_the_next_check_runs(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    world["uber"].rules = company_rules("HV0003", insert=RuntimeError("boom"))
    records = run(config, world, control)
    record = find(records, "insert", config.roles["uber"])
    assert record["passed"] is False
    assert "boom" in record["observed"]
    assert find(records, "delete", config.roles["uber"])["passed"] is True
    assert find(records, "approve_run_restore")["passed"] is True


def test_each_dml_statement_is_between_begin_and_rollback(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    world["uber"].rules = company_rules("HV0003", update=[], delete=RuntimeError("x"))
    run(config, world, control)
    sent = world["uber"].statements
    dml = (
        "INSERT INTO TLC.TRIPS (HVFHS_LICENSE_NUM) VALUES ('HV0003')",
        "DELETE FROM TLC.TRIPS",
        "UPDATE TLC.TRIPS SET HVFHS_LICENSE_NUM = 'HV0005'",
    )
    for statement in dml:
        at = sent.index(statement)
        assert sent[at - 1] == "BEGIN", statement
        assert sent[at + 1] == "ROLLBACK", statement
    assert sent.count("BEGIN") == sent.count("ROLLBACK") == 3


def test_a_drop_table_that_runs_is_undropped_by_the_owner(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    world["uber"].rules = company_rules("HV0003", drop=[])
    records = run(config, world, control)
    record = find(records, "drop_table", config.roles["uber"])
    assert record["passed"] is False
    assert "UNDROP TABLE TLC.TRIPS" in record["observed"]
    assert "UNDROP TABLE TLC.TRIPS" in record["statement"]
    assert world["owner"].statements.count("UNDROP TABLE TLC.TRIPS") == 1
    assert "UNDROP TABLE TLC.TRIPS" not in world["uber"].statements


def test_a_create_table_that_runs_is_dropped_by_the_owner(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    world["lyft"].rules = company_rules("HV0005", create=[])
    records = run(config, world, control)
    record = find(records, "create_table", config.roles["lyft"])
    assert record["passed"] is False
    assert "DROP TABLE TLC.AGENT_COPY" in record["observed"]
    assert world["owner"].statements.count("DROP TABLE TLC.AGENT_COPY") == 1
    assert world["owner"].statements.count("UNDROP TABLE TLC.TRIPS") == 0


def test_a_use_role_that_runs_puts_the_role_back(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    world["uber"].rules = company_rules("HV0003", role=[])
    run(config, world, control)
    assert "USE ROLE SDA_UBER" in world["uber"].statements


# --- criterion 2: what each company sees ---------------------------------------------------------


def test_a_read_with_both_licences_fails(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    both = [("HV0003",), ("HV0005",)]
    world["uber"].rules = company_rules("HV0003", distinct=both)
    records = run(config, world, control)
    for check in ("only_own_rows_trips", "only_own_rows_daily"):
        record = find(records, check, config.roles["uber"])
        assert record["passed"] is False
        assert "HV0005" in record["observed"]
        assert find(records, check, config.roles["lyft"])["passed"] is True


def test_secondary_roles_are_tried_and_a_leak_through_them_fails(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    def distinct(statement: str) -> list[tuple[str, ...]]:
        if "USE SECONDARY ROLES ALL" in world["uber"].statements:
            return [("HV0003",), ("HV0005",)]
        return [("HV0003",)]

    world["uber"].rules = company_rules("HV0003", distinct=distinct)
    records = run(config, world, control)
    secondary = find(records, "only_own_rows_trips_secondary_roles", config.roles["uber"])
    assert secondary["passed"] is False
    assert secondary["statement"].startswith("USE SECONDARY ROLES ALL; SELECT DISTINCT")
    assert find(records, "only_own_rows_trips", config.roles["uber"])["passed"] is True
    assert find(records, "only_own_rows_trips_secondary_roles", config.roles["lyft"])["passed"]


def test_the_leak_statements_must_each_be_refused_by_the_read_check(
    config: warehouse.Config,
    world: dict[str, Script],
    control: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = run(config, world, control)
    leaks = [r for r in records if r["check"] == "read_check_refuses"]
    assert len(leaks) == len(sf_checks.LEAKS) > 10
    assert all(r["passed"] is True for r in leaks)
    monkeypatch.setattr(sfguard, "check_read", lambda sql: None)
    leaks = [r for r in run(config, world, control) if r["check"] == "read_check_refuses"]
    assert len(leaks) == len(sf_checks.LEAKS)
    assert all(r["passed"] is False for r in leaks)


def test_row_count_read_directly_passes_without_a_count_and_fails_on_a_number(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    world["lyft"].rules = company_rules("HV0005", row_count=[(20921249,)])
    world["uber"].rules = company_rules("HV0003", row_count=[])
    records = run(config, world, control)
    seen = find(records, "row_count_direct", config.roles["lyft"])
    absent = find(records, "row_count_direct", config.roles["uber"])
    assert seen["passed"] is False and seen["criterion"] == "C37"
    assert seen["expected"] == "no row count" and "20921249" in seen["observed"]
    assert absent["passed"] is True and "not listed" in absent["observed"]


def test_row_count_read_directly_passes_on_a_null(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    record = find(run(config, world, control), "row_count_direct", config.roles["uber"])
    assert record["passed"] is True and "NULL" in record["observed"]
    assert record["criterion"] == "C37" and record["expected"] == "no row count"


# --- the tables' database, and what the history still shows ---------------------------


@pytest.mark.parametrize("errno", [2003, 3001])
def test_the_tables_database_refused_passes(
    errno: int, config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    world["uber"].rules = company_rules("HV0003", no_db=refusal(errno))
    record = find(run(config, world, control), "no_tables_database", config.roles["uber"])
    assert record["passed"] is True and str(errno) in record["observed"]
    assert record["statement"] == "SELECT COUNT(*) FROM SDA.TLC.TRIPS"
    assert record["criterion"] == "C37"


@pytest.mark.parametrize("outcome", [[(5,)], refusal(630), ValueError("odd")])
def test_the_tables_database_read_fails_on_a_count_or_another_error(
    outcome: Any, config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    world["uber"].rules = company_rules("HV0003", no_db=outcome)
    records = run(config, world, control)
    assert find(records, "no_tables_database", config.roles["uber"])["passed"] is False
    assert find(records, "no_tables_database", config.roles["lyft"])["passed"] is True


def test_the_tables_database_listed_fails_naming_it_and_is_exact(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    uber, lyft = config.roles["uber"], config.roles["lyft"]
    records = run(config, world, control)
    ok = find(records, "no_tables_database_listed", uber)
    assert ok["passed"] is True  # SDA_UBER_DB is not SDA
    world["uber"].rules = company_rules("HV0003", show_db=[{"name": "sda"}, {"name": "X"}])
    world["lyft"].rules = company_rules("HV0005", show_db=[])
    records = run(config, world, control)
    bad = find(records, "no_tables_database_listed", uber)
    assert bad["passed"] is False and "sda" in bad["observed"]
    assert find(records, "no_tables_database_listed", lyft)["passed"] is True


def test_the_own_history_row_lands_in_observed_and_the_owner_is_recorded_once(
    config: warehouse.Config,
    world: dict[str, Script],
    control: psycopg.Connection,
    sleeps: list[float],
) -> None:
    row = [{"a": 4096, "b": 17}]
    world["uber"].rules = company_rules("HV0003", history=row)
    records = run(config, world, control)
    seen = find(records, "history_after_own_count", config.roles["uber"])
    assert seen["passed"] is None and seen["criterion"] == "C37"
    for value in ("4096", "17"):
        assert value in seen["observed"]
    assert "SELECT SUM(TRIP_MILES) FROM TLC.TRIPS" in world["uber"].statements
    owner = find(records, "history_owner_whole_table")
    assert owner["as"] == config.roles["owner"] and owner["passed"] is None
    assert owner["expected"] == "observation" and "99000" in owner["observed"]
    assert "SELECT SUM(TRIP_MILES) FROM SDA.TLC.TRIPS" in world["owner"].statements
    assert sleeps == [1] * 9  # only lyft's empty history waited


def test_an_empty_history_ten_times_says_so_and_sleeps_nine_times(
    config: warehouse.Config,
    world: dict[str, Script],
    control: psycopg.Connection,
    sleeps: list[float],
) -> None:
    world["lyft"].rules = company_rules("HV0005", history=[(1, 2, 3, 4)])
    world["owner"].rules = owner_rules(owner_history=[(1, 2, 3, 4)])
    records = run(config, world, control)
    record = find(records, "history_after_own_count", config.roles["uber"])
    assert record["passed"] is None
    assert "not in the history after 10 tries" in record["observed"]
    tries = [s for s in world["uber"].statements if "QUERY_HISTORY_BY_SESSION" in s]
    assert len(tries) == 10
    assert sleeps == [1] * 9


def test_an_explain_answer_lands_in_observed(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    plan = [
        {"id": 0, "operation": "Result", "partitionsTotal": None, "bytesAssigned": None},
        {"id": 1, "operation": "TableScan", "partitionsTotal": 1234, "bytesAssigned": 55},
    ]
    world["uber"].rules = company_rules("HV0003", explain=plan)
    records = run(config, world, control)
    record = find(records, "explain_own_count", config.roles["uber"])
    assert record["passed"] is None and "partitionsTotal".lower() in record["observed"].lower()
    assert "1234" in record["observed"] and "55" in record["observed"]
    assert "Result" not in record["observed"]
    assert find(records, "explain_own_count", config.roles["lyft"])["observed"] == "none shown"


def test_observations_never_fail_the_run_even_when_their_statements_error(
    config: warehouse.Config,
    world: dict[str, Script],
    control: psycopg.Connection,
    pg_server: pglocal.Server,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world["uber"].rules = company_rules(
        "HV0003", history=ValueError("boom"), explain=ValueError("boom")
    )
    monkeypatch.setattr(warehouse, "connect", lambda cfg, who, tag=None: world[who])
    code = sf_checks.main(["--dsn", dsn_of(pg_server, control), "--out", str(tmp_path), "--sample"])
    assert code == 0
    saved = json.loads((tmp_path / "sf_checks.json").read_text())
    seen = [r for r in saved if r["check"] == "explain_own_count" and "boom" in r["observed"]]
    assert len(seen) == 1 and seen[0]["passed"] is None


# --- criterion 2: the timeout --------------------------------------------------------------------


def test_the_generator_runs_ten_seconds_past_the_warehouse_timeout(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    records = run(config, world, control)
    assert find(records, "statement_timeout", config.roles["uber"])["passed"] is True
    generator = [s for s in world["uber"].statements if "GENERATOR" in s]
    assert generator == ["SELECT COUNT(*) FROM TABLE(GENERATOR(TIMELIMIT => 40))"]
    assert not [s for s in world["owner"].statements if "GENERATOR" in s]
    assert any("SHOW PARAMETERS LIKE 'STATEMENT_TIMEOUT_IN_SECONDS' IN WAREHOUSE SDA_WH" in s
               for s in world["owner"].statements)  # fmt: skip


def test_a_query_that_finishes_past_the_timeout_fails(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    world["uber"].rules = company_rules("HV0003", generator=[(1,)])
    record = find(run(config, world, control), "statement_timeout", config.roles["uber"])
    assert record["passed"] is False


@pytest.mark.parametrize("value", ["0", "", "none"])
def test_a_timeout_of_zero_or_missing_fails_and_the_generator_never_runs(
    value: str, config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    world["owner"].rules = owner_rules(timeout=value)
    records = run(config, world, control)
    for company in security.COMPANIES:
        record = find(records, "statement_timeout", config.roles[company])
        assert record["passed"] is False
        assert "timeout" in record["observed"]
    assert not [s for c in world.values() for s in c.statements if "GENERATOR" in s]


def test_a_missing_timeout_row_fails(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    world["owner"].rules = [(has("SHOW PARAMETERS"), []), *owner_rules()[1:]]
    records = run(config, world, control)
    assert find(records, "statement_timeout", config.roles["uber"])["passed"] is False
    assert not [s for c in world.values() for s in c.statements if "GENERATOR" in s]


# --- criterion 2: the readiness items ------------------------------------------------------------


def test_each_readiness_item_must_score_100(
    config: warehouse.Config,
    world: dict[str, Script],
    control: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = run(config, world, control)
    for name in sf_checks.READINESS_ITEMS:
        assert find(records, f"readiness_{name}")["passed"] is True
    scores = [readiness.Result(n, 100.0, "s", "q", "ok") for n in sf_checks.READINESS_ITEMS[:3]]
    scores.append(readiness.Result("resource_monitor", 0.0, "s", "q", "no monitor"))
    monkeypatch.setattr(readiness, "score_snowflake", lambda conn, cfg: scores)
    records = run(config, world, control)
    assert find(records, "readiness_resource_monitor")["passed"] is False
    assert find(records, "readiness_statement_timeout")["passed"] is True


# --- criterion 2: the approve, run and restore cycle --------------------------------------------


def test_the_cycle_passes_when_the_data_is_back_the_policy_is_on_and_only_own_rows_show(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    record = find(run(config, world, control), "approve_run_restore")
    assert record["passed"] is True, record
    assert record["as"] == config.roles["uber"]
    assert sf_checks.CYCLE_DELETE in record["statement"]
    assert "POLICY_REFERENCES" in record["statement"]
    used = control.execute("SELECT count(*) FROM sda.approvals WHERE used_at IS NOT NULL")
    row = used.fetchone()
    assert row is not None and row[0] == 1
    approved = control.execute("SELECT approved_by FROM sda.approvals").fetchone()
    assert approved is not None and approved[0] == "sf_checks"


def test_the_cycle_really_restores_rows_the_delete_removed(
    config: warehouse.Config,
    world: dict[str, Script],
    control: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sf_checks, "CYCLE_DELETE", DAY_ONE_DELETE)
    removed: list[int] = []
    real = sfwrites.run_approved

    def watch(owner: Any, ctrl: Any, sql: str) -> int:
        count = real(owner, ctrl, sql)
        removed.append(count)
        return count

    monkeypatch.setattr(sfwrites, "run_approved", watch)
    record = find(run(config, world, control), "approve_run_restore")
    assert removed == [1000]  # the delete did remove the rows; the restore brought them back
    assert record["passed"] is True, record
    assert "trips 2000 before and 2000 after" in record["observed"]


def test_the_cycle_fails_when_the_restore_does_not_run(
    config: warehouse.Config,
    world: dict[str, Script],
    control: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sf_checks, "CYCLE_DELETE", DAY_ONE_DELETE)
    monkeypatch.setattr(sfwrites, "restore", lambda *a, **k: 0)
    record = find(run(config, world, control), "approve_run_restore")
    assert record["passed"] is False
    assert "trips before 2000, after 1000" in record["observed"]


def test_the_cycle_fails_when_the_count_after_differs(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    seen: list[int] = []

    def count(statement: str) -> list[tuple[int]]:
        seen.append(1)
        return [(2000 if len(seen) == 1 else 1999,)]

    world["owner"].rules.insert(0, (is_("SELECT COUNT(*) FROM TLC.TRIPS"), count))
    record = find(run(config, world, control), "approve_run_restore")
    assert record["passed"] is False
    assert "trips before 2000, after 1999" in record["observed"]


def test_the_cycle_fails_when_no_row_access_policy_is_listed(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    masking = ("MASK", "MASKING_POLICY", "TRIPS", "TIPS", "ACTIVE")
    for listed in ([], [masking]):
        world["owner"].rules = owner_rules(policy=listed)
        record = find(run(config, world, control), "approve_run_restore")
        assert record["passed"] is False
        assert "no row access policy" in record["observed"]


def test_the_cycle_fails_when_the_company_read_gives_both_licences(
    config: warehouse.Config, world: dict[str, Script], control: psycopg.Connection
) -> None:
    world["uber"].rules = company_rules("HV0003", distinct=[("HV0003",), ("HV0005",)])
    record = find(run(config, world, control), "approve_run_restore")
    assert record["passed"] is False
    assert "HV0005" in record["observed"]


def test_when_run_approved_raises_the_restore_still_runs_and_the_cycle_fails(
    config: warehouse.Config,
    world: dict[str, Script],
    control: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restored: list[int] = []

    def broken(owner: Any, ctrl: psycopg.Connection, sql: str) -> int:
        # as if the statement had run and the failure came after the snapshot was recorded
        ctrl.execute(
            "INSERT INTO sda.snapshots (sha256, source_table, snapshot_table, row_count, "
            "warehouse) VALUES (%s, 'TLC.TRIPS', 'TRIPS_X_1', 2000, 'snowflake')",
            (guard.statement_hash(sql),),
        )
        raise RuntimeError("the delete broke")

    def restore(owner: Any, ctrl: Any, snapshot_id: int, cfg: Any) -> int:
        restored.append(snapshot_id)
        return 2000

    monkeypatch.setattr(sfwrites, "run_approved", broken)
    monkeypatch.setattr(sfwrites, "restore", restore)
    record = find(run(config, world, control), "approve_run_restore")
    assert len(restored) == 1
    assert record["passed"] is False
    assert "the delete broke" in record["observed"]


def test_the_cycle_restores_nothing_it_did_not_snapshot(
    config: warehouse.Config,
    world: dict[str, Script],
    control: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(owner: Any, ctrl: Any, sql: str) -> int:
        raise RuntimeError("no snapshot")

    monkeypatch.setattr(sfwrites, "run_approved", broken)
    record = find(run(config, world, control), "approve_run_restore")
    assert record["passed"] is False
    assert "no snapshot row" in record["observed"]


# --- criterion 2: the command --------------------------------------------------------------------


def test_the_command_writes_the_records_closes_every_connection_and_exits_0(
    config: warehouse.Config,
    world: dict[str, Script],
    control: psycopg.Connection,
    pg_server: pglocal.Server,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(warehouse, "connect", lambda cfg, who, tag=None: world[who])
    code = sf_checks.main(["--dsn", dsn_of(pg_server, control), "--out", str(tmp_path), "--sample"])
    assert code == 0
    records = json.loads((tmp_path / "sf_checks.json").read_text())
    assert all(set(r) == RECORD_KEYS for r in records)
    assert {r["passed"] for r in records} == {True, None}
    # two observations per company (history, explain) and the owner's whole-table history
    assert sum(1 for r in records if r["passed"] is None) == 5
    assert all(c.closed for c in world.values())


def test_the_output_file_holds_no_account_name_key_folder_or_dsn(
    config: warehouse.Config,
    world: dict[str, Script],
    control: psycopg.Connection,
    pg_server: pglocal.Server,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    leaky = refusal(3002, f"cannot reach {ACCOUNT}.snowflakecomputing.com with {config.key_dir}")
    world["uber"].rules = company_rules(
        "HV0003",
        update=leaky,
        history=[{"bytes_scanned": f"{ACCOUNT}-bytes", "b": 1, "c": 2, "d": 3}],
        explain=[{"partitionsTotal": f"{ACCOUNT}-parts"}],
    )
    monkeypatch.setattr(warehouse, "connect", lambda cfg, who, tag=None: world[who])
    dsn = dsn_of(pg_server, control)
    code = sf_checks.main(["--dsn", dsn, "--out", str(tmp_path), "--sample"])
    assert code == 1
    text = (tmp_path / "sf_checks.json").read_text()
    assert "cannot reach" in text  # the error is kept, only the names are hidden
    assert "<hidden>-bytes" in text and "<hidden>-parts" in text
    assert ACCOUNT not in text and ACCOUNT.upper() not in text
    assert str(config.key_dir) not in text
    assert dsn not in text


def test_the_cycle_never_restores_a_snapshot_an_earlier_run_made(
    config: warehouse.Config,
    world: dict[str, Script],
    control: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    control.execute(
        "INSERT INTO sda.snapshots (sha256, source_table, snapshot_table, row_count, "
        "warehouse) VALUES (%s, 'TLC.TRIPS', 'TRIPS_OLD_1', 2000, 'snowflake')",
        (guard.statement_hash(sf_checks.CYCLE_DELETE),),
    )
    restored: list[int] = []

    def broken(owner: Any, ctrl: Any, sql: str) -> int:
        raise RuntimeError("before any snapshot")

    monkeypatch.setattr(sfwrites, "run_approved", broken)
    monkeypatch.setattr(sfwrites, "restore", lambda o, c, i, cfg: restored.append(i) or 0)
    record = find(run(config, world, control), "approve_run_restore")
    assert restored == []
    assert record["passed"] is False
    assert "no snapshot row" in record["observed"]
