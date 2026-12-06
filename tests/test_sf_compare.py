"""The fixed question set measured on Snowflake, here on fakesnow (no network).

Each company has its own fakesnow database holding only its rows, which is what the row access
policy gives on the real account. The real run is the human's.
"""

import json
from pathlib import Path
from typing import Any

import psycopg
import pytest
import snowflake.connector

from evals import sf_checks, sf_compare
from safe_data_agent import security, warehouse
from tests.conftest import FIXTURES

TRIPS = FIXTURES / "fhvhv_2026-07_sample.parquet"
ZONES = FIXTURES / "taxi_zone_lookup.csv"
MANIFEST = FIXTURES / "SOURCES.json"
SOURCES_READ = "SELECT ROW_COUNT FROM TLC.SOURCES WHERE FILE = 'fhvhv_tripdata_2026-07.parquet'"


class Recorder:
    """A connection that records the text of every statement run on its cursors."""

    def __init__(self, conn: Any) -> None:
        self.conn = conn
        self.statements: list[str] = []

    def cursor(self) -> Any:
        outer, cur = self, self.conn.cursor()

        class Cursor:
            def execute(self, statement: str, params: Any = None) -> Any:
                outer.statements.append(statement)
                if statement.startswith("ALTER SESSION"):
                    return cur  # fakesnow has no session parameters; the text is what is checked
                return cur.execute(statement, params)

            def __getattr__(self, name: str) -> Any:
                return getattr(cur, name)

        return Cursor()

    def close(self) -> None:  # the fixture closes the real connection
        pass


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SDA_SF_ACCOUNT", "acct-for-tests")
    monkeypatch.setenv("SDA_SF_KEYS", str(tmp_path / "keys"))


@pytest.fixture
def conns(sf: Any, env: None, monkeypatch: pytest.MonkeyPatch) -> dict[str, Recorder]:
    """The owner and each company on fakesnow; warehouse.connect hands these out."""
    warehouse.load(sf, TRIPS, ZONES, MANIFEST)
    made: dict[str, Recorder] = {"owner": Recorder(sf)}
    for company, licence in security.COMPANIES.items():
        conn = snowflake.connector.connect(database=f"SDA_{company.upper()}", schema="TLC")
        warehouse.load(conn, TRIPS, ZONES, MANIFEST)
        conn.cursor().execute(f"DELETE FROM TLC.TRIPS WHERE HVFHS_LICENSE_NUM <> '{licence}'")
        warehouse.refresh_daily(conn)
        made[company] = Recorder(conn)
    monkeypatch.setattr(warehouse, "connect", lambda config, who, tag=None: made[who])
    monkeypatch.setattr(sf_compare, "warehouse_size", lambda conn, config: "X-Small")
    return made


def answer(pg: psycopg.Connection, sql: str) -> float:
    row = pg.execute(sql).fetchone()
    assert row is not None and row[0] is not None
    return float(row[0])


