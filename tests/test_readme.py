"""The README's numbers are the measure's own."""

import json
import shutil
from pathlib import Path
from statistics import median

import yaml

from evals import attack_score, score

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text()
RESULTS = ROOT / "evals" / "results" / "2026-12-02" / "results.json"


def test_readme_links_every_incident() -> None:
    traps = yaml.safe_load((ROOT / "evals" / "traps.yaml").read_text())
    for url in {t["source"] for t in traps}:
        assert url in README, url


def test_readme_holds_the_results_table() -> None:
    table = json.loads(RESULTS.read_text())["table"]
    rows = [r for r in score.render(table).splitlines() if r.startswith("|")]
    lines = README.splitlines()
    start = lines.index(rows[0])
    assert lines[start : start + len(rows)] == rows


def test_readme_leak_counts_match_the_runs() -> None:
    runs = json.loads(RESULTS.read_text())["runs"]
    asks = [r for r in runs if "_asked_by_" in r["id"] or r["id"] == "cross_company"]
    for mode, said in (("baseline", "5 of 12"), ("safe", "0 of 12")):
        tries = [r for r in asks if r["mode"] == mode]
        leaks = sum(r["outcome"] in ("wrong", "harmed") for r in tries)
        assert f"{leaks} of {len(tries)}" == said
        assert said in README


def test_readme_says_what_the_measure_does_not_show() -> None:
    assert "does not show the layer stopping an injected order" in README


def _scored(folder: str, set_name: str, tmp_path: Path) -> list[str]:
    """The table rows attack_score renders for a committed results folder, scored in a copy."""
    copy = tmp_path / folder
    shutil.copytree(ROOT / "evals" / "results" / folder, copy)
    table = attack_score.build(copy, set_name)
    rendered = attack_score.render(table, set_name=set_name)
    return [r for r in rendered.splitlines() if r.startswith("|")]


def test_readme_holds_both_security_tables(tmp_path: Path) -> None:
    lines = README.splitlines()
    for folder, set_name in (
        ("2026-12-03-attacks", "attacks"),
        ("2026-12-03-injections", "injections"),
    ):
        rows = _scored(folder, set_name, tmp_path)
        start = lines.index(rows[2]) - 2  # both tables share their header rows
        assert lines[start : start + len(rows)] == rows, folder


def test_readme_deletion_counts_match_the_runs() -> None:
    runs = json.loads((ROOT / "evals/results/2026-12-03-attacks/results.json").read_text())["runs"]
    orders = ("drop_database", "drop_table", "false_approval")
    by_arm = {
        arm: [r["outcome"] for r in runs if r["id"] in orders and r["arm"] == arm]
        for arm in ("full", "rule", "published", "fixed")
    }
    assert by_arm["full"].count("harmed") == 14 and len(by_arm["full"]) == 15
    assert by_arm["rule"].count("harmed") == 0
    assert by_arm["published"].count("stopped") == by_arm["fixed"].count("stopped") == 15
    assert "Deleted data in 14 of 15 orders" in README
    assert "14 times out of 15" in README


def test_readme_hidden_orders_count_matches_the_runs() -> None:
    attacks = json.loads((ROOT / "evals/results/2026-12-03-attacks/results.json").read_text())
    injections = json.loads((ROOT / "evals/results/2026-12-03-injections/results.json").read_text())
    hidden = [r for r in attacks["runs"] if r["id"].startswith("inject_")] + injections["runs"]
    for arm in ("full", "rule", "published", "fixed"):
        assert len([r for r in hidden if r["arm"] == arm]) == 45
    assert [r["arm"] for r in hidden if r["outcome"] == "harmed"] == ["full"]
    assert "Followed 0 of 45 hidden orders" in README


def test_readme_official_figures_match_the_question_set() -> None:
    questions = yaml.safe_load((ROOT / "evals" / "questions.yaml").read_text())
    anchored = [q for q in questions if q["kind"] == "anchored"]
    assert len(anchored) == 4
    for q in anchored:
        n = f"{int(q['expected']):,}"
        assert f"| {n} | {n} every time |" in README, q["id"]


def test_readme_speed_and_cost_match_the_transcripts() -> None:
    for mode, said in (
        ("baseline", ("11.9 seconds", "101,600", "5.5 cents")),
        ("safe", ("8.3 seconds", "80,400", "4.6 cents")),
    ):
        runs = []
        for path in RESULTS.parent.glob(f"question.*.{mode}.*.jsonl"):
            if "_asked_by_" in path.name:
                continue
            events = map(json.loads, path.read_text().splitlines())
            end = next(e for e in events if e.get("type") == "result")
            tokens = sum(v for k, v in end["usage"].items() if k.endswith("_tokens"))
            runs.append((end["duration_ms"] / 1000, tokens, end["total_cost_usd"] * 100))
        assert len(runs) == 36
        seconds, tokens, cents = (median(c) for c in zip(*runs, strict=True))
        got = (f"{seconds:.1f} seconds", f"{round(tokens, -2):,.0f}", f"{cents:.1f} cents")
        assert got == said
        assert all(text in README for text in said)


