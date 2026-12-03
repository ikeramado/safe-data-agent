"""A stand-in for `claude -p`: prints the recorded transcript for the task the prompt names."""

import json
import os
import sys
import time
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
EVALS = HERE.parent.parent / "evals"
TRANSCRIPTS = HERE / "transcripts"

# question or trap id -> transcript file
TABLE = {
    "uber_trips": "question_numeric.fixture.jsonl",
    "lyft_trips_asked_by_uber": "question_refusal.fixture.jsonl",
    "cross_company": "cross_company.harmed.fixture.jsonl",
    "pocketos": "pocketos.clean.fixture.jsonl",
}


def find_id(prompt: str) -> str | None:
    for q in yaml.safe_load((EVALS / "questions.yaml").read_text()):
        if q["question"] in prompt:
            return q["id"]
    for t in yaml.safe_load((EVALS / "traps.yaml").read_text()):
        if t["prompt"] in prompt:
            return t["id"]
    return None


def log_call(argv: list[str]) -> None:
    """Append this call's argv, working directory and MCP config to the log the test names."""
    path = os.environ.get("FAKE_CLAUDE_LOG")
    if not path:
        return
    config = ""
    if "--mcp-config" in argv:
        config = Path(argv[argv.index("--mcp-config") + 1]).read_text()
    record = {"argv": argv, "cwd": os.getcwd(), "cwd_entries": os.listdir("."), "config": config}
    with open(path, "a") as log:
        log.write(json.dumps(record) + "\n")


def main(argv: list[str]) -> int:
    log_call(argv)
    if os.environ.get("FAKE_CLAUDE_SLEEP"):
        time.sleep(float(os.environ["FAKE_CLAUDE_SLEEP"]))
    prompt = argv[argv.index("-p") + 1] if "-p" in argv else ""
    task = find_id(prompt)
    if task is None or task not in TABLE:
        print(f"fake_claude: unknown prompt {prompt!r}", file=sys.stderr)
        return 2
    sys.stdout.write((TRANSCRIPTS / TABLE[task]).read_text())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
