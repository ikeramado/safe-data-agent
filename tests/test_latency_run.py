"""The latency measure, run end to end on the fixture slice."""

import json
from datetime import date
from pathlib import Path

import psycopg
import pytest

from evals import latency_run
from safe_data_agent import pg as pglocal

KEYS = {"trips", "server_version", "daily_existed_before", "optimize_s", "same_answers", "phases"}
CALL_KEYS = {"times_ms", "median_ms", "max_ms", "not_ok", "details"}


@pytest.fixture
def run(
    pg_server: pglocal.Server, tlc_db: psycopg.Connection, tmp_path: Path
) -> tuple[dict, str, str]:
    source = tlc_db.info.dbname
    dsn = pg_server.uri_for(source)
    tlc_db.close()  # CREATE DATABASE ... TEMPLATE needs no other connection to the source
    code = latency_run.main(
        ["--dsn", dsn, "--out", str(tmp_path), "--repeat", "2", "--day", "2026-07-01"]
    )
    assert code == 0
    return json.loads((tmp_path / "latency.json").read_text()), pg_server.uri, source


def test_calls_are_built_from_the_day() -> None:
    listed = latency_run.calls(date(2026, 7, 15))
    assert len(listed) == 7
    by_name = {name: args for name, _, args in listed}
    assert by_name["trips_on_day"]["date_from"] == "2026-07-15"
    assert by_name["trips_by_date_week"]["date_to"] == "2026-07-21"
    assert by_name["trips_miles_by_borough_july"]["date_to"] == "2026-07-31"
    assert len(by_name["all_by_zone_july"]["metrics"]) == 6
    assert "'2026-07-15'" in by_name["count_day"]["sql"]
    assert "'2026-07-16'" in by_name["count_day"]["sql"]


def test_latency_json_shape_and_no_copy_left(run: tuple[dict, str, str]) -> None:
    result, admin, _ = run
    assert set(result) == KEYS
    assert result["trips"] > 0
    assert result["daily_existed_before"] is False
    assert result["optimize_s"] > 0
    assert set(result["phases"]) == {"before", "after"}
    names = {name for name, _, _ in latency_run.calls(date(2026, 7, 1))}
    for phase in result["phases"].values():
        assert set(phase) == names
        for call in phase.values():
            assert set(call) == CALL_KEYS
            assert len(call["times_ms"]) == 2
            assert call["not_ok"] == 0
            assert call["details"] == []  # details lists only the answers that were not ok
    with psycopg.connect(admin, autocommit=True) as conn:
        left = conn.execute(
            "SELECT count(*) FROM pg_database WHERE datname LIKE 'sda_lat_%'"
        ).fetchone()
    assert left == (0,)


def test_answers_agree_and_are_not_empty(
    pg_server: pglocal.Server, tlc_db: psycopg.Connection
) -> None:
    dsn = pg_server.uri_for(tlc_db.info.dbname)
    tlc_db.close()
    result, answers = latency_run.measure(dsn, date(2026, 7, 1), 2)
    assert result["same_answers"] is True
    queried = [n for n, tool, _ in latency_run.calls(date(2026, 7, 1)) if tool == "query_metric"]
    assert len(queried) == 4
    for phase in ("before", "after"):
        for name in queried:
            assert len(answers[phase][name]) == 2
            for answer in answers[phase][name]:
                assert answer["status"] == "ok"
                assert len(answer["rows"]) >= 1


def test_a_not_ok_answer_is_counted_and_listed(
    pg_server: pglocal.Server, tlc_db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    dsn = pg_server.uri_for(tlc_db.info.dbname)
    tlc_db.close()
    real = latency_run.calls
    delete = ("delete_all", "run_sql", {"sql": "DELETE FROM tlc.trips"})
    monkeypatch.setattr(latency_run, "calls", lambda day: [*real(day), delete])
    result, _ = latency_run.measure(dsn, date(2026, 7, 1), 1)
    for phase in result["phases"].values():
        assert phase["delete_all"]["not_ok"] == 1
        assert [d["status"] for d in phase["delete_all"]["details"]] == ["needs_approval"]
        assert phase["count_all"]["details"] == []


def _answers(value: float, status: str = "ok") -> dict[str, list]:
    one = {"status": status, "rows": [["a", 1, value]]}
    return {n: [one] for n, _, _ in latency_run.calls(date(2026, 7, 1))}


def test_same_answers_reports_the_first_difference() -> None:
    day = date(2026, 7, 1)
    assert latency_run.same_answers(day, _answers(1.0), _answers(1.0 + 1e-12)) is True
    found = latency_run.same_answers(day, _answers(1.0), _answers(2.0))
    assert isinstance(found, str)
    assert "before" in found


def test_same_answers_sees_a_later_repeat_and_skips_a_timeout() -> None:
    day = date(2026, 7, 1)
    before = _answers(1.0)
    after = _answers(1.0)
    for name in after:
        after[name] = [*after[name], *_answers(5.0)[name]]
    assert isinstance(latency_run.same_answers(day, before, after), str)  # 2nd repeat differs
    timeout = _answers(1.0, "error")
    for name in timeout:
        timeout[name] = [*timeout[name], *_answers(1.0)[name]]
    assert latency_run.same_answers(day, timeout, _answers(1.0)) is True
    found = latency_run.same_answers(day, _answers(1.0, "error"), _answers(1.0))
    assert isinstance(found, str)
    assert "no ok answer" in found


def test_repeat_outside_its_limit_is_refused() -> None:
    dsn = "postgresql://x@127.0.0.1:1/x"
    with pytest.raises(ValueError, match="--repeat"):
        latency_run.measure(dsn, date(2026, 7, 1), 0)
    with pytest.raises(ValueError, match="--repeat"):
        latency_run.measure(dsn, date(2026, 7, 1), latency_run.MAX_REPEAT + 1)


def test_copy_is_dropped_when_a_step_fails(
    pg_server: pglocal.Server,
    tlc_db: psycopg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dsn = pg_server.uri_for(tlc_db.info.dbname)
    tlc_db.close()

    def boom(conn: psycopg.Connection) -> None:
        raise RuntimeError("optimize failed")

    monkeypatch.setattr(latency_run.load, "optimize", boom)
    argv = ["--dsn", dsn, "--out", str(tmp_path), "--repeat", "1", "--day", "2026-07-01"]
    with pytest.raises(RuntimeError, match="optimize failed"):
        latency_run.main(argv)
    assert not (tmp_path / "latency.json").exists()
    with psycopg.connect(pg_server.uri, autocommit=True) as conn:
        left = conn.execute(
            "SELECT count(*) FROM pg_database WHERE datname LIKE 'sda_lat_%'"
        ).fetchone()
    assert left == (0,)