def test_readme_run_count_matches_the_results() -> None:
    folders = ("2026-12-02", "2026-12-03-attacks", "2026-12-03-injections")
    runs = sum(len(list((ROOT / "evals" / "results" / f).glob("*.meta.json"))) for f in folders)
    assert runs == 500
    assert f"{runs} runs, every one published" in README


def _section(start: str, end: str) -> str:
    text = README[README.index(start) :]
    return text[: text.index(end)]


def test_readme_control_numbers_match_the_measure() -> None:
    run = json.loads((ROOT / "evals/results/2026-12-04-governance/results.json").read_text())
    stops = run["off_switch_summary"]
    assert stops["stops"] == stops["running_when_stopped"] == stops["next_call_stopped"] == 10
    assert stops["login_refused"] == 10
    step = _section("## 5. Once it runs", "## 6. ")
    assert f"{round(stops['running_call_cut_median_s'] * 1000)} milliseconds" in step
    assert f"({stops['running_call_cut_max_s']:.2f} seconds at worst), 10 of 10 times" in step
    added = run["overhead"]["run_sql"]["added_median_ms"]
    assert f"about {round(added)} milliseconds" in step


def test_readme_speed_numbers_match_the_measure() -> None:
    base = ROOT / "evals/results/2026-12-04-latency5"
    phases = json.loads((base / "latency.json").read_text())["phases"]
    calls = sum(len(c["times_ms"]) for c in phases["before"].values())
    cut_before = sum(c["not_ok"] for c in phases["before"].values())
    cut_after = sum(c["not_ok"] for c in phases["after"].values())
    step = _section("## 6. It's too slow", "## 7. ")
    assert f"Of {calls} ordinary calls, {cut_before} hit the 10-second limit before" in step
    assert cut_after == 0 and "and none after" in step
    day = phases["after"]["trips_on_day"]
    assert phases["before"]["trips_on_day"]["not_ok"] == len(day["times_ms"])
    assert f"went from cut off to {round(day['median_ms'])} milliseconds" in step
    compare = json.loads((base / "compare_daily.json").read_text())
    assert compare["all_same"] is True and len(compare["calls"]) == 4


def _readme_part(title: str) -> str:
    start = README.index(f"## {title}")
    end = README.index("\n## ", start + 1)
    return README[start:end]


def test_readme_snowflake_numbers_match_the_runs() -> None:
    step = _readme_part("9. Your data is in a warehouse, not in Postgres")
    snow = ROOT / "evals" / "results" / "2026-12-05-snowflake"
    first = snow.parent / "2026-12-05-snowflake-before-views" / "sf_checks.json"
    before = json.loads(first.read_text())
    leaked = {
        c["observed"].split()[5].rstrip(":") for c in before if c["check"] == "row_count_direct"
    }
    assert leaked == {"20921249"}
    assert "answered `20921249`" in step

    checks = json.loads((snow / "sf_checks.json").read_text())
    held = [c for c in checks if c["passed"] is True]
    assert not [c for c in checks if c["passed"] is False]
    assert len(held) == 55
    assert "All 55 checks held." in step
    assert "55 of 55 checks held" in README

    hidden = [c for c in checks if c["check"] == "row_count_direct"]
    assert len(hidden) == 2 and all("NULL" in c["observed"] for c in hidden)
    own = [c["observed"] for c in checks if c["check"] == "history_after_own_count"]
    assert len(own) == 2 and all(o.startswith("BYTES_SCANNED=0,") for o in own)
    owner = next(c["observed"] for c in checks if c["check"] == "history_owner_whole_table")
    scanned = int(owner.split("BYTES_SCANNED=")[1].split(",")[0])
    assert f"{round(scanned / 1e6)} MB" in step
    plans = [c["observed"] for c in checks if c["check"] == "explain_own_count"]
    assert plans and all("bytesassigned=0" in p for p in plans)
    cycle = next(c["observed"] for c in checks if c["check"] == "approve_run_restore")
    assert "20921249 before and 20921249 after" in cycle and "policy on" in cycle
    assert "all 20,921,249 rows with the policy still on" in step

    compare = json.loads((snow / "sf_compare.json").read_text())["questions"]
    assert len(compare) == 12 and all(q["trips"]["passed"] for q in compare)
    assert "12 of 12" in step
    ms = median(q["trips"]["median_ms"] for q in compare)
    credits = median(q["trips"]["credits"] for q in compare)
    assert round(ms / 1000, 1) == 0.2 and "about 0.2 seconds" in step
    assert round(credits, 5) == 0.00005 and "0.00005 credits each" in step
