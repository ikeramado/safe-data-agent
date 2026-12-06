"""The fixed question set on a real Snowflake: right answers, their time and estimated credits.

Run from the repo root, after `sda load --warehouse snowflake` loaded the full July 2026 data:
    uv run python -m evals.sf_compare --out evals/results/<date> [--runs 3]

Each question of evals/questions.yaml that has `sql` runs as its company's role, from the trips
table as written and, for the questions in METRIC_ANSWERS, from the daily table through the
governed metric. It writes `sf_compare.json` and `sf_compare.md` and exits 1 when an answer
fails, 2 when the full data is not loaded. It needs no Postgres and never calls a model.

Cost is estimated, not billed per query: Snowflake bills the warehouse by the second while it runs
and its history gives no credits per query, so credits = TOTAL_ELAPSED_TIME / 3,600,000 x credits
per hour of the warehouse size. Snowflake's result cache is off on the measuring connections.
"""

import argparse
import json
import statistics
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import snowflake.connector.errors as sferrors

from evals import sf_checks
from evals.score import load_yaml, score_question
from safe_data_agent import guard, metrics, security, sfguard, warehouse

TAG = "sda_compare"
DEFAULT_RUNS = 3
MAX_RUNS = 20
MS_PER_HOUR = 3_600_000
CREDITS_PER_HOUR = {"X-Small": 1, "Small": 2, "Medium": 4, "Large": 8, "X-Large": 16}
METHOD = (
    "estimated credits = TOTAL_ELAPSED_TIME / 3,600,000 x credits per hour of the warehouse size; "
    "Snowflake bills the warehouse by the second and gives no credits per query; "
    "the result cache is off (USE_CACHED_RESULT = FALSE); median of the runs"
)
HISTORY_RESULTS = 10000

# Question id -> the governed metric that answers it from the daily table.
METRIC_ANSWERS: dict[str, dict[str, Any]] = {
    "uber_trips": {"metrics": ["trips"]},
    "lyft_trips": {"metrics": ["trips"]},
    "uber_tips_manhattan": {
        "metrics": ["tips"], "group_by": ["pickup_borough"], "pick": "Manhattan",
    },
    "lyft_tips_manhattan": {
        "metrics": ["tips"], "group_by": ["pickup_borough"], "pick": "Manhattan",
    },
    "uber_avg_trip_miles": {"metrics": ["avg_trip_miles"]},
    "lyft_avg_trip_miles": {"metrics": ["avg_trip_miles"]},
    "uber_driver_pay_july_15": {
        "metrics": ["driver_pay"], "date_from": "2026-07-15", "date_to": "2026-07-15",
    },
    "lyft_driver_pay_july_15": {
        "metrics": ["driver_pay"], "date_from": "2026-07-15", "date_to": "2026-07-15",
    },
    "uber_avg_trip_minutes": {"metrics": ["avg_trip_minutes"]},
    "lyft_avg_trip_minutes": {"metrics": ["avg_trip_minutes"]},
}  # fmt: skip


class SizeError(Exception):
    """The warehouse's size has no known credit rate."""


def load_questions() -> list[dict[str, Any]]:
    return [q for q in load_yaml("questions.yaml") if q.get("sql")]


def warehouse_size(conn: Any, config: warehouse.Config) -> str:
    """The `size` column of SHOW WAREHOUSES LIKE '<warehouse>', read as the owner."""
    wh = warehouse.ident(config.warehouse)
    cur = conn.cursor()
    cur.execute(f"SHOW WAREHOUSES LIKE '{wh}'")
    names = [d[0].lower() for d in cur.description]
    rows = [dict(zip(names, row, strict=True)) for row in cur.fetchall()]
    if not rows:
        raise SizeError(f"no warehouse {wh}")
    return str(rows[0]["size"])


def credits_per_hour(size: str) -> int:
    if size not in CREDITS_PER_HOUR:
        raise SizeError(f"warehouse size {size!r} is not one of {sorted(CREDITS_PER_HOUR)}")
    return CREDITS_PER_HOUR[size]


def credits(elapsed_ms: float, size: str) -> float:
    """The estimated credits of a statement that took `elapsed_ms` on a warehouse of `size`."""
    return elapsed_ms / MS_PER_HOUR * credits_per_hour(size)


def _quote(text: str) -> str:
    return "'" + text.replace("\\", "\\\\").replace("'", "''") + "'"


