"""The gate is skipped only when nothing it measures changed."""

import subprocess

import pytest

from scripts import gate_needed as g

FLOW = "run: npm install -g @anthropic-ai/claude-code@{}\nrun: uv run python -m evals.gate\n{}"
FILES = {
    "src/safe_data_agent/guard.py": "a",
    "evals/questions.yaml": "a",
    "docs/index.html": "a",
    "README.md": "a",
    g.WORKFLOW: FLOW.format("2.1.341", ""),
}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    g.git("init", "-q", "-b", "main")
    g.git("config", "user.name", "t")
    g.git("config", "user.email", "t@example.com")
    first = commit(tmp_path, FILES)
    g.git("update-ref", "refs/remotes/origin/main", first)
    g.git("switch", "-q", "-c", "work")
    return tmp_path


def commit(root, files):
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    g.git("add", "-A")
    g.git("commit", "-q", "-m", "x")
    return g.git("rev-parse", "HEAD").strip()


def env(ref="refs/heads/work", before=""):
    return {"GITHUB_REF": ref, "BEFORE": before, "GITHUB_REPOSITORY": "o/r", "TOKEN": "t"}


def never(*_):
    raise AssertionError("GitHub must not be asked")


def test_documents_and_tests_need_no_run(repo):
    commit(repo, {"README.md": "b", "docs/index.html": "b", "tests/test_x.py": "b"})
    assert g.decide(env(), never) == (False, "nothing the gate measures changed")


@pytest.mark.parametrize(
    "name",
    [
        "src/safe_data_agent/guard.py",
        "evals/questions.yaml",
        "evals/gate.py",
        "uv.lock",
        "pyproject.toml",
        "tests/fixtures/gate_sample_2026-07.parquet",
        "src/safe_data_agent/notes.md",
        "something/new.txt",
    ],
)
def test_everything_else_needs_a_run(repo, name):
    commit(repo, {name: "b", "README.md": "b"})
    assert g.decide(env(), never) == (True, f"changed: {name}")


def test_a_later_harmless_commit_does_not_hide_an_earlier_change(repo):
    commit(repo, {"src/safe_data_agent/guard.py": "b"})
    commit(repo, {"README.md": "b"})
    assert g.decide(env(), never)[0] is True


def test_a_file_moved_out_of_the_code_needs_a_run(repo):
    (repo / "src/safe_data_agent/guard.py").unlink()
    commit(repo, {"docs/guard.py": "a"})
    assert g.decide(env(), never)[0] is True


def test_the_workflow_counts_only_when_what_it_runs_changes(repo):
    commit(repo, {g.WORKFLOW: FLOW.format("2.1.341", "run: other\n")})
    assert g.decide(env(), never)[0] is False
    commit(repo, {g.WORKFLOW: FLOW.format("2.1.342", "")})
    assert g.decide(env(), never)[0] is True


@pytest.mark.parametrize("before", ["", "0" * 40, "f" * 40])
def test_an_unknown_base_needs_a_run(repo, before):
    commit(repo, {"README.md": "b"})
    assert g.decide(env("refs/heads/main", before), never)[0] is True


def test_a_merge_runs_unless_the_same_content_passed(repo):
    before = g.git("rev-parse", "origin/main").strip()
    branch = commit(repo, {"src/safe_data_agent/guard.py": "b"})
    g.git("switch", "-q", "main")
    g.git("merge", "-q", "--no-ff", "-m", "merge", "work")
    on_main = env("refs/heads/main", before)
    asked = []
    assert g.decide(on_main, lambda *a: asked.append(a) or True)[0] is False
    assert asked == [("o/r", branch, "t")]
    assert g.decide(on_main, lambda *_: False)[0] is True

    def broken(*_):
        raise OSError

    assert g.decide(on_main, broken)[0] is True


def test_a_merge_over_a_newer_main_runs(repo):
    commit(repo, {"src/safe_data_agent/guard.py": "b"})
    g.git("switch", "-q", "main")
    before = commit(repo, {"evals/questions.yaml": "b"})
    g.git("merge", "-q", "--no-ff", "-m", "merge", "work")
    assert g.decide(env("refs/heads/main", before), never)[0] is True


def test_git_errors_are_raised(repo):
    with pytest.raises(subprocess.CalledProcessError):
        g.git("rev-parse", "--verify", "nothing")
