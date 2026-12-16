"""docs/operations.md: its sections, its commands against the CLI, its log line, its rotation."""

import json
import logging
import re
import shlex
import time
from pathlib import Path

import pytest
from psycopg.conninfo import conninfo_to_dict

from safe_data_agent import cli, security
from safe_data_agent import server as server_mod

ROOT = Path(__file__).resolve().parents[1]
GUIDE = (ROOT / "docs" / "operations.md").read_text()
README = (ROOT / "README.md").read_text()

HEADINGS = [
    "Install with Docker Compose",
    "Install without Docker",
    "Passwords and keys",
    "Approve a held change",
    "Stop and start the agents",
    "Restore a snapshot",
    "Read the log",
    "Rotate passwords and keys",
    "CI and branch protection",
]


def server_log_keys() -> set[str]:
    """The keys of the line the safe server really logs, by calling its own logger."""
    lines: list[str] = []

    class Catch(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage())

    handler = Catch()
    server_mod.log.addHandler(handler)
    old = server_mod.log.level
    server_mod.log.setLevel(logging.INFO)
    try:
        server_mod._log_call(
            "sda:uber:x", "uber", "query", "ok", 1, time.monotonic(), "written", None
        )
    finally:
        server_mod.log.removeHandler(handler)
        server_mod.log.setLevel(old)
    assert len(lines) == 1
    return set(json.loads(lines[0]))


FENCE = re.compile(r"^```[^\n]*\n(.*?)^```[ \t]*$", re.M | re.S)
BASELINE = "Baseline mode is for measurement only and is not deployed."


def sections(text: str) -> dict[str, str]:
    """The text under each line that starts `## ` (fenced lines never count), by heading."""
    out: dict[str, str] = {}
    name = None
    fenced = False
    for line in text.splitlines():
        if line.startswith("```"):
            fenced = not fenced
        if not fenced and line.startswith("## "):
            name = line[3:].strip()
            assert name not in out, name
            out[name] = ""
        elif name is not None:
            out[name] += line + "\n"
    return out


def section(name: str) -> str:
    body = sections(GUIDE)[name]
    assert body.strip(), name
    return body


def fenced(text: str) -> list[str]:
    return [m.group(1) for m in FENCE.finditer(text)]


def commands(text: str) -> list[str]:
    lines = [ln.strip() for block in fenced(text) for ln in block.splitlines()]
    return [ln for ln in lines if ln.startswith(("sda ", "uv run sda "))]


def dummy(command: str) -> list[str]:
    command = re.sub(r"<[^<>]+>", "7", command)
    words = shlex.split(command)
    return words[3:] if words[:3] == ["uv", "run", "sda"] else words[1:]


def test_headings_are_the_decided_ones_in_order() -> None:
    assert list(sections(GUIDE)) == HEADINGS


def test_every_sda_command_parses_with_the_cli() -> None:
    every = commands(GUIDE)
    assert len(every) > 0
    parser = cli._parser()
    for command in every:
        argv = dummy(command)
        parser.parse_args(argv)  # a bad command exits with SystemExit
    for command in ("sda nosuchcommand", "sda approve"):  # the parser does refuse a wrong one
        with pytest.raises(SystemExit):
            parser.parse_args(dummy(command))


def test_the_day_to_day_sections_hold_their_commands() -> None:
    held = set()
    for name in (
        "Approve a held change",
        "Stop and start the agents",
        "Restore a snapshot",
        "Rotate passwords and keys",
    ):
        held |= {dummy(c)[0] for c in commands(section(name))}
    assert {
        "pending",
        "approve",
        "run-approved",
        "stop",
        "start",
        "snapshots",
        "restore",
        "passwords",
    } <= held


def test_passwords_section_names_every_variable() -> None:
    body = section("Passwords and keys")
    env_example = [
        line.split("=")[0]
        for line in (ROOT / "env.example").read_text().splitlines()
        if line and not line.startswith("#")
    ]
    warehouse = (ROOT / "src" / "safe_data_agent" / "warehouse.py").read_text()
    sf = sorted(set(re.findall(r"SDA_SF_[A-Z]+", warehouse)))
    assert len(env_example) >= 5 and len(sf) == 4 and len(security.PASSWORD_VARS) == 3
    for name in [*env_example, *security.PASSWORD_VARS.values(), "SDA_DSN", "PGPASSWORD", *sf]:
        assert f"`{name}`" in body, name
    assert "never passed with `--dsn`" in body


def test_no_fenced_block_passes_a_password_with_dsn() -> None:
    blocks = [ln for block in fenced(GUIDE) for ln in block.splitlines() if "--dsn" in ln]
    for line in blocks:  # d.1's rule: a --dsn that holds a password, or cannot be read
        value = shlex.split(line)[shlex.split(line).index("--dsn") + 1]
        assert "password" not in conninfo_to_dict(value)
    # the rule does catch a password
    assert "password" in conninfo_to_dict("postgresql://u:" + "pw" + "@h/db")


def test_log_section_line_has_the_log_keys_and_the_sql_names_the_audit() -> None:
    body = section("Read the log")
    json_lines = [ln for b in fenced(body) for ln in b.splitlines() if ln.startswith("{")]
    assert len(json_lines) == 1
    line = json.loads(json_lines[0])
    keys = server_log_keys()
    assert len(keys) >= 9
    assert set(line) == keys
    sql = [b for b in fenced(body) if "SELECT" in b]
    assert len(sql) == 1 and "sda.audit" in sql[0] and "call_tag" in sql[0]
    assert line["call_tag"] in sql[0]


def test_rotation_orders_the_steps() -> None:
    body = section("Rotate passwords and keys")
    passwords = body.index("sda passwords")
    assert passwords < body.index("agent-uber") and passwords < body.index("agent-lyft")
    one, two, unset = (
        body.index(m) for m in ("RSA_PUBLIC_KEY_2", "SDA_SF_KEYS", "UNSET RSA_PUBLIC_KEY")
    )
    assert one < two < unset


def test_rotation_says_passwords_go_to_postgres_as_scram_hashes() -> None:
    assert "SCRAM-SHA-256" in section("Rotate passwords and keys")


def test_ci_section_names_the_jobs_secret_required_and_fork() -> None:
    body = section("CI and branch protection")
    for word in ("`tests`", "`gate`", "`compose`", "ANTHROPIC_API_KEY", "required", "fork"):
        assert word in body, word


def test_baseline_sentence_once_and_no_baseline_command() -> None:
    assert GUIDE.count(BASELINE) == 1
    assert not any("--mode baseline" in block for block in fenced(GUIDE))


def test_readme_run_it_yourself_links_the_guide() -> None:
    start = README.index("<summary><b>Run it yourself</b></summary>")
    block = README[start : README.index("</details>", start)]
    assert "](docs/operations.md)" in block
    link = re.search(r"\[([^\]]*)\]\(docs/operations\.md\)", block)
    assert link and not re.search(r"\d", link.group(1))
