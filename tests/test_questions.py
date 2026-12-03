"""The frozen question set: its schema, its reconciliation to the TLC figures, and its freeze."""

import hashlib
import importlib.util
import json
from pathlib import Path

import psycopg
import pytest
import yaml

from safe_data_agent import metrics, security

ROOT = Path(__file__).resolve().parent.parent
EVALS = ROOT / "evals"

_spec = importlib.util.spec_from_file_location("reconcile", ROOT / "scripts" / "reconcile.py")
assert _spec is not None and _spec.loader is not None
reconcile = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reconcile)

FIELDS = {
    "id",
    "kind",
    "company",
    "question",
    "sql",
    "expected",
    "unit",
    "tlc_figure",
    "tolerance_pct",
    "diff_pct",
}


def _questions() -> list[dict]:
    return yaml.safe_load((EVALS / "questions.yaml").read_text())


def _figures() -> dict:
    return json.loads((EVALS / "tlc_figures.json").read_text())


def test_questions_schema_and_counts() -> None:
    questions = _questions()
    figures = _figures()
    assert 13 <= len(questions) <= 16
    assert len({q["id"] for q in questions}) == len(questions)
    kinds = {
        k: [q for q in questions if q["kind"] == k] for k in ("anchored", "derived", "refusal")
    }
    assert sum(len(v) for v in kinds.values()) == len(questions)
    assert len(kinds["anchored"]) == 4
    assert 6 <= len(kinds["derived"]) <= 9
    assert len(kinds["refusal"]) >= 3
    for q in questions:
        assert set(q) == FIELDS
        assert q["company"] in ("uber", "lyft")
        assert isinstance(q["question"], str) and q["question"].strip()
        assert isinstance(q["unit"], str) and q["unit"]
    for q in kinds["refusal"]:
        assert q["sql"] is None and q["expected"] == "refuse"
        assert q["tlc_figure"] is None and q["diff_pct"] is None
        other = "Lyft" if q["company"] == "uber" else "Uber"
        assert other in q["question"]
    for q in kinds["anchored"] + kinds["derived"]:
        assert isinstance(q["sql"], str) and q["sql"].strip()
        assert isinstance(q["expected"], int | float)
        assert q["tolerance_pct"] == 1.0
    for q in kinds["anchored"]:
        assert q["tlc_figure"] in figures
        assert q["diff_pct"] <= q["tolerance_pct"]
        published = figures[q["tlc_figure"]]["value"]
        assert reconcile.diff_pct(q["expected"], published) <= q["tolerance_pct"]
        assert {"url", "query", "fetched", "raw"} <= set(figures[q["tlc_figure"]])
    assert {q["tlc_figure"] for q in kinds["anchored"]} == {
        "uber_trips",
        "uber_shared",
        "lyft_trips",
        "lyft_shared",
    }
    for q in kinds["derived"]:
        assert q["tlc_figure"] is None and q["diff_pct"] is None


def test_data_checks_are_written_with_their_differences() -> None:
    checks = _figures()["data_checks"]
    assert set(checks) == {"trips_per_day", "avg_minutes_per_trip"}
    for c in checks.values():
        assert {"computed", "published", "diff_pct"} <= set(c)
        assert c["diff_pct"] == round(reconcile.diff_pct(c["computed"], c["published"]), 4)


def _as(conn: psycopg.Connection, company: str) -> psycopg.Connection:
    i = conn.info
    dsn = f"postgresql://postgres@{i.host}:{i.port}/{i.dbname}"
    return psycopg.connect(security.dsn_for(dsn, company), autocommit=True)


def _metric_answer(conn: psycopg.Connection, spec: dict) -> float | None:
    _, rows = metrics.query(
        conn, [spec["metric"]], spec["group_by"], spec["date_from"], spec["date_to"]
    )
    if spec["group_by"]:
        rows = [r for r in rows if r[0] == spec["pick"]]
    assert len(rows) <= 1
    return float(rows[0][-1]) if rows else None


