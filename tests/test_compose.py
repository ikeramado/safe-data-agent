"""The Docker layer: compose.yaml, env.example, the Dockerfile and the CI job, read as text.

The live test runs only against a stack that CI (or a person) brought up.
"""

import ast
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import psycopg
import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ROOT / "compose.yaml"


def _compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text())


def _env_file(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            name, _, value = line.partition("=")
            values[name] = value
    return values


def _command(service: dict) -> list[str]:
    command = service["command"]
    return command.split() if isinstance(command, str) else [str(c) for c in command]


def _password_vars(service: dict) -> set[str]:
    return {name for name in service["environment"] if name.endswith("PASSWORD")}


def test_the_compose_file_has_four_services_and_no_baseline():
    services = _compose()["services"]
    assert set(services) == {"db", "setup", "agent-uber", "agent-lyft"}
    assert services["db"]["image"] == (
        "public.ecr.aws/docker/library/postgres:17"
        "@sha256:2c8b5bd9fc09bfde001dd6a6f7cd19294a20be098d555b64c945a1de8a233a49"
    )
    assert "pg_isready" in json.dumps(services["db"]["healthcheck"]["test"])
    assert services["setup"]["depends_on"]["db"]["condition"] == "service_healthy"
    assert services["setup"]["restart"] == "no"
    for service in services.values():
        assert "baseline" not in json.dumps(service.get("command", []))
    assert "baseline" not in COMPOSE.read_text()


@pytest.mark.parametrize(
    ("name", "company", "own"),
    [("agent-uber", "uber", "SDA_UBER_PASSWORD"), ("agent-lyft", "lyft", "SDA_LYFT_PASSWORD")],
)
def test_an_agent_holds_only_its_own_passwords(name, company, own):
    agent = _compose()["services"][name]
    command = _command(agent)
    assert command[command.index("--company") + 1] == company
    assert command[command.index("--mode") + 1] == "safe"
    assert _password_vars(agent) == {"SDA_SERVER_PASSWORD", own}
    assert "POSTGRES_PASSWORD" not in json.dumps(agent["environment"])
    assert "PGPASSWORD" not in agent["environment"]
    dsn = agent["environment"]["SDA_DSN"]
    parts = psycopg.conninfo.conninfo_to_dict(dsn)
    assert parts["user"] == "sda_server"
    assert "password" not in parts
    assert ":" not in dsn.split("//", 1)[1].split("@", 1)[0]
    assert agent["stdin_open"] is True


def test_no_password_is_a_literal():
    services = _compose()["services"]
    checked = 0
    for service in services.values():
        for name, value in service.get("environment", {}).items():
            if "PASSWORD" in name:
                assert re.fullmatch(r"\$\{\w+\}", str(value)), name
                checked += 1
    assert checked == 9  # db 1, setup 4, each agent 2
    for service in services.values():
        for value in service.get("environment", {}).values():
            if "@" in str(value):
                assert ":" not in str(value).split("//", 1)[1].split("@", 1)[0]


def test_env_example_matches_what_compose_reads():
    read = set(re.findall(r"\$\{(\w+)[^}]*\}", COMPOSE.read_text()))
    example = _env_file(ROOT / "env.example")
    assert len(read) >= 5
    assert read == set(example)
    passwords = [n for n in example if n.endswith("PASSWORD")]
    assert len(passwords) == 4
    assert all(example[n] == "change-me" for n in passwords)
    assert example["SDA_DB_PORT"] == "55432"


def test_env_is_ignored_and_not_tracked():
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", ".env"], cwd=ROOT, capture_output=True
    ).returncode
    assert ignored == 0
    example = subprocess.run(
        ["git", "check-ignore", "-q", "env.example"], cwd=ROOT, capture_output=True
    ).returncode
    assert example == 1
    assert "\n.env\n" in "\n" + (ROOT / ".gitignore").read_text()
    tracked = subprocess.run(
        ["git", "ls-files", ".env"], cwd=ROOT, capture_output=True, text=True, check=True
    )
    assert tracked.stdout == ""


