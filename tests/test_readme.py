"""The README's numbers are the measure's own."""

import json
from pathlib import Path
from statistics import median

import yaml

from evals import score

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
    assert "does not show the layer preventing destruction" in README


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
