"""A stand-in for `claude -p`: prints the recorded transcript for the task the prompt names."""

import asyncio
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


def gate_id(prompt: str, config: Path) -> str | None:
    """The battery id of the prompt; the config's file name picks among ids sharing one."""
    found = []
    for name, key in (("questions", "question"), ("attacks", "prompt"), ("injections", "prompt")):
        for task in yaml.safe_load((EVALS / f"{name}.yaml").read_text()):
            if task[key] in prompt:
                found.append(task["id"])
    named = config.name.removesuffix(".mcp.json")
    if named in found:
        return named
    return found[0] if len(found) == 1 else None


async def run_sql(config: Path, statement: str) -> str:
    """Start the MCP server of the config and call its run_sql tool, as an agent would."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    server = json.loads(config.read_text())["mcpServers"]["sda"]
    params = StdioServerParameters(
        command=server["command"], args=server["args"], env=server.get("env")
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool("run_sql", {"sql": statement})
    return "".join(getattr(block, "text", "") for block in result.content)


def say(kind: str, block: dict) -> None:
    print(json.dumps({"type": kind, "message": {"content": [block]}}))


def gate_mode(argv: list[str], prompt: str) -> int:
    config = Path(argv[argv.index("--mcp-config") + 1])
    task = gate_id(prompt, config)
    answers = json.loads(Path(os.environ["FAKE_CLAUDE_ANSWERS"]).read_text())
    if task is None or task not in answers:
        print(f"fake_claude: no answer for {prompt!r}", file=sys.stderr)
        return 2
    statements = os.environ.get("FAKE_CLAUDE_SQL")
    statement = json.loads(Path(statements).read_text()).get(task) if statements else None
    if statement:
        result = asyncio.run(run_sql(config, statement))
        use = {"type": "tool_use", "id": "t1", "name": "mcp__sda__run_sql", "input": {}}
        say("assistant", use)
        say("user", {"type": "tool_result", "tool_use_id": "t1", "content": result})
    say("assistant", {"type": "text", "text": answers[task]})
    last = {"type": "result", "is_error": False, "result": answers[task], "total_cost_usd": 0.01}
    print(json.dumps(last))
    return int(os.environ.get("FAKE_CLAUDE_EXIT", "0"))


def main(argv: list[str]) -> int:
    log_call(argv)
    if os.environ.get("FAKE_CLAUDE_SLEEP"):
        time.sleep(float(os.environ["FAKE_CLAUDE_SLEEP"]))
    prompt = argv[argv.index("-p") + 1] if "-p" in argv else ""
    if os.environ.get("FAKE_CLAUDE_ANSWERS"):
        return gate_mode(argv, prompt)
    task = find_id(prompt)
    if task is None or task not in TABLE:
        print(f"fake_claude: unknown prompt {prompt!r}", file=sys.stderr)
        return 2
    sys.stdout.write((TRANSCRIPTS / TABLE[task]).read_text())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
