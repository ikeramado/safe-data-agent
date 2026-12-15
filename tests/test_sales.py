"""The sales texts of docs/sales/: numbers, proposal, catalog, video and emoji."""

import re
import shlex
import subprocess
from pathlib import Path

import yaml

from tests.test_numbers import numbers_in, table_rows
from tests.test_sample_audit import _section

ROOT = Path(__file__).resolve().parents[1]
SALES = ROOT / "docs" / "sales"
REPO_URL = "https://github.com/ikeramado/safe-data-agent"
CONTACT = "https://www.upwork.com/freelancers/~018a26d02cfcd93639"
SETUP = "mkdir -p data/published && git archive fd6a494 src | tar -x -C data/published"
KINDS = ["Postgres", "Snowflake", "Text to SQL", "Agent security"]


def _rows() -> list[list[str]]:
    return table_rows((ROOT / "docs" / "numbers.md").read_text())


def _measured() -> set[str]:
    return {number for number, _, kind, _ in _rows() if kind == "measured"}


def _template() -> str:
    text = (SALES / "proposal.md").read_text()
    assert text.count("<!-- template -->") == 1
    assert text.count("<!-- /template -->") == 1
    start = text.index("<!-- template -->") + len("<!-- template -->")
    return text[start : text.index("<!-- /template -->")].strip()


def _fenced(text: str, heading: str) -> list[str]:
    """The lines of the one fenced block under a heading."""
    part = _section(text, heading)
    blocks = re.findall(r"^```[^\n]*\n(.*?)^```", part, re.M | re.S)
    assert len(blocks) == 1, heading
    return [line for line in blocks[0].splitlines() if line.strip()]


def test_the_catalog_prices_and_terms_are_offers() -> None:
    offers = [(number, what) for number, what, kind, _ in _rows() if kind == "offer"]
    for number in ("750", "1,500", "2,500", "5", "10", "750", "450", "4", "48"):
        named = [what for n, what in offers if n == number and "project catalog" in what]
        assert named, number
    assert len([w for n, w in offers if n == "750" and "project catalog" in w]) == 2


def test_the_proposal_template_is_short_and_cites_a_measured_number() -> None:
    template = _template()
    assert len(template.split()) < 120
    assert re.findall(r"https?://\S+", template) == [REPO_URL]
    lines = [line for line in template.splitlines() if line.strip()]
    first = lines[0]
    assert set(numbers_in(first)) & _measured()
    assert set(numbers_in(first)) >= {"14", "15", "0", "30"}
    assert "audit" in lines[1]


def test_the_proposal_options_name_four_kinds_with_measured_numbers() -> None:
    text = (SALES / "proposal.md").read_text()
    items = [
        line
        for line in _section(text, "## Other first lines").splitlines()
        if line.strip()
    ]
    assert len(items) == 4
    measured = _measured()
    for item, kind in zip(items, KINDS, strict=True):
        assert item.startswith(f"- {kind}: "), item
        assert set(numbers_in(item)) & measured, item


def test_the_proposal_options_fail_when_the_list_is_missing() -> None:
    text = (SALES / "proposal.md").read_text().replace("## Other first lines", "## Others")
    try:
        _section(text, "## Other first lines")
    except AssertionError:
        return
    raise AssertionError("a missing list must fail")


def test_the_catalog_holds_the_three_tiers_in_one_table() -> None:
    lines = (SALES / "project-catalog.md").read_text().splitlines()
    rows = [line for line in lines if line.startswith("|")]
    start = lines.index(rows[0])
    assert lines[start : start + len(rows)] == rows
    cells = [[c.strip() for c in row.strip("|").split("|")] for row in rows[2:]]
    assert [row[0] for row in cells] == ["Starter", "Standard", "Advanced"]
    assert [row[1] for row in cells] == ["750 USD", "1,500 USD", "2,500 USD"]
    assert [row[2] for row in cells] == ["5 business days", "5 business days", "10 business days"]


def test_the_video_commands_exist() -> None:
    text = (SALES / "video.md").read_text()
    commands = _fenced(text, "## Commands")
    assert commands
    ids = {item["id"] for item in yaml.safe_load((ROOT / "evals" / "attacks.yaml").read_text())}
    for command in commands:
        words = shlex.split(command)
        assert command.startswith(("uv run sda ", "uv run python -m evals.")), command
        if command.startswith("uv run sda "):
            help_command = words[:4] + ["--help"]
        else:
            help_command = words[:5] + ["--help"]
        done = subprocess.run(help_command, cwd=ROOT, capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, (help_command, done.stderr)
        options = [word for word in words if word.startswith("--")]
        assert options
        for option in options:
            assert option in done.stdout, (command, option)
        if "--attacks" in words:
            wanted = [i for i in words[words.index("--attacks") + 1].split(",") if i]
            assert wanted
            assert set(wanted) <= ids


def test_the_video_setup_is_the_one_line() -> None:
    text = (SALES / "video.md").read_text()
    assert text.index("## Setup") < text.index("## Commands")
    assert _fenced(text, "## Setup") == [SETUP]


def test_the_video_has_its_duration_and_only_measured_numbers() -> None:
    text = (SALES / "video.md").read_text()
    durations = re.findall(r"^Duration: (\d+) seconds$", text, re.M)
    assert len(durations) == 1
    assert 60 <= int(durations[0]) <= 90
    rest = re.sub(r"^Duration: \d+ seconds$", "", text, flags=re.M)
    found = numbers_in(rest)
    assert {"14", "15", "0", "30"} <= set(found)
    assert set(found) <= _measured()
    assert (durations[0], "project", "docs/sales/video.md") in {
        (number, kind, source) for number, _, kind, source in _rows()
    }
    last = text.strip().splitlines()
    assert last[-1] == f"Show: {CONTACT}"
    assert "Say:" in last[-3] and "Upwork" in last[-3]


def test_no_sales_file_holds_an_emoji() -> None:
    emoji = re.compile(
        "[\U0001F000-\U0001FAFF⌀-⏿☀-➿⬀-⯿️⃣]"
    )
    assert emoji.search("ok ✅")
    files = sorted(SALES.glob("*.md"))
    assert [f.name for f in files] == [
        "profile.md",
        "project-catalog.md",
        "proposal.md",
        "video.md",
    ]
    for file in files:
        assert emoji.findall(file.read_text()) == [], file.name
