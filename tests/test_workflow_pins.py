"""Every action in the CI workflow is pinned to a commit that runs on Node.js 24."""

import re
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "gate.yml"

# Commits whose action.yml declares `using: node24`, checked on 2026-12-16.
NODE24 = {
    "actions/checkout": ("3d3c42e5aac5ba805825da76410c181273ba90b1", "v7.0.1"),
    "astral-sh/setup-uv": ("36300bab3f61b84e19f32b6bd26b7897f3c7e951", "v10.4.2"),
}


def _uses() -> list[str]:
    data = yaml.safe_load(WORKFLOW.read_text())
    found = []
    for job in data["jobs"].values():
        for step in job["steps"]:
            if "uses" in step:
                found.append(step["uses"])
    return found


def test_every_uses_is_pinned_to_a_full_hash():
    found = _uses()
    assert len(found) == 6
    for value in found:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", value), value


def test_every_uses_is_a_node24_commit():
    found = _uses()
    assert len(found) == 6
    for value in found:
        name, _, sha = value.partition("@")
        assert name in NODE24, value
        assert sha == NODE24[name][0], value


def test_every_uses_line_ends_with_its_version_comment():
    lines = [ln for ln in WORKFLOW.read_text().splitlines() if "uses:" in ln]
    assert len(lines) == 6
    for line in lines:
        name = line.split("uses:")[1].split("@")[0].strip()
        assert name in NODE24, line
        assert line.rstrip().endswith("# " + NODE24[name][1]), line