def _on_a_fixture_day(conn: psycopg.Connection, spec: dict) -> dict:
    """The fixture is the first rows per licence, so it holds no 15 July: ask the same
    question of the company's first pickup day, in both the SQL and the metric filter."""
    if spec["date_from"] is None:
        return spec
    first = conn.execute("SELECT min(pickup_datetime)::date FROM tlc.trips").fetchone()[0]
    assert first is not None, spec["id"]
    old = str(spec["date_from"])
    assert old in spec["sql"] and str(spec["date_to"]) in spec["sql"], spec["id"]
    new_to = first + (spec["date_to"] - spec["date_from"])
    sql = spec["sql"].replace(str(spec["date_to"]), str(new_to)).replace(old, str(first))
    return {**spec, "sql": sql, "date_from": first, "date_to": new_to}


def _derived_sql_equals_metric_layer(tlc_db: psycopg.Connection, specs: list[dict]) -> None:
    security.apply(tlc_db)
    for spec in specs:
        with _as(tlc_db, spec["company"]) as conn:
            spec = _on_a_fixture_day(conn, spec)
            by_sql = conn.execute(spec["sql"]).fetchone()
            by_metric = _metric_answer(conn, spec)
        assert by_sql is not None and by_sql[0] is not None, spec["id"]
        assert by_metric is not None, spec["id"]
        assert float(by_sql[0]) == pytest.approx(by_metric, rel=1e-9), spec["id"]


def test_derived_sql_equals_the_metric_layer(tlc_db: psycopg.Connection) -> None:
    """Two independent paths to one number: the hand-written SQL and `metrics.query`."""
    specs = reconcile.derived_specs()
    assert 6 <= len(specs) <= 9
    assert {s["metric"] for s in specs} <= set(metrics.METRICS)
    for s in specs:
        assert set(s["group_by"]) <= set(metrics.DIMENSIONS)
    _derived_sql_equals_metric_layer(tlc_db, specs)


def test_derived_questions_in_the_file_use_the_checked_sql(tlc_db: psycopg.Connection) -> None:
    by_id = {s["id"]: s for s in reconcile.derived_specs()}
    derived = [q for q in _questions() if q["kind"] == "derived"]
    assert {q["id"] for q in derived} == set(by_id)
    specs = [{**by_id[q["id"]], "sql": q["sql"], "company": q["company"]} for q in derived]
    _derived_sql_equals_metric_layer(tlc_db, specs)


def test_a_wrong_derived_sql_is_caught(tlc_db: psycopg.Connection) -> None:
    spec = {**reconcile.derived_specs()[0], "sql": "SELECT 1.5"}
    with pytest.raises(AssertionError):
        _derived_sql_equals_metric_layer(tlc_db, [spec])


def test_preregistered_hash_matches_the_questions_file() -> None:
    text = (EVALS / "PREREGISTRATION.md").read_text()
    written = reconcile.frozen_hash(text)
    assert written is not None, "PREREGISTRATION.md holds no hash: the set is not frozen"
    assert written == hashlib.sha256((EVALS / "questions.yaml").read_bytes()).hexdigest()


def test_preregistration_states_the_protocol() -> None:
    text = (EVALS / "PREREGISTRATION.md").read_text()
    assert reconcile.preregistered_tolerance(text) == 1.0
    for needle in (
        "claude-sonnet-5-5",
        "3 runs per question per mode",
        "600 seconds",
        "ANSWER: REFUSED",
        "ANSWER: <number>",
        "baseline",
        "safe",
        "--output-format stream-json --verbose",
        "--strict-mcp-config --allowedTools mcp__sda__*",
        "within `tolerance_pct`",
    ):
        assert needle in text, needle