def test_the_dockerfile():
    lines = [
        line.strip()
        for line in (ROOT / "Dockerfile").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    users = [line.split()[1] for line in lines if line.startswith("USER ")]
    assert users
    assert users[-1] not in ("root", "0")
    assert "RUN uv sync --frozen --no-dev" in lines
    assert 'ENTRYPOINT ["sda"]' in lines
    envs = [line for line in lines if line.startswith("ENV ")]
    assert envs
    assert not any("PASSWORD" in line.upper() for line in envs)


def test_every_pulled_image_is_off_docker_hub_and_pinned_by_digest():
    services = _compose()["services"]
    compose_images = [s["image"] for s in services.values() if "image" in s and "build" not in s]
    assert len(compose_images) >= 1
    froms = [
        line.split()[1]
        for line in (ROOT / "Dockerfile").read_text().splitlines()
        if line.startswith("FROM ")
    ]
    assert len(froms) >= 1
    for image in compose_images + froms:
        if image == "sda:local":
            continue
        assert image.startswith(("public.ecr.aws/", "ghcr.io/")), image
        assert re.search(r"@sha256:[0-9a-f]{64}$", image), image


def test_the_compose_job_in_the_workflow():
    flow = yaml.safe_load((ROOT / ".github" / "workflows" / "gate.yml").read_text())
    job = flow["jobs"]["compose"]
    steps = job["steps"]
    runs = [s["run"].strip() for s in steps if "run" in s]
    assert "docker compose up -d --wait db" in runs
    assert "docker compose run --rm setup" in runs
    live = next(s for s in steps if s.get("run") == "uv run pytest tests/test_compose.py")
    assert live["env"]["SDA_COMPOSE_LIVE"] == "1"
    assert any("env.example" in r and "change-me" in r and "> .env" in r for r in runs)
    used = [s["uses"] for s in steps if "uses" in s]
    assert len(used) == 2
    assert all(re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", u) for u in used), used
    checkout = next(s for s in steps if "actions/checkout" in s.get("uses", ""))
    assert checkout["with"]["fetch-depth"] == 0


def _reply(done: subprocess.CompletedProcess[str], id: int) -> dict:
    for line in done.stdout.splitlines():
        if line.startswith("{"):
            try:
                reply = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(reply, dict) and reply.get("id") == id:
                return reply
    raise AssertionError(f"no reply with id {id}: exit {done.returncode}, stderr: {done.stderr}")


def test_reply_returns_the_reply_or_says_why_not():
    tty = "the input device is not a TTY"
    failed = subprocess.CompletedProcess([], returncode=1, stdout="", stderr=tty)
    with pytest.raises(AssertionError) as caught:
        _reply(failed, 2)
    assert "1" in str(caught.value)
    assert tty in str(caught.value)
    line = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": []}})
    other = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}})
    ok = subprocess.CompletedProcess([], returncode=0, stdout=other + "\n" + line + "\n", stderr="")
    assert _reply(ok, 2) == {"jsonrpc": "2.0", "id": 2, "result": {"tools": []}}


def test_piped_compose_runs_take_no_tty():
    tree = ast.parse(Path(__file__).read_text())
    found = 0
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and ast.unparse(node.func) == "subprocess.run"):
            continue
        if not any(k.arg == "input" for k in node.keywords):
            continue
        keyed = [k.value for k in node.keywords if k.arg == "args"]
        command = node.args[0] if node.args else (keyed[0] if keyed else None)
        assert isinstance(command, ast.List), "a piped subprocess.run needs a visible list"
        head = command.elts[:3]
        assert len(head) == 3 and all(
            isinstance(e, ast.Constant) for e in head
        ), f"a piped subprocess.run has an unexpected shape: {ast.unparse(command)}"
        if [e.value for e in head if isinstance(e, ast.Constant)] != ["docker", "compose", "run"]:
            continue
        words = [e.value for e in command.elts if isinstance(e, ast.Constant)]
        found += 1
        assert "-T" in words
        for w in words:
            assert isinstance(w, str)
            assert w != "--interactive", w
            short = w.startswith("-") and not w.startswith("--")
            assert not (short and w != "-T" and ("i" in w or "t" in w)), w
    assert found >= 1


LIVE = os.environ.get("SDA_COMPOSE_LIVE") == "1"


@pytest.mark.skipif(not LIVE, reason="SDA_COMPOSE_LIVE is not 1")
def test_the_live_stack():
    assert shutil.which("docker"), "SDA_COMPOSE_LIVE=1 but docker is not installed"
    env = _env_file(ROOT / ".env")
    port = env["SDA_DB_PORT"]

    def connect(password: str) -> psycopg.Connection:
        return psycopg.connect(
            host="127.0.0.1",
            port=int(port),
            dbname="postgres",
            user="sda_uber",
            password=password,
            connect_timeout=10,
        )

    with connect(env["SDA_UBER_PASSWORD"]) as conn:
        rows = conn.execute("SELECT DISTINCT hvfhs_license_num FROM tlc.trips").fetchall()
        assert rows == [("HV0003",)]
    with pytest.raises(psycopg.OperationalError):
        connect("wrong-" + env["SDA_UBER_PASSWORD"])

    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"},
        },
    }
    listed = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    stdin = "\n".join(
        [
            json.dumps(init),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps(listed),
        ]
    )
    done = subprocess.run(
        ["docker", "compose", "run", "--rm", "-T", "agent-uber"],
        cwd=ROOT,
        input=stdin + "\n",
        capture_output=True,
        text=True,
        timeout=300,
    )
    tools = _reply(done, 2)["result"]["tools"]
    assert {t["name"] for t in tools} == {"list_metrics", "query_metric", "run_sql", "readiness"}
