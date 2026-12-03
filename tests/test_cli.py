"""The `sda` command driven through cli.main, with its effects checked in the database."""

from pathlib import Path

import psycopg
import pytest

from safe_data_agent import cli, guard, security
from safe_data_agent import pg as pglocal

FIXTURES = Path(__file__).parent / "fixtures"


def _count(conn: psycopg.Connection, where: str = "true") -> int:
    row = conn.execute(f"SELECT count(*) FROM tlc.trips WHERE {where}").fetchone()  # type: ignore[call-overload]
    assert row is not None
    return row[0]


def test_cli_workflow(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = tmp_path / "data"
    assert cli.main(["db", "start", "--data", str(data)]) == 0
    dsn = capsys.readouterr().out.strip()
    try:
        assert dsn.startswith("postgresql://postgres@127.0.0.1:")
        load_args = [
            "load",
            "--dsn", dsn,
            "--trips", str(FIXTURES / "fhvhv_2026-07_sample.parquet"),
            "--zones", str(FIXTURES / "taxi_zone_lookup.csv"),
            "--manifest", str(FIXTURES / "SOURCES.json"),
        ]  # fmt: skip
        assert cli.main(load_args) == 0
        with psycopg.connect(dsn, autocommit=True) as conn:
            total = _count(conn)
            assert conn.execute("SELECT count(*) FROM tlc.company_roles").fetchone() == (2,)
            assert conn.execute("SELECT to_regclass('sda.snapshots')").fetchone() != (None,)
            statement = "DELETE FROM tlc.trips WHERE hvfhs_license_num = 'HV0005'"
            sha = guard.submit(conn, conn, statement)["sha256"]
            gone = total - _count(conn, "hvfhs_license_num = 'HV0005'")
            assert gone < total

            capsys.readouterr()
            assert cli.main(["pending", "--dsn", dsn]) == 0
            assert sha in capsys.readouterr().out

            assert cli.main(["run-approved", sha, "--dsn", dsn]) == 1  # not approved yet
            assert _count(conn) == total
            assert cli.main(["approve", sha, "--dsn", dsn, "--by", "alice"]) == 0
            row = conn.execute(
                "SELECT approved_by FROM sda.approvals WHERE sha256 = %s", (sha,)
            ).fetchone()
            assert row == ("alice",)

            assert cli.main(["run-approved", sha, "--dsn", dsn]) == 0
            assert _count(conn) == gone

            capsys.readouterr()
            assert cli.main(["snapshots", "--dsn", dsn]) == 0
            assert "tlc.trips" in capsys.readouterr().out
            snap = conn.execute("SELECT id FROM sda.snapshots ORDER BY id").fetchone()
            assert snap is not None
            assert cli.main(["restore", str(snap[0]), "--dsn", dsn]) == 0
            assert _count(conn) == total
    finally:
        assert cli.main(["db", "stop", "--data", str(data)]) == 0
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(dsn, connect_timeout=2)


def test_approve_unknown_hash_fails_and_changes_nothing(
    pg_server: pglocal.Server, tlc_db: psycopg.Connection
) -> None:
    security.apply(tlc_db)
    guard.install(tlc_db)
    dsn = pg_server.uri_for(tlc_db.info.dbname)
    assert cli.main(["approve", "0" * 64, "--dsn", dsn, "--by", "alice"]) == 1
    assert tlc_db.execute("SELECT count(*) FROM sda.approvals").fetchone() == (0,)


def test_serve_unknown_company_names_valid_ones(capsys: pytest.CaptureFixture[str]) -> None:
    code = cli.main(["serve", "--mode", "safe", "--company", "nobody", "--dsn", "x"])
    assert code != 0
    err = capsys.readouterr().err
    assert "uber" in err and "lyft" in err
