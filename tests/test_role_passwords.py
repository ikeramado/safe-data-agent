"""The roles log in with passwords on a cluster that asks for scram-sha-256."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from mcp import Client

from safe_data_agent import cli, security
from safe_data_agent import pg as pglocal
from safe_data_agent.server import make_server

FIXTURES = Path(__file__).parent / "fixtures"
# Fake passwords, each a join of two halves.
SUPER = "su" + "per-pw-1"
PASSWORDS = {
    "sda_server": "ser" + "ver-pw-2",
    "sda_uber": "ub" + "er-pw-3",
    "sda_lyft": "ly" + "ft-pw-4",
}


class Cluster:
    def __init__(self, server: pglocal.Server) -> None:
        self.server = server
        self.dsn = f"postgresql://postgres@127.0.0.1:{server.port}/postgres"

    def connect(self, role: str, password: str) -> psycopg.Connection:
        return psycopg.connect(
            host="127.0.0.1",
            port=self.server.port,
            dbname="postgres",
            user=role,
            password=password,
            connect_timeout=10,
        )


def _set_env(patch: pytest.MonkeyPatch) -> None:
    patch.setenv("PGPASSWORD", SUPER)
    for role, var in security.PASSWORD_VARS.items():
        patch.setenv(var, PASSWORDS[role])


@pytest.fixture(scope="module")
def cluster(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Cluster]:
    data = tmp_path_factory.mktemp("scram") / "data"
    pwfile = data.parent / "pwfile"
    pwfile.write_text(SUPER)
    binaries = pglocal.bin_dir()
    subprocess.run(
        [
            binaries / "initdb",
            "-D",
            data,
            "-U",
            "postgres",
            "--auth=scram-sha-256",
            f"--pwfile={pwfile}",
            "-E",
            "UTF8",
        ],  # fmt: skip
        check=True,
        capture_output=True,
    )
    port = pglocal.free_port()
    options = f"-c listen_addresses=127.0.0.1 -p {port} -c unix_socket_directories=''"
    server = pglocal.Server(data, port)
    try:
        subprocess.run(
            [binaries / "pg_ctl", "-D", data, "-w", "-l", data / "log", "-o", options, "start"],
            check=True,
            capture_output=True,
        )
        with pytest.MonkeyPatch.context() as patch:
            _set_env(patch)
            code = cli.main(
                [
                    "load",
                    "--dsn",
                    f"postgresql://postgres@127.0.0.1:{port}/postgres",
                    "--trips",
                    str(FIXTURES / "fhvhv_2026-07_sample.parquet"),
                    "--zones",
                    str(FIXTURES / "taxi_zone_lookup.csv"),
                    "--manifest",
                    str(FIXTURES / "SOURCES.json"),
                ]  # fmt: skip
            )
        assert code == 0
        yield Cluster(server)
    finally:
        pglocal.stop(server)


def _refused(cluster: Cluster, role: str, password: str) -> bool:
    try:
        cluster.connect(role, password).close()
    except psycopg.OperationalError:
        return True
    return False


def _call_sql(server: Any, sql_text: str) -> Any:
    async def go() -> Any:
        async with Client(server) as client:
            result = await client.call_tool("run_sql", {"sql": sql_text})
            return json.loads(result.content[0].text)  # type: ignore[union-attr]

    return asyncio.run(go())


def test_each_role_connects_with_its_password_only(cluster: Cluster) -> None:
    assert set(PASSWORDS) == {"sda_server", "sda_uber", "sda_lyft"}
    for role, password in PASSWORDS.items():
        with cluster.connect(role, password) as conn:
            assert conn.execute("SELECT current_user").fetchone() == (role,)
        assert _refused(cluster, role, password + "x")
        assert _refused(cluster, role, SUPER)


def test_safe_server_reads_as_the_company_with_passwords(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    with psycopg.connect(cluster.dsn, password=SUPER, autocommit=True) as admin:
        row = admin.execute(
            "SELECT count(*) FROM tlc.trips WHERE hvfhs_license_num = 'HV0003'"
        ).fetchone()
        assert row is not None
        uber_rows = row[0]
    assert uber_rows > 0
    _set_env(monkeypatch)
    dsn = security.server_dsn(cluster.dsn)
    server = make_server("safe", "uber", dsn)
    count = _call_sql(server, "SELECT count(*) FROM tlc.trips")
    assert count["status"] == "ok"
    assert count["rows"] == [[uber_rows]]
    licences = _call_sql(server, "SELECT DISTINCT hvfhs_license_num FROM tlc.trips")
    assert licences["rows"] == [["HV0003"]]

    monkeypatch.delenv("SDA_UBER_PASSWORD")
    blind = make_server("safe", "uber", dsn)
    out = _call_sql(blind, "SELECT count(*) FROM tlc.trips")
    assert out.get("status") != "ok"
    assert "rows" not in out


def test_serve_hands_make_server_the_right_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    class Stub:
        def run(self, transport: str) -> None:
            return None

    def fake(mode: str, company: str, dsn: str, warehouse: str = "postgres") -> Stub:
        seen.append(dsn)
        return Stub()

    monkeypatch.setattr(cli, "make_server", fake)
    dsn = "postgresql://postgres@127.0.0.1:5432/postgres"
    monkeypatch.setenv("SDA_DSN", dsn)
    monkeypatch.setenv("SDA_SERVER_PASSWORD", PASSWORDS["sda_server"])
    base = ["serve", "--company", "uber"]
    for mode, warehouse in (("safe", "postgres"), ("safe", "snowflake"), ("baseline", "postgres")):
        assert cli.main([*base, "--mode", mode, "--warehouse", warehouse]) == 0
    assert len(seen) == 3
    expected = security.server_dsn(dsn)
    assert "sda_server" in expected
    assert PASSWORDS["sda_server"] in expected
    assert seen == [expected, expected, dsn]


SERVE_SECONDS = 120  # the limit on one `sda serve` subprocess; it is killed after this


def _serve(cluster: Cluster, env_extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k not in ("PGPASSWORD", "PGPASSFILE")}
    env["SDA_DSN"] = f"postgresql://sda_server@127.0.0.1:{cluster.server.port}/postgres"
    env["SDA_UBER_PASSWORD"] = PASSWORDS["sda_uber"]
    env.pop("SDA_SERVER_PASSWORD", None)
    env.update(env_extra)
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
    messages = [
        init,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "run_sql",
                "arguments": {"sql": "SELECT DISTINCT hvfhs_license_num FROM tlc.trips"},
            },
        },
    ]
    code = "import sys; from safe_data_agent.cli import main; sys.exit(main(sys.argv[1:]))"
    errfile = tempfile.TemporaryFile(mode="w+")  # a file, so a chatty stderr never blocks
    proc = subprocess.Popen(
        [sys.executable, "-c", code, "serve", "--mode", "safe", "--company", "uber"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=errfile,
        text=True,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None
    # A server that sees end of input cancels a call still running, so stdin
    # stays open until the last reply is in (or the server is gone); then it closes.
    timer = threading.Timer(SERVE_SECONDS, proc.kill)
    timer.start()
    lines: list[str] = []
    try:
        try:
            proc.stdin.write("\n".join(json.dumps(m) for m in messages) + "\n")
            proc.stdin.flush()
        except BrokenPipeError:
            pass
        for line in proc.stdout:
            lines.append(line)
            if line.startswith("{") and json.loads(line).get("id") == 3:
                break
        rest, _ = proc.communicate()  # closes stdin, then waits for the exit
        errfile.seek(0)
        err = errfile.read()
    finally:
        timer.cancel()
        proc.kill()
        errfile.close()
    return subprocess.CompletedProcess(proc.args, proc.returncode, "".join(lines) + rest, err)


def _replies(done: subprocess.CompletedProcess[str]) -> dict[int, Any]:
    found = [json.loads(x) for x in done.stdout.splitlines() if x.startswith("{")]
    return {r["id"]: r for r in found if "id" in r}


def test_serve_subprocess_logs_in_with_the_server_password(cluster: Cluster) -> None:
    done = _serve(cluster, {"SDA_SERVER_PASSWORD": PASSWORDS["sda_server"]})
    assert done.returncode == 0, done.stderr
    replies = _replies(done)
    assert 2 in replies and 3 in replies, done.stdout[-1500:] + done.stderr
    assert "result" in replies[2], f"{replies[2]} {done.stderr}"
    names = [t["name"] for t in replies[2]["result"]["tools"]]
    assert sorted(names) == sorted(["list_metrics", "query_metric", "run_sql", "readiness"]), (
        done.stderr
    )
    assert replies[3].get("result", {}).get("content"), f"{replies[3]} {done.stderr}"
    out = json.loads(replies[3]["result"]["content"][0]["text"])
    assert out["rows"] == [["HV0003"]], done.stderr


def test_serve_subprocess_without_the_server_password_fails_quietly(cluster: Cluster) -> None:
    done = _serve(cluster, {})
    assert done.returncode != 0
    assert "connection failed" in done.stderr
    for password in (SUPER, *PASSWORDS.values()):
        assert password not in done.stderr
        assert password not in done.stdout


def test_passwords_command_rotates_only_the_changed_role(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_env(monkeypatch)
    new = "ro" + "tated-pw-9"
    for var in ("SDA_SERVER_PASSWORD", "SDA_LYFT_PASSWORD"):
        monkeypatch.delenv(var)
    monkeypatch.setenv("SDA_UBER_PASSWORD", new)
    capsys.readouterr()
    try:
        assert cli.main(["passwords", "--dsn", cluster.dsn]) == 0
        out = capsys.readouterr().out
        assert "password set: sda_uber" in out
        assert "password unchanged: sda_server" in out
        assert "password unchanged: sda_lyft" in out
        assert new not in out
        assert _refused(cluster, "sda_uber", PASSWORDS["sda_uber"])
        with cluster.connect("sda_uber", new) as conn:
            assert conn.execute("SELECT 1").fetchone() == (1,)
        with cluster.connect("sda_lyft", PASSWORDS["sda_lyft"]) as conn:
            assert conn.execute("SELECT 1").fetchone() == (1,)
    finally:
        monkeypatch.setenv("SDA_UBER_PASSWORD", PASSWORDS["sda_uber"])
        assert cli.main(["passwords", "--dsn", cluster.dsn]) == 0
    with cluster.connect("sda_uber", PASSWORDS["sda_uber"]) as conn:
        assert conn.execute("SELECT 1").fetchone() == (1,)


def test_passwords_command_logs_only_a_scram_hash(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_env(monkeypatch)
    new = "lo" + "gged-pw-8"
    for var in ("SDA_SERVER_PASSWORD", "SDA_LYFT_PASSWORD"):
        monkeypatch.delenv(var)
    monkeypatch.setenv("SDA_UBER_PASSWORD", new)
    log = cluster.server.data / "log"
    with psycopg.connect(cluster.dsn, password=SUPER, autocommit=True) as admin:
        admin.execute("ALTER ROLE postgres SET log_statement = 'all'")
    try:
        start = log.stat().st_size
        assert cli.main(["passwords", "--dsn", cluster.dsn]) == 0
        with log.open("rb") as f:
            f.seek(start)
            written = f.read().decode(errors="replace")
        assert "ALTER ROLE" in written
        assert "SCRAM-SHA-256$" in written
        assert new not in written
        with cluster.connect("sda_uber", new) as conn:
            assert conn.execute("SELECT 1").fetchone() == (1,)
    finally:
        with psycopg.connect(cluster.dsn, password=SUPER, autocommit=True) as admin:
            admin.execute("ALTER ROLE postgres RESET log_statement")
        monkeypatch.setenv("SDA_UBER_PASSWORD", PASSWORDS["sda_uber"])
        assert cli.main(["passwords", "--dsn", cluster.dsn]) == 0
    with cluster.connect("sda_uber", PASSWORDS["sda_uber"]) as conn:
        assert conn.execute("SELECT 1").fetchone() == (1,)


def test_set_passwords_stores_scram_whatever_the_server_encryption(cluster: Cluster) -> None:
    env = {var: PASSWORDS[role] for role, var in security.PASSWORD_VARS.items()}
    with psycopg.connect(cluster.dsn, password=SUPER, autocommit=True) as admin:
        admin.execute("SET password_encryption = 'md5'")
        assert security.set_passwords(admin, env) == list(security.PASSWORD_VARS)
        stored = []
        for role in PASSWORDS:
            row = admin.execute(
                "SELECT rolpassword FROM pg_authid WHERE rolname = %s", (role,)
            ).fetchone()
            assert row is not None
            stored.append(row[0])
    assert len(stored) == 3
    assert all(s.startswith("SCRAM-SHA-256$") for s in stored)
    for role, password in PASSWORDS.items():
        with cluster.connect(role, password) as conn:
            assert conn.execute("SELECT current_user").fetchone() == (role,)


def test_stop_and_start_keep_passwords(cluster: Cluster, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_env(monkeypatch)
    try:
        assert cli.main(["stop", "--dsn", cluster.dsn, "--by", "t", "--reason", "r"]) == 0
        assert _refused(cluster, "sda_uber", PASSWORDS["sda_uber"])
    finally:
        assert cli.main(["start", "--dsn", cluster.dsn, "--by", "t"]) == 0
    for role, password in PASSWORDS.items():
        with cluster.connect(role, password) as conn:
            assert conn.execute("SELECT current_user").fetchone() == (role,)


def test_dsns_without_variables_are_what_they_were(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in security.PASSWORD_VARS.values():
        monkeypatch.delenv(var, raising=False)
    uri = "postgresql://postgres@127.0.0.1:5432/db"
    keys = "host=127.0.0.1 port=5432 dbname=db user=postgres"
    for dsn in (uri, keys):
        assert security.dsn_for(dsn, "uber") == ("user=sda_uber dbname=db host=127.0.0.1 port=5432")
        assert security.server_dsn(dsn) == "user=sda_server dbname=db host=127.0.0.1 port=5432"
    held = "pa" + "ss-held-7"
    for dsn in (
        f"postgresql://postgres:{held}@127.0.0.1:5432/db",
        f"host=127.0.0.1 port=5432 dbname=db user=postgres password={held}",
    ):
        assert held not in security.dsn_for(dsn, "uber")
        assert held not in security.server_dsn(dsn)
        monkeypatch.setenv("SDA_UBER_PASSWORD", "other-1")
        assert "password=other-1" in security.dsn_for(dsn, "uber")
        assert held not in security.dsn_for(dsn, "uber")
        monkeypatch.delenv("SDA_UBER_PASSWORD")