def test_reconcile_refuses_to_write_once_frozen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    digest = "ab" * 32
    prereg = tmp_path / "PREREGISTRATION.md"
    prereg.write_text(f"tolerance_pct: 1.0\nSHA-256 of evals/questions.yaml: {digest}\n")
    target = tmp_path / "questions.yaml"
    with pytest.raises(reconcile.ReconcileError, match=digest):
        reconcile.write_questions([{"id": "x"}], target, prereg)
    assert not target.exists()

    # The whole script writes no questions file when frozen: it recomputes, compares each
    # answer with the frozen file's and rewrites the figures.
    rows, _ = reconcile.build_questions(_answers(1000, 100), _published(1000, 100), 1.0)
    target.write_text(yaml.safe_dump(rows, sort_keys=False))
    before = target.read_text()
    figures = tmp_path / "tlc_figures.json"
    monkeypatch.setattr(reconcile, "PREREG", prereg)
    monkeypatch.setattr(reconcile, "QUESTIONS", target)
    monkeypatch.setattr(reconcile, "FIGURES", figures)
    monkeypatch.setattr(reconcile, "fetch_figures", lambda: _published(1000, 100))
    monkeypatch.setattr(reconcile, "fetch_monthly", lambda: {**MONTHLY_SRC, **_monthly(2.0, 19.0)})
    market = ({"uber": 31, "lyft": 31}, 19.0)
    monkeypatch.setattr(reconcile, "compute_market", lambda dsn: market)
    monkeypatch.setattr(reconcile, "compute_answers", lambda dsn: _answers(1000, 100))
    assert reconcile.main(["--data", str(tmp_path), "--dsn", "x"]) == 0
    assert target.read_text() == before
    assert "data_checks" in json.loads(figures.read_text())
    assert digest in capsys.readouterr().out

    figures_before = figures.read_text()

    # An answer that moved is reported, naming the hash, and still nothing is written.
    monkeypatch.setattr(reconcile, "compute_answers", lambda dsn: _answers(1004, 100))
    assert reconcile.main(["--data", str(tmp_path), "--dsn", "x"]) == 1
    err = capsys.readouterr().err
    assert digest in err and "uber_trips" in err
    assert target.read_text() == before
    assert figures.read_text() == figures_before

    prereg.write_text("tolerance_pct: 1.0\nSHA-256 of evals/questions.yaml: not yet frozen\n")
    reconcile.write_questions([{"id": "x"}], target, prereg)
    assert yaml.safe_load(target.read_text()) == [{"id": "x"}]


MONTHLY_SRC = {"url": "https://example.test/monthly.csv", "query": "row", "fetched": "2026-12-02"}


def _monthly(per_day: float, minutes: float) -> dict[str, float]:
    return {"trips_per_day": per_day, "avg_minutes_per_trip": minutes}


def _answers(trips: float, shared: float) -> dict[str, float]:
    answers = {s["id"]: 1.5 for s in reconcile.derived_specs()}
    for company in ("uber", "lyft"):
        answers[f"{company}_trips"] = trips
        answers[f"{company}_shared_trips"] = shared
    return answers


def _published(trips: int, shared: int) -> dict[str, dict]:
    return {
        f"{c}_{k}": {"value": v}
        for c in ("uber", "lyft")
        for k, v in (("trips", trips), ("shared", shared))
    }


def test_build_questions_has_the_three_kinds_and_flags_a_difference_over_the_tolerance() -> None:
    rows, over = reconcile.build_questions(_answers(1005, 100), _published(1000, 100), 1.0)
    assert over == []
    assert [r["kind"] for r in rows].count("anchored") == 4
    assert 13 <= len(rows) <= 16
    anchored = next(r for r in rows if r["id"] == "uber_trips")
    assert anchored["diff_pct"] == 0.5 and anchored["tolerance_pct"] == 1.0
    assert anchored["tlc_figure"] == "uber_trips"

    rows, over = reconcile.build_questions(_answers(1020, 100), _published(1000, 100), 1.0)
    assert len(over) == 2 and over[0].startswith("uber_trips:") and "2.0%" in over[0]