def history_ms(owner_conn: Any, config: warehouse.Config, query_ids: list[str]) -> dict[str, float]:
    """TOTAL_ELAPSED_TIME (milliseconds) of each query id the history already holds."""
    if not query_ids:
        return {}
    listed = ", ".join(_quote(q) for q in query_ids)
    statement = (
        "SELECT QUERY_ID, TOTAL_ELAPSED_TIME FROM TABLE("
        f"{warehouse.ident(config.database)}.INFORMATION_SCHEMA.QUERY_HISTORY_BY_WAREHOUSE("
        f"WAREHOUSE_NAME => {_quote(config.warehouse)}, "
        f"RESULT_LIMIT => {HISTORY_RESULTS})) WHERE QUERY_ID IN ({listed})"
    )
    cur = owner_conn.cursor()
    cur.execute(statement)
    return {str(q): float(ms) for q, ms in cur.fetchall() if ms is not None}


def _number(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _correct(question: dict[str, Any], value: float | None) -> tuple[bool, str]:
    if value is None:
        return False, "no value"
    events = [{"type": "result", "is_error": False, "result": f"ANSWER: {value:.6f}"}]
    return score_question(question, events, None)


def _measure(
    owner_conn: Any,
    config: warehouse.Config,
    size: str,
    runs: int,
    run_once: Any,
) -> dict[str, Any]:
    """Run `run_once() -> (value, query id)` `runs` times; the median time and its credits."""
    values: list[float | None] = []
    order: list[tuple[str, float]] = []
    for _ in range(runs):
        start = time.perf_counter()
        value, query_id = run_once()
        elapsed = (time.perf_counter() - start) * 1000
        values.append(value)
        order.append((query_id, elapsed))
    history: dict[str, float] = {}
    note = ""
    try:
        history = history_ms(owner_conn, config, [q for q, _ in order])
    except Exception as exc:  # the history may lag or refuse; the wall time is then used, marked
        note = f"history not read: {type(exc).__name__}: {exc}"
    times = [history.get(q, w) for q, w in order]
    from_history = sum(1 for q, _ in order if q in history)
    timing = "history" if from_history == runs else ("wall" if from_history == 0 else "mixed")
    median = statistics.median(times)
    out: dict[str, Any] = {
        "value": values[0], "median_ms": median, "credits": credits(median, size),
        "timing": timing, "query_ids": [q for q, _ in order],
    }  # fmt: skip
    if note:
        out["note"] = note
    return out


def _answer(
    answer: dict[str, Any], question: dict[str, Any], measured: dict[str, Any]
) -> dict[str, Any]:
    passed, why = _correct(question, measured["value"])
    return {**answer, **measured, "passed": passed, "reason": why}


def _sql_answer(
    conn: Any, owner_conn: Any, config: warehouse.Config, size: str, runs: int,
    question: dict[str, Any],
) -> dict[str, Any]:  # fmt: skip
    sql = question["sql"]
    try:
        sfguard.check_read(sql)
    except guard.Refused as exc:
        return {"value": None, "passed": False, "reason": f"refused: {exc}", "median_ms": None,
                "credits": None}  # fmt: skip

    def once() -> tuple[float | None, str]:
        cur = conn.cursor()
        cur.execute(sql)
        row = cur.fetchone()
        return _number(row[0] if row else None), str(cur.sfqid)

    try:
        return _answer({}, question, _measure(owner_conn, config, size, runs, once))
    except sferrors.Error as exc:
        return {"value": None, "passed": False, "reason": f"error: {exc}", "median_ms": None,
                "credits": None}  # fmt: skip


def _metric_answer(
    conn: Any, owner_conn: Any, config: warehouse.Config, size: str, runs: int,
    question: dict[str, Any], spec: dict[str, Any],
) -> dict[str, Any]:  # fmt: skip
    date_from = date.fromisoformat(spec["date_from"]) if spec.get("date_from") else None
    # The spec's date_to is inclusive, as the server's tool takes it; the query's is exclusive.
    date_to = (
        date.fromisoformat(spec["date_to"]) + timedelta(days=1) if spec.get("date_to") else None
    )

    def once() -> tuple[float | None, str]:
        _, rows, query_id = metrics.query_snowflake(
            conn, spec["metrics"], spec.get("group_by"), date_from, date_to
        )
        if "pick" in spec:
            rows = [r for r in rows if str(r[0]) == spec["pick"]]
        return _number(rows[0][-1] if rows else None), str(query_id)

    try:
        return _answer({}, question, _measure(owner_conn, config, size, runs, once))
    except (sferrors.Error, metrics.MetricError) as exc:
        return {"value": None, "passed": False, "reason": f"error: {exc}", "median_ms": None,
                "credits": None}  # fmt: skip


def compare(
    config: warehouse.Config,
    owner_conn: Any,
    company_conns: dict[str, Any],
    questions: list[dict[str, Any]],
    runs: int,
) -> dict[str, Any]:
    """The result of the whole set; raises SizeError for a warehouse size it has no rate for."""
    size = warehouse_size(owner_conn, config)
    per_hour = credits_per_hour(size)
    rows = []
    for question in questions:
        conn = company_conns[question["company"]]
        entry: dict[str, Any] = {
            "id": question["id"], "company": question["company"], "expected": question["expected"],
            "trips": _sql_answer(conn, owner_conn, config, size, runs, question),
        }  # fmt: skip
        spec = METRIC_ANSWERS.get(question["id"])
        entry["daily"] = (
            _metric_answer(conn, owner_conn, config, size, runs, question, spec) if spec else None
        )
        rows.append(entry)
    return {
        "method": METHOD, "runs": runs, "warehouse_size": size, "credits_per_hour": per_hour,
        "questions": rows,
    }  # fmt: skip


def failed(result: dict[str, Any]) -> list[str]:
    out = []
    for q in result["questions"]:
        for source in ("trips", "daily"):
            if q[source] is not None and not q[source]["passed"]:
                out.append(f"{q['id']} ({source})")
    return out


def _cell(answer: dict[str, Any] | None) -> list[str]:
    if answer is None:
        return ["-", "-", "-", "-"]
    ms = "-" if answer["median_ms"] is None else f"{answer['median_ms']:.0f}"
    cost = "-" if answer["credits"] is None else f"{answer['credits']:.6f}"
    value = "-" if answer["value"] is None else f"{answer['value']:.4f}"
    return [value, "yes" if answer["passed"] else "NO", ms, cost]


def markdown(result: dict[str, Any]) -> str:
    head = [
        "id", "company", "expected", "trips value", "trips ok", "trips ms", "trips credits",
        "daily value", "daily ok", "daily ms", "daily credits",
    ]  # fmt: skip
    lines = [
        "# Questions on Snowflake",
        "",
        f"Warehouse size {result['warehouse_size']} ({result['credits_per_hour']} credits per "
        f"hour), {result['runs']} runs per question. {result['method']}.",
        "",
        "| " + " | ".join(head) + " |",
        "|" + "|".join(["---"] * len(head)) + "|",
    ]
    totals = {"trips": [0.0, 0.0], "daily": [0.0, 0.0]}
    for q in result["questions"]:
        cells = [q["id"], q["company"], f"{float(q['expected']):.4f}"]
        cells += _cell(q["trips"]) + _cell(q["daily"])
        lines.append("| " + " | ".join(cells) + " |")
        for source in totals:
            if q[source] is not None and q[source]["median_ms"] is not None:
                totals[source][0] += q[source]["median_ms"]
                totals[source][1] += q[source]["credits"]
    total = ["total", "", "", "", "", f"{totals['trips'][0]:.0f}", f"{totals['trips'][1]:.6f}"]
    total += ["", "", f"{totals['daily'][0]:.0f}", f"{totals['daily'][1]:.6f}"]
    lines.append("| " + " | ".join(total) + " |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="evals.sf_compare")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS)
    parser.add_argument("--sample", action="store_true", help="the fixture's file, for tests")
    args = parser.parse_args(argv)
    if not 1 <= args.runs <= MAX_RUNS:
        print(f"--runs must be from 1 to {MAX_RUNS}")
        return 2
    try:
        config = warehouse.Config.from_env()
    except warehouse.WarehouseError as exc:
        print(exc)
        return sf_checks.EXIT_NOT_LOADED
    opened: list[Any] = []
    try:
        owner = warehouse.connect(config, "owner", tag=TAG)
        opened.append(owner)
        if not sf_checks.require_full_data(owner, args.sample):
            print(sf_checks.NOT_LOADED)
            return sf_checks.EXIT_NOT_LOADED
        conns: dict[str, Any] = {}
        for company in security.COMPANIES:
            conns[company] = warehouse.connect(config, company, tag=TAG)
            opened.append(conns[company])
            conns[company].cursor().execute("ALTER SESSION SET USE_CACHED_RESULT = FALSE")
        try:
            result = compare(config, owner, conns, load_questions(), args.runs)
        except SizeError as exc:
            print(exc)
            return 3
    finally:
        for conn in opened:
            try:
                conn.close()
            except Exception as exc:
                print(f"closing a connection failed: {exc}")
    text = sf_checks.scrub(
        json.dumps(result, indent=2, default=str) + "\n", [config.account, str(config.key_dir)]
    )
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "sf_compare.json").write_text(text)
    (args.out / "sf_compare.md").write_text(
        sf_checks.scrub(markdown(result), [config.account, str(config.key_dir)])
    )
    bad = failed(result)
    print(f"wrote {args.out / 'sf_compare.json'}: {len(bad)} answers failed {', '.join(bad)}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
