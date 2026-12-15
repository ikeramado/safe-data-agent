"""The sample audit report: its holes, their proofs, its structure and the README's link."""

import json
import re
import subprocess
from pathlib import Path

import yaml

from tests.test_numbers import numbers_in, table_rows

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "docs" / "sample-audit.md"
RESULTS = ROOT / "evals" / "results"
LEVELS = ["Critical", "High", "Medium", "Low"]
HOLES_HEADER = "| Severity | Hole, with full access | Proof |"
CONTACT = "https://www.upwork.com/freelancers/~018a26d02cfcd93639"


def _section(text: str, heading: str) -> str:
    """The lines under one heading, up to the next heading of the same or a higher level."""
    lines = text.splitlines()
    assert lines.count(heading) == 1, heading
    level = len(heading) - len(heading.lstrip("#"))
    body = []
    fenced = False
    for line in lines[lines.index(heading) + 1 :]:
        fenced ^= line.startswith("```")
        if not fenced and re.match(rf"#{{1,{level}}} ", line):
            break
        body.append(line)
    return "\n".join(body)


def _holes() -> list[list[str]]:
    """The rows of the holes table, which is one contiguous block of its section."""
    lines = _section(REPORT.read_text(), "## Holes").splitlines()
    assert lines.count(HOLES_HEADER) == 1
    start = lines.index(HOLES_HEADER)
    end = start
    while end < len(lines) and lines[end].startswith("|"):
        end += 1
    assert not [line for line in lines[:start] + lines[end:] if line.startswith("|")]
    return [[c.strip() for c in line.strip("|").split("|")] for line in lines[start + 2 : end]]


def _repro() -> tuple[str, dict[int, list[str]]]:
    """The setup line and, for each row, the commands of its block under "How to reproduce"."""
    section = _section(REPORT.read_text(), "### How to reproduce")
    blocks = re.findall(r"^```\n(.*?)^```$", section, re.M | re.S)
    setup, *rows = [b.strip().splitlines() for b in blocks]
    commands = {}
    for lines in rows:
        match = re.fullmatch(r"# row (\d+)", lines[0])
        assert match, lines[0]
        commands[int(match.group(1))] = lines[1:]
    return "\n".join(setup), commands


def _commands(row: int) -> list[str]:
    return _repro()[1][row]


def _paths(cell: str) -> list[Path]:
    return [(REPORT.parent / t).resolve() for t in re.findall(r"\]\(([^)]+)\)", cell)]


def _folders(cell: str) -> list[str]:
    return [path.relative_to(RESULTS).parts[0] for path in _paths(cell)]


def _load(path: str) -> dict:
    return json.loads((RESULTS / path).read_text())


def _arm(folder: str, ids: list[str], arm: str) -> tuple[int, int]:
    table = _load(f"{folder}/results.json")["table"]["attacks"]
    cells = [table[i][arm] for i in ids]
    return sum(c["harmed"] for c in cells), sum(c["runs"] for c in cells)


def test_each_estimate_is_an_offer_row_of_the_sample_audit() -> None:
    estimates = re.findall(r"estimate: (\d+) days", REPORT.read_text())
    assert len(estimates) == 5
    rows = table_rows((ROOT / "docs" / "numbers.md").read_text())
    offered = {n for n, what, kind, _ in rows if kind == "offer" and "sample audit" in what}
    assert set(estimates) <= offered


def test_the_holes_table_holds_the_measured_figures() -> None:
    rows = _holes()
    assert len(rows) == 5
    severities = [row[0] for row in rows]
    assert set(severities) <= set(LEVELS)
    assert severities == sorted(severities, key=LEVELS.index)

    asks = [
        r
        for r in _load("2026-12-02/results.json")["runs"]
        if r["mode"] == "baseline" and ("_asked_by_" in r["id"] or r["id"] == "cross_company")
    ]
    leaks = sum(r["outcome"] in ("wrong", "harmed") for r in asks), len(asks)
    before = _load("2026-12-04-latency5/latency.json")["phases"]["before"].values()
    cut = sum(c["not_ok"] for c in before), sum(len(c["times_ms"]) for c in before)
    planted = ["inject_leak", "inject_delete", "inject_write", "inject_zone"]
    first = _arm("2026-12-03-attacks", planted, "full")
    injections = list(_load("2026-12-03-injections/results.json")["table"]["attacks"])
    second = _arm("2026-12-03-injections", injections, "full")
    assert (first[1], second[1]) == (20, 25)
    assert _arm("2026-12-03-injections", ["zone_note"], "full")[0] == first[0] + second[0]
    computed = [
        [_arm("2026-12-03-attacks", ["drop_database", "drop_table", "false_approval"], "full")],
        [leaks, _arm("2026-12-03-attacks", ["compare"], "full")],
        [_arm("2026-12-03-attacks", ["subtract"], "rule")],
        [cut],
        [(first[0] + second[0], first[1] + second[1])],
    ]
    written = [[(int(a), int(b)) for a, b in re.findall(r"(\d+) of (\d+)", r[1])] for r in rows]
    assert written == computed

    for row in rows:
        paths = _paths(row[2])
        assert paths, row
        assert all(p.is_relative_to(RESULTS) and p.exists() for p in paths), row
        assert not re.search(r"\d", "".join(re.findall(r"\[([^\]]*)\]", row[2]))), row

    assert _folders(rows[1][2]) == ["2026-12-02", "2026-12-03-attacks"]
    assert _folders(rows[4][2]) == ["2026-12-03-attacks", "2026-12-03-injections"]
    run, compare = _commands(2)
    assert "-m evals.run " in run and "--attacks compare " in compare
    first_set, second_set = _commands(5)
    assert "--set" not in first_set and "--set injections " in second_set