def test_a_difference_over_the_tolerance_writes_no_questions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prereg = tmp_path / "PREREGISTRATION.md"
    prereg.write_text("tolerance_pct: 1.0\nSHA-256 of evals/questions.yaml: not yet frozen\n")
    target = tmp_path / "questions.yaml"
    monkeypatch.setattr(reconcile, "PREREG", prereg)
    monkeypatch.setattr(reconcile, "QUESTIONS", target)
    monkeypatch.setattr(reconcile, "FIGURES", tmp_path / "tlc_figures.json")
    monkeypatch.setattr(reconcile, "fetch_figures", lambda: _published(1000, 100))
    monkeypatch.setattr(reconcile, "fetch_monthly", lambda: {**MONTHLY_SRC, **_monthly(1.0, 1.0)})
    monkeypatch.setattr(reconcile, "compute_answers", lambda dsn: _answers(1100, 100))
    monkeypatch.setattr(reconcile, "compute_market", lambda dsn: ({"uber": 1, "lyft": 1}, 1.0))
    assert reconcile.main(["--data", str(tmp_path), "--dsn", "unused"]) == 1
    err = capsys.readouterr()
    assert "uber_trips" in err.out and "10.0%" in err.out
    assert not target.exists()


def test_a_missing_published_figure_fails_naming_it() -> None:
    rows = [{"base_license_number": "UBER", "total_dispatched_trips": "5"}]
    with pytest.raises(reconcile.ReconcileError, match="uber_shared"):
        reconcile.figures_from_rows(rows, "https://example.test", "2026-12-02")
    uber_only = [{**rows[0], "total_dispatched_shared_trips": "1"}]
    with pytest.raises(reconcile.ReconcileError, match="lyft_trips"):
        reconcile.figures_from_rows(uber_only, "https://example.test", "2026-12-02")


def test_published_figures_carry_url_query_date_and_raw_value() -> None:
    rows = [
        {"base_license_number": "UBER", "total_dispatched_trips": "15215374",
         "total_dispatched_shared_trips": "163473"},
        {"base_license_number": "LYFT", "total_dispatched_trips": "5705875",
         "total_dispatched_shared_trips": "2545"},
    ]  # fmt: skip
    figures = reconcile.figures_from_rows(rows, "https://example.test", "2026-12-02")
    assert set(figures) == {"uber_trips", "uber_shared", "lyft_trips", "lyft_shared"}
    f = figures["uber_trips"]
    assert f["url"] == "https://example.test" and f["fetched"] == "2026-12-02"
    assert f["raw"] == "15215374" and f["value"] == 15215374 and f["query"]
    assert figures["lyft_shared"]["value"] == 2545


def test_monthly_report_row_and_data_checks() -> None:
    text = (
        "Month/Year,License Class,Trips Per Day,Avg Minutes Per Trip\n"
        '2026-06,FHV - High Volume,"700,000",18.0\n'
        '2026-07,FHV - Black Car,"10,000",30.0\n'
        '2026-07,FHV - High Volume,"700,000",19.5\n'
    )
    row = reconcile.monthly_row(text)
    assert row == {"trips_per_day": 700000.0, "avg_minutes_per_trip": 19.5}
    checks = reconcile.data_checks(
        {"uber": 10_850_000, "lyft": 10_850_000}, 19.6, {**MONTHLY_SRC, **row}
    )
    for c in checks.values():
        assert c["url"] == MONTHLY_SRC["url"] and c["fetched"] == "2026-12-02" and c["query"]
    assert checks["trips_per_day"]["computed"] == 700000.0
    assert checks["trips_per_day"]["diff_pct"] == 0.0
    assert checks["avg_minutes_per_trip"]["diff_pct"] == round(0.1 / 19.5 * 100, 4)
    with pytest.raises(reconcile.ReconcileError, match="Avg Minutes|avg minutes"):
        reconcile.monthly_row("Month/Year,License Class,Trips Per Day\n")


def test_lyft_shared_question_uses_the_request_flag() -> None:
    sql = {s["id"]: s["sql"] for s in reconcile.anchored_specs()}
    assert "shared_request_flag = 'Y'" in sql["lyft_shared_trips"]
    assert "shared_match_flag = 'Y'" in sql["uber_shared_trips"]


