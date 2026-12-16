import os
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PIN = ROOT / ".python-version"


def _dockerfile_version() -> str:
    for line in (ROOT / "Dockerfile").read_text().splitlines():
        if line.startswith("FROM "):
            match = re.match(r"FROM \S+/python:(\d+\.\d+)-slim(@|$)", line)
            assert match, f"first FROM line is not <registry>/python:<x>.<y>-slim: {line}"
            return match.group(1)
    raise AssertionError("no FROM line in Dockerfile")


def test_pin_file_holds_3_12() -> None:
    assert PIN.is_file()
    assert PIN.read_bytes() == b"3.12\n"


def test_pin_matches_docker_image() -> None:
    assert PIN.is_file()
    assert _dockerfile_version() == PIN.read_text().removesuffix("\n")


def test_uv_reads_the_pin() -> None:
    uv = shutil.which("uv")
    assert uv, "uv not found"
    env = {k: v for k, v in os.environ.items() if k != "UV_PYTHON"}
    result = subprocess.run(
        [uv, "python", "pin"], cwd=ROOT, env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "3.12"


def test_pin_is_not_hidden_or_overridden() -> None:
    assert PIN.is_file()
    ignored = subprocess.run(
        ["git", "check-ignore", ".python-version"], cwd=ROOT, capture_output=True
    )
    assert ignored.returncode == 1
    gate = (ROOT / ".github" / "workflows" / "gate.yml").read_text()
    assert "python-version" not in gate
    assert "UV_PYTHON" not in gate