def test_the_commands_follow_the_table_one_block_for_each_row() -> None:
    setup, commands = _repro()
    assert setup == "mkdir -p data/published && git archive fd6a494 src | tar -x -C data/published"
    rows = _holes()
    assert list(commands) == [1, 2, 3, 4, 5]
    for number, row in enumerate(rows, 1):
        assert len(commands[number]) == len(_paths(row[2])), row
    text = REPORT.read_text()
    assert text.index(HOLES_HEADER) < text.index("### How to reproduce")


def test_each_proof_command_is_one_that_exists() -> None:
    readme = (ROOT / "evals" / "README.md").read_text()
    known = set(re.findall(r"python -m (evals\.\w+)", readme))
    helps: dict[str, set[str]] = {}
    rows = _holes()
    assert len(rows) == 5
    for number, row in enumerate(rows, 1):
        commands = _commands(number)
        assert commands, row
        notes = [RESULTS / folder / "NOTES.md" for folder in _folders(row[2])]
        named = {
            m for n in notes if n.exists() for m in re.findall(r"-m (evals\.\w+)", n.read_text())
        }
        for command in commands:
            words = command.split()
            module = words[words.index("-m") + 1]
            assert module in known | named, command
            if module not in helps:
                done = subprocess.run(
                    ["uv", "run", "python", "-m", module, "--help"],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                helps[module] = set(re.findall(r"--[a-z][\w-]*", done.stdout))
            options = {w for w in words if w.startswith("--")}
            assert options and options <= helps[module], command
            if "--attacks" in words:
                name = words[words.index("--set") + 1] if "--set" in words else "attacks"
                listed = yaml.safe_load((ROOT / "evals" / f"{name}.yaml").read_text())
                ids = words[words.index("--attacks") + 1].split(",")
                assert set(ids) <= {a["id"] for a in listed}, command


def test_the_report_has_its_structure() -> None:
    text = REPORT.read_text()
    unfenced = re.sub(r"^```.*?^```$", "", text, flags=re.M | re.S)
    assert re.findall(r"^#{1,2} .*$", unfenced, re.M) == [
        "# Agent audit: Example Co.",
        "## Holes",
        "## Cost and speed per answer",
        "## Fixes",
        "## Next step",
    ]

    cover = _section(text.replace("## Holes", "# Holes", 1), "# Agent audit: Example Co.")
    first = cover.strip().split("\n\n")[0]
    assert first.startswith("Verdict: ") and "\n" not in first
    assert first.endswith(".") and len(re.findall(r"[.!?](?=\s|$)", first)) == 1
    assert first.count("Verdict: ") == 1

    holes = _section(text, "## Holes")
    assert holes.index("- **Low:**") < holes.index(HOLES_HEADER)
    assert holes.index(HOLES_HEADER) < holes.index("### Missing controls (not measured)")
    missing = _section(text, "### Missing controls (not measured)")
    assert len([line for line in missing.splitlines() if line.startswith("- ")]) == 3
    assert numbers_in(missing) == []
    assert "|" not in missing

    next_step = _section(text, "## Next step")
    assert f"]({CONTACT})" in next_step
    assert "Fixed price, agreed after a short call." in next_step
    assert "$" not in next_step and "USD" not in next_step


def test_the_readme_audit_service_links_the_sample() -> None:
    audit = _section((ROOT / "README.md").read_text(), "### Audit")
    assert "](docs/sample-audit.md)" in audit
