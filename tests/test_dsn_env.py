"""The DSN comes from SDA_DSN when --dsn is left out, and a password never rides on --dsn."""

import argparse
from typing import Any

import psycopg
import pytest

from safe_data_agent import cli, guard, security
from safe_data_agent import pg as pglocal


def _subcommands() -> dict[str, argparse.ArgumentParser]:
    parser = cli._parser()
    top = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return {
        name: sp
        for name, sp in top.choices.items()
        if any("--dsn" in a.option_strings for a in sp._actions)
    }


# the other required arguments of each subcommand
OTHERS: dict[str, list[str]] = {
    "load": ["--trips", "t", "--zones", "z", "--manifest", "m"],
    "readiness": [],
    "control": [],
    "optimize": [],
    "passwords": [],
    "pending": [],
    "approve": ["abc", "--by", "x"],
    "run-approved": ["abc"],
    "snapshots": [],
    "restore": ["1"],
    "stop": ["--by", "x", "--reason", "r"],
    "start": ["--by", "x"],
    "log": [],
    "limits": [],
    "serve": ["--mode", "safe", "--company", "uber"],
    "reconcile": ["--warehouse", "snowflake"],
}


def test_dsn_is_optional_on_every_subcommand() -> None:
    subs = _subcommands()
    assert len(subs) == 16
    assert set(subs) == set(OTHERS)
    for name, sp in subs.items():
        assert sp.parse_args(OTHERS[name]).dsn is None, name


def test_sda_dsn_stands_in_for_dsn(
    pg_server: pglocal.Server,
    tlc_db: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    security.apply(tlc_db)
    guard.install(tlc_db)
    dsn = pg_server.uri_for(tlc_db.info.dbname)
    for command in (["pending"], ["log"]):
        monkeypatch.delenv("SDA_DSN", raising=False)
        assert cli.main([*command, "--dsn", dsn]) == 0
        with_flag = capsys.readouterr().out
        monkeypatch.setenv("SDA_DSN", dsn)
        assert cli.main(command) == 0
        assert capsys.readouterr().out == with_flag


def test_no_dsn_anywhere_exits_2_before_connecting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: calls.append(a))
    monkeypatch.delenv("SDA_DSN", raising=False)
    assert cli.main(["pending"]) == 2
    assert "no DSN: pass --dsn or set SDA_DSN" in capsys.readouterr().err
    monkeypatch.setenv("SDA_DSN", "")
    assert cli.main(["pending"]) == 2
    assert calls == []


FAKE = "fake-test-password"


@pytest.mark.parametrize(
    "dsn",
    [
        f"postgresql://u:{FAKE}@127.0.0.1:1/db",
        f"host=127.0.0.1 user=u password={FAKE} dbname=db",
        f"postgresql://u:{FAKE}@127.0.0.1:notaport/db",  # malformed: the parse error may echo it
        f"host=127.0.0.1 password={FAKE} oops",  # malformed
    ],
)
def test_password_in_dsn_flag_is_refused(
    dsn: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: calls.append(a))
    monkeypatch.delenv("SDA_DSN", raising=False)
    assert cli.main(["pending", "--dsn", dsn]) == 2
    out = capsys.readouterr()
    assert "SDA_DSN" in out.err and "PGPASSWORD" in out.err and ".pgpass" in out.err
    assert FAKE not in out.err + out.out
    assert calls == []

    class Stop(Exception):
        pass

    def reached(*args: Any, **kwargs: Any) -> None:
        calls.append(args)
        raise Stop

    monkeypatch.setattr(psycopg, "connect", reached)
    monkeypatch.setenv("SDA_DSN", dsn)
    with pytest.raises(Stop):
        cli.main(["pending"])
    assert len(calls) == 1


def test_empty_dsn_flag_counts_as_absent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[Any] = []

    class Stop(Exception):
        pass

    def reached(*args: Any, **kwargs: Any) -> None:
        calls.append(args)
        raise Stop

    monkeypatch.setattr(psycopg, "connect", reached)
    monkeypatch.delenv("SDA_DSN", raising=False)
    assert cli.main(["pending", "--dsn", ""]) == 2
    assert "no DSN: pass --dsn or set SDA_DSN" in capsys.readouterr().err
    assert calls == []
    monkeypatch.setenv("SDA_DSN", "host=127.0.0.1 dbname=env")
    with pytest.raises(Stop):
        cli.main(["pending", "--dsn", ""])
    assert calls == [("host=127.0.0.1 dbname=env",)]
