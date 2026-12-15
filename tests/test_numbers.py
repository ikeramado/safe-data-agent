"""Every number in the checked files is listed in docs/numbers.md with its source."""

import re
from html import unescape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECKED = [
    "README.md",
    "docs/sample-audit.md",
    "docs/sales/project-catalog.md",
    "docs/sales/profile.md",
    "docs/sales/proposal.md",
    "docs/sales/video.md",
]
HEADER = "| Number | What it counts | Kind | Source |"
KINDS = {"measured", "cited", "project", "offer"}

_FENCE = re.compile(r"^[ \t]*(```|~~~).*?^[ \t]*\1[^\n]*$", re.M | re.S)
_BYLINE = re.compile(r"^By \[.*$", re.M)
_HEADING_NUMBER = re.compile(r"^(#{1,6}[ \t]+)\d+\.", re.M)
# An inline code span (kept as it is) or an HTML tag (only its alt text is kept).
_CODE_OR_TAG = re.compile(r"""(`[^`\n]*`)|<[A-Za-z/](?:"[^"]*"|'[^']*'|[^<>"'])*>""")
_ALT = re.compile(r"""\salt=(?:"([^"]*)"|'([^']*)')""")
_LINK_TARGET = re.compile(r"\]\((?:[^()\s]|\([^()\s]*\))*\)")
_URL = re.compile(r"""https?://[^\s)>"'`]+""")
_TOKEN = re.compile(r"\d[\d,]*(?:\.\d+)*")


def _tag(match: re.Match) -> str:
    if match.group(1):
        return match.group(1)
    alt = _ALT.search(match.group(0))
    return f" {unescape(alt.group(1) or alt.group(2) or '')} " if alt else " "


def numbers_in(text: str) -> list[str]:
    """The number tokens a reader sees in a markdown text, in order, repeats included."""
    for pattern, replacement in (
        (_FENCE, ""),
        (_BYLINE, ""),
        (_HEADING_NUMBER, r"\1"),
        (_CODE_OR_TAG, _tag),
        (_LINK_TARGET, "]"),
        (_URL, ""),
    ):
        text = pattern.sub(replacement, text)
    return [token.rstrip(",") for token in _TOKEN.findall(text)]


def table_rows(text: str) -> list[list[str]]:
    """The rows of the one table of docs/numbers.md, which is one contiguous block."""
    lines = text.splitlines()
    assert lines.count(HEADER) == 1
    start = lines.index(HEADER)
    end = start
    while end < len(lines) and lines[end].startswith("|"):
        end += 1
    assert not [line for line in lines[:start] + lines[end:] if line.startswith("|")]
    rows = [[c.strip() for c in line.strip("|").split("|")] for line in lines[start + 2 : end]]
    assert all(len(row) == 4 for row in rows)
    return rows


def unlisted(text: str, rows: list[list[str]]) -> set[str]:
    return set(numbers_in(text)) - {row[0] for row in rows}


def _rows() -> list[list[str]]:
    return table_rows((ROOT / "docs" / "numbers.md").read_text())


def test_numbers_in_counts_what_a_reader_sees() -> None:
    assert numbers_in("We ran 14 tries on 20,921,249 trips, in 11.9 s.") == [
        "14",
        "20,921,249",
        "11.9",
    ]
    assert numbers_in("Licence 1.0.0, in 2026, model 5.5.") == ["1.0.0", "2026", "5.5"]
    assert numbers_in("| a | 36 |\n|---|---|") == ["36"]
    assert numbers_in('<img src="a.svg" alt="7 of 9 and one day&#x27;s trips">') == ["7", "9"]
    assert numbers_in("It answered `20921249`.") == ["20921249"]
    assert numbers_in("Before July 15, it stopped.") == ["15"]
    assert numbers_in("[36 of them](a.md)") == ["36"]


def test_numbers_in_leaves_out_what_the_card_excludes() -> None:
    assert numbers_in("a\n```text\nrows 42\n```\nb") == []
    assert numbers_in("[x](https://a.org/2025/07/21) and [y](#1-an-agent)") == []
    assert numbers_in("see https://a.org/2025 now") == []
    assert numbers_in('<img width="100%" src="v2.svg"> <a href="p/3">x</a>') == []
    assert numbers_in("## 1. An agent") == []
    assert numbers_in("## 9. A warehouse, 55 checks") == ["55"]
    assert numbers_in("By [Iker](https://github.com/x) · December 2026") == []
    assert numbers_in("It took [number] seconds, nine in all, six in ten.") == []


def test_an_unlisted_number_fails_the_membership_check() -> None:
    rows = [["14", "orders", "measured", "evals/results"]]
    assert unlisted("14 orders", rows) == set()
    assert unlisted("14 orders and 77 more", rows) == {"77"}


def test_every_number_is_listed() -> None:
    assert len(numbers_in((ROOT / "README.md").read_text())) > 0
    rows = _rows()
    for name in CHECKED:
        assert unlisted((ROOT / name).read_text(), rows) == set(), name


def test_no_row_lists_a_number_that_is_gone() -> None:
    present = {n for name in CHECKED for n in numbers_in((ROOT / name).read_text())}
    rows = _rows()
    assert rows
    assert {row[0] for row in rows} - present == set()


def test_every_source_is_what_its_kind_says() -> None:
    readme = (ROOT / "README.md").read_text()
    results = (ROOT / "evals" / "results").resolve()
    for number, what, kind, source in _rows():
        row = (number, what, kind, source)
        assert what and kind in KINDS, row
        if kind == "measured":
            path = (ROOT / source).resolve()
            assert path.is_relative_to(results) and path.exists(), row
        elif kind == "project":
            path = (ROOT / source).resolve()
            assert source and path.is_relative_to(ROOT) and path.exists(), row
        elif kind == "cited":
            assert source.startswith("http") and f"]({source})" in readme, row
        else:
            assert source == "offer", row