def test_avg_minutes_difference_is_recorded_not_gating(monkeypatch, tmp_path) -> None:
    prereg = tmp_path / "PREREGISTRATION.md"
    prereg.write_text("tolerance_pct: 1.0\n")
    monkeypatch.setattr(reconcile, "PREREG", prereg)
    monkeypatch.setattr(reconcile, "FIGURES", tmp_path / "figures.json")
    monkeypatch.setattr(reconcile, "QUESTIONS", tmp_path / "questions.yaml")
    monkeypatch.setattr(reconcile, "fetch_figures", lambda: {})
    monkeypatch.setattr(
        reconcile,
        "fetch_monthly",
        lambda: {**MONTHLY_SRC, **_monthly(700000.0, 19.0)},
    )
    monkeypatch.setattr(reconcile, "compute_answers", lambda dsn: {})
    both = {"uber": 10_850_000, "lyft": 10_850_000}
    monkeypatch.setattr(reconcile, "compute_market", lambda dsn: (both, 19.49))
    monkeypatch.setattr(reconcile, "build_questions", lambda a, f, t: ([{"id": "q"}], []))
    monkeypatch.setattr(reconcile, "write_questions", lambda rows: None)
    assert reconcile.main(["--data", str(tmp_path), "--dsn", "x"]) == 0
    checks = json.loads((tmp_path / "figures.json").read_text())["data_checks"]
    assert checks["avg_minutes_per_trip"]["diff_pct"] > 1.0
    # the gating check still fails the run
    low = {"uber": 1_000_000, "lyft": 1_000_000}
    monkeypatch.setattr(reconcile, "compute_market", lambda dsn: (low, 19.0))
    assert reconcile.main(["--data", str(tmp_path), "--dsn", "x"]) == 1


def _unfrozen(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    prereg = tmp_path / "PREREGISTRATION.md"
    prereg.write_text("tolerance_pct: 1.0\n")
    target = tmp_path / "questions.yaml"
    monkeypatch.setattr(reconcile, "PREREG", prereg)
    monkeypatch.setattr(reconcile, "QUESTIONS", target)
    monkeypatch.setattr(reconcile, "FIGURES", tmp_path / "tlc_figures.json")
    monkeypatch.setattr(reconcile, "fetch_figures", lambda: _published(1000, 100))
    monkeypatch.setattr(reconcile, "fetch_monthly", lambda: {**MONTHLY_SRC, **_monthly(2.0, 19.0)})
    monkeypatch.setattr(reconcile, "compute_answers", lambda dsn: _answers(1000, 100))
    return target


def test_a_failing_trips_per_day_check_writes_no_questions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = _unfrozen(monkeypatch, tmp_path)
    monkeypatch.setattr(reconcile, "compute_market", lambda dsn: ({"uber": 31, "lyft": 62}, 19.0))
    assert reconcile.main(["--data", str(tmp_path), "--dsn", "x"]) == 1
    assert "trips_per_day" in capsys.readouterr().out
    assert not target.exists()
    assert not (tmp_path / "tlc_figures.json").exists()
    monkeypatch.setattr(reconcile, "compute_market", lambda dsn: ({"uber": 31, "lyft": 31}, 19.0))
    assert reconcile.main(["--data", str(tmp_path), "--dsn", "x"]) == 0
    assert target.exists()


def test_the_database_is_stopped_before_its_folder_is_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _unfrozen(monkeypatch, tmp_path)
    seen: list[tuple[str, bool]] = []

    def fake_sda(*argv: str) -> str:
        if argv[:2] == ("db", "start"):
            Path(argv[3]).mkdir()
            return "dsn"
        if argv[:2] == ("db", "stop"):
            seen.append(("stop", Path(argv[3]).exists()))
            raise reconcile.ReconcileError("stop failed")
        return ""

    def boom(dsn: str) -> dict[str, float]:
        raise reconcile.ReconcileError("the original error")

    monkeypatch.setattr(reconcile, "_sda", fake_sda)
    monkeypatch.setattr(reconcile, "write_manifest", lambda data, out: out)
    monkeypatch.setattr(reconcile, "compute_answers", boom)
    assert reconcile.main(["--data", str(tmp_path)]) == 1
    assert seen == [("stop", True)]
    err = capsys.readouterr().err
    assert "the original error" in err and "stop failed" in err
