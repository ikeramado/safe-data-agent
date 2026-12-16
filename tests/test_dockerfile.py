import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _copy_sources_before_sync() -> set[str]:
    sources: set[str] = set()
    seen_sync = False
    for raw in (ROOT / "Dockerfile").read_text().splitlines():
        line = raw.strip()
        if line.startswith("RUN uv sync"):
            seen_sync = True
            break
        if line.startswith("COPY "):
            parts = [p for p in line.split()[1:] if not p.startswith("--")]
            sources.update(parts[:-1])
    assert seen_sync
    return sources


def test_metadata_files_are_copied_and_not_ignored():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    named = [project["readme"], *project["license-files"]]
    assert "README.md" in named
    assert "LICENSE.md" in named

    copied = _copy_sources_before_sync()
    ignored = {
        ln.strip() for ln in (ROOT / ".dockerignore").read_text().splitlines()
    }
    for name in named:
        assert name in copied, name
        assert name not in ignored, name
