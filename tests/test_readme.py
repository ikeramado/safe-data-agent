"""The README's numbers are the measure's own."""

import json
from pathlib import Path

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
