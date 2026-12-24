"""Says in CI whether the release gate has to call the model for this push.

The gate runs unless every changed file is one it cannot read, or the same content already passed
on the merged branch. Any doubt or error means it runs. Writes `needed=true|false` to
$GITHUB_OUTPUT.
"""

import json
import os
import re
import subprocess
import urllib.request
from pathlib import Path

WORKFLOW = ".github/workflows/gate.yml"
# The only files a change can touch without a run. Everything else is measured.
HARMLESS = re.compile(
    r"docs/.*|evals/results/.*|[^/]+\.md|evals/[^/]+\.md|tests/[^/]+\.py|scripts/gate_needed\.py"
)


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def gate_lines(text: str) -> list[str]:
    """The workflow's lines that decide what the gate measures: the CLI's version, the command."""
    lines = (x.strip().removeprefix("- ") for x in text.splitlines())
    return [x for x in lines if "claude-code@" in x or "evals.gate" in x]


def measured(base: str, head: str) -> list[str]:
    """The files changed from base to head that the gate has to measure."""
    changed = git("diff", "--name-only", "--no-renames", "-z", base, head).split("\0")
    files = [f for f in changed if f and not HARMLESS.fullmatch(f)]
    if WORKFLOW in files:
        before, after = (gate_lines(git("show", f"{ref}:{WORKFLOW}")) for ref in (base, head))
        if before == after:
            files.remove(WORKFLOW)
    return files


def passed(repo: str, commit: str, token: str) -> bool:
    """Whether the gate's latest run on the commit, in GitHub's records, passed."""
    url = f"https://api.github.com/repos/{repo}/commits/{commit}/check-runs?check_name=gate"
    ask = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(ask, timeout=20) as answer:
        runs = json.load(answer)["check_runs"]
    # a pull request's own copy of the job is skipped: only runs that ended in a verdict count
    ran = [r["conclusion"] for r in runs if r["conclusion"] != "skipped"]
    return bool(ran) and all(c == "success" for c in ran)


def decide(env: dict[str, str], ask=passed) -> tuple[bool, str]:
    try:
        head = git("rev-parse", "HEAD").strip()
        if env["GITHUB_REF"] == "refs/heads/main":
            base = env["BEFORE"]
        else:
            base = git("merge-base", "origin/main", head).strip()
        files = measured(base, head)
        if not files:
            return False, "nothing the gate measures changed"
        parents = git("rev-list", "--parents", "-n", "1", head).split()[1:]
        if env["GITHUB_REF"] == "refs/heads/main" and len(parents) == 2:
            branch = parents[1]
            if not measured(branch, head) and ask(env["GITHUB_REPOSITORY"], branch, env["TOKEN"]):
                return False, f"the same content passed the gate on {branch[:7]}"
        return True, "changed: " + ", ".join(files[:10])
    except Exception as exc:  # any doubt is a run, never a skip
        return True, f"could not tell what changed ({type(exc).__name__})"


if __name__ == "__main__":
    needed, why = decide(dict(os.environ))
    print(f"The gate {'runs' if needed else 'does not need to call the model'}: {why}")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as out:
        out.write(f"needed={'true' if needed else 'false'}\n")