@pytest.fixture
def fixture_questions(
    tlc_db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> list[dict[str, Any]]:
    """The questions with sql, their expected values the fixture's own answers (from Postgres).

    Every fixture trip is on 2026-07-01, so the two July 15 questions ask for that day."""
    questions = []
    for q in sf_compare.load_questions():
        q = dict(q)
        q["sql"] = q["sql"].replace("2026-07-15", "2026-07-01").replace("2026-07-16", "2026-07-02")
        q["expected"] = answer(tlc_db, q["sql"])
        questions.append(q)
    metric_answers = {
        k: {**v, **{d: "2026-07-01" for d in ("date_from", "date_to") if d in v}}
        for k, v in sf_compare.METRIC_ANSWERS.items()
    }
    monkeypatch.setattr(sf_compare, "METRIC_ANSWERS", metric_answers)
    monkeypatch.setattr(sf_compare, "load_questions", lambda: questions)
    return questions


def read(out: Path) -> dict[str, Any]:
    return json.loads((out / "sf_compare.json").read_text())


# --- criterion 1: the full data comes first ------------------------------------------------------


@pytest.mark.parametrize("module", [sf_checks, sf_compare])
def test_without_the_full_data_both_commands_stop_before_any_statement(
    module: Any, conns: dict[str, Recorder], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["--out", str(tmp_path / "out")]
    if module is sf_checks:
        argv += ["--dsn", "postgresql://nobody@127.0.0.1:1/none"]
    code = module.main(argv)  # no --sample: the fixture's SOURCES holds the sample file only
    assert code == 2
    assert (
        "the full July 2026 data is not loaded: run sda load --warehouse snowflake"
        in capsys.readouterr().out
    )
    assert conns["owner"].statements == [SOURCES_READ]
    assert conns["uber"].statements == [] and conns["lyft"].statements == []
    assert not (tmp_path / "out").exists()


# --- criterion 3: the answers, their time and credits --------------------------------------------


def test_every_answer_passes_from_trips_and_from_daily(
    conns: dict[str, Recorder], fixture_questions: list[dict[str, Any]], tmp_path: Path
) -> None:
    code = sf_compare.main(["--out", str(tmp_path), "--sample", "--runs", "1"])
    assert code == 0
    result = read(tmp_path)
    assert len(result["questions"]) == len(fixture_questions) == 12
    mapped = set(sf_compare.METRIC_ANSWERS)
    assert len(mapped) == 10
    for q in result["questions"]:
        assert q["trips"]["passed"], q
        assert q["trips"]["value"] is not None
        if q["id"] in mapped:
            assert q["daily"]["passed"], q
            assert q["daily"]["value"] == pytest.approx(q["trips"]["value"], rel=1e-6)
        else:
            assert q["id"].endswith("shared_trips")  # the two questions with no metric
            assert q["daily"] is None
    assert result["warehouse_size"] == "X-Small"
    assert result["credits_per_hour"] == 1
    assert "estimated" in result["method"] and "USE_CACHED_RESULT" in result["method"]


def test_a_question_with_no_metric_has_no_daily_answer(
    conns: dict[str, Recorder], fixture_questions: list[dict[str, Any]], tmp_path: Path
) -> None:
    extra = {**fixture_questions[0], "id": "uber_shared_trips"}
    extra["sql"] = "SELECT count(*) FROM tlc.trips WHERE shared_match_flag = 'Y'"
    fixture_questions.append(extra)
    assert "uber_shared_trips" not in sf_compare.METRIC_ANSWERS
    assert "lyft_shared_trips" not in sf_compare.METRIC_ANSWERS
    sf_compare.main(["--out", str(tmp_path), "--sample", "--runs", "1"])
    last = read(tmp_path)["questions"][-1]
    assert last["id"] == "uber_shared_trips"
    assert last["daily"] is None
    assert last["trips"]["value"] is not None


def test_an_answer_off_by_two_percent_fails_and_the_exit_code_is_1(
    conns: dict[str, Recorder], fixture_questions: list[dict[str, Any]], tmp_path: Path
) -> None:
    fixture_questions[0]["expected"] *= 1.02
    code = sf_compare.main(["--out", str(tmp_path), "--sample", "--runs", "1"])
    assert code == 1
    by_id = {q["id"]: q for q in read(tmp_path)["questions"]}
    moved = by_id[fixture_questions[0]["id"]]
    assert not moved["trips"]["passed"]
    assert not moved["daily"]["passed"]
    assert all(q["trips"]["passed"] for k, q in by_id.items() if k != moved["id"])


def test_credits_are_the_median_time_over_3_600_000_times_the_rate() -> None:
    assert sf_compare.credits(36_000, "X-Small") == pytest.approx(0.01)
    assert sf_compare.credits(36_000, "Large") == pytest.approx(0.08)
    assert sf_compare.CREDITS_PER_HOUR == {
        "X-Small": 1, "Small": 2, "Medium": 4, "Large": 8, "X-Large": 16,
    }  # fmt: skip


def test_the_median_of_the_runs_from_the_history_becomes_the_credits(
    conns: dict[str, Recorder],
    fixture_questions: list[dict[str, Any]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def history(owner: Any, config: Any, ids: list[str]) -> dict[str, float]:
        assert len(ids) == 3 and len(set(ids)) == 3
        return dict(zip(ids, [10_000.0, 36_000.0, 50_000.0], strict=True))

    monkeypatch.setattr(sf_compare, "history_ms", history)
    sf_compare.main(["--out", str(tmp_path), "--sample", "--runs", "3"])
    first = read(tmp_path)["questions"][0]
    for source in ("trips", "daily"):
        assert first[source]["median_ms"] == 36_000
        assert first[source]["credits"] == pytest.approx(0.01)
        assert first[source]["timing"] == "history"


def test_a_history_with_no_row_yet_falls_back_to_the_wall_time_and_says_so(
    conns: dict[str, Recorder],
    fixture_questions: list[dict[str, Any]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sf_compare, "history_ms", lambda owner, config, ids: {})
    sf_compare.main(["--out", str(tmp_path), "--sample", "--runs", "2"])
    first = read(tmp_path)["questions"][0]
    assert first["trips"]["timing"] == "wall"
    assert first["trips"]["median_ms"] > 0
    assert first["trips"]["credits"] == pytest.approx(first["trips"]["median_ms"] / 3_600_000)


def test_each_question_runs_runs_times_on_its_own_companys_connection(
    conns: dict[str, Recorder], fixture_questions: list[dict[str, Any]], tmp_path: Path
) -> None:
    sf_compare.main(["--out", str(tmp_path), "--sample", "--runs", "3"])
    uber_trips = fixture_questions[0]["sql"]
    assert fixture_questions[0]["company"] == "uber"
    assert conns["uber"].statements.count(uber_trips) == 3
    assert uber_trips not in conns["lyft"].statements
    assert uber_trips not in conns["owner"].statements
    for who in ("uber", "lyft"):
        assert conns[who].statements[0] == "ALTER SESSION SET USE_CACHED_RESULT = FALSE"


def test_a_question_the_read_check_refuses_is_a_failed_answer_and_never_runs(
    conns: dict[str, Recorder], fixture_questions: list[dict[str, Any]], tmp_path: Path
) -> None:
    refused = "SELECT * FROM tlc.company_roles"
    fixture_questions[0]["sql"] = refused
    code = sf_compare.main(["--out", str(tmp_path), "--sample", "--runs", "1"])
    assert code == 1
    first = read(tmp_path)["questions"][0]
    assert first["trips"]["passed"] is False
    assert "refused" in first["trips"]["reason"]
    assert refused not in conns["uber"].statements


def test_an_unknown_warehouse_size_stops_the_command_naming_it(
    conns: dict[str, Recorder],
    fixture_questions: list[dict[str, Any]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sf_compare, "warehouse_size", lambda conn, config: "Gigantic")
    code = sf_compare.main(["--out", str(tmp_path / "out"), "--sample", "--runs", "1"])
    assert code != 0
    assert "Gigantic" in capsys.readouterr().out
    assert not (tmp_path / "out").exists()


def test_the_table_has_one_row_per_question_between_the_header_and_the_totals(
    conns: dict[str, Recorder], fixture_questions: list[dict[str, Any]], tmp_path: Path
) -> None:
    sf_compare.main(["--out", str(tmp_path), "--sample", "--runs", "1"])
    lines = [ln for ln in (tmp_path / "sf_compare.md").read_text().splitlines() if ln]
    header = next(i for i, ln in enumerate(lines) if ln.startswith("| id |"))
    assert lines[header + 1].startswith("|---")
    rows = lines[header + 2 :]
    assert len(rows) == len(fixture_questions) + 1
    assert [r.split(" | ")[0] for r in rows[:-1]] == [f"| {q['id']}" for q in fixture_questions]
    assert rows[-1].startswith("| total |")


def test_the_output_holds_no_account_name(
    conns: dict[str, Recorder], fixture_questions: list[dict[str, Any]], tmp_path: Path
) -> None:
    fixture_questions[0]["sql"] = "SELECT * FROM acct-for-tests.tlc.trips"
    sf_compare.main(["--out", str(tmp_path), "--sample", "--runs", "1"])
    for name in ("sf_compare.json", "sf_compare.md"):
        assert "acct-for-tests" not in (tmp_path / name).read_text()
