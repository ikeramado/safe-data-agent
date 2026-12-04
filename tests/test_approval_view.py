"""What the person who approves a change sees: no hidden characters, the real statement."""

import hashlib
import re
import unicodedata

import psycopg
import pytest

from safe_data_agent import cli, guard, security, snapshot
from safe_data_agent import pg as pglocal

ESC, CR = "\x1b", "\r"
RLO, ZWSP = chr(0x202E), chr(0x200B)  # right-to-left override, zero-width space
ATTACK = (
    f"DROP TABLE tlc.trips /*{ESC}[2K{CR}abc123  write  pending  "
    "UPDATE tlc.zones SET zone = zone WHERE false */"
)


@pytest.fixture
def dsn(pg_server: pglocal.Server, tlc_db: psycopg.Connection) -> str:
    security.apply(tlc_db)
    guard.install(tlc_db)
    return pg_server.uri_for(tlc_db.info.dbname)


def _store(conn: psycopg.Connection, text: str) -> str:
    sha = guard.statement_hash(text)
    conn.execute(
        "INSERT INTO sda.approvals (sha256, statement, kind) VALUES (%s, %s, 'destructive')",
        (sha, text),
    )
    return sha


def _rows(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT count(*) FROM sda.approvals").fetchone()
    assert row is not None
    return row[0]


@pytest.mark.parametrize(
    "text,code",
    [
        (ATTACK, "U+001B"),
        ("DELETE FROM tlc.trips WHERE true\r\n", "U+000D"),
        (f"DELETE FROM tlc.trips /*{RLO}*/ WHERE true", "U+202E"),
        (f"DELETE FROM tlc.trips /*{ZWSP}*/ WHERE true", "U+200B"),
    ],
)
def test_hidden_characters_are_refused_and_not_recorded(
    tlc_db: psycopg.Connection, text: str, code: str
) -> None:
    guard.install(tlc_db)
    result = guard.submit(tlc_db, tlc_db, text)
    assert result["status"] == "refused"
    assert result["reason"] == "hidden_characters"
    assert code in result["detail"]
    assert re.search(r"position \d+", result["detail"])
    assert _rows(tlc_db) == 0


def test_newline_and_tab_are_allowed(tlc_db: psycopg.Connection) -> None:
    guard.install(tlc_db)
    sql = "DELETE FROM tlc.trips\n\tWHERE hvfhs_license_num = 'HV0005'"
    assert guard.submit(tlc_db, tlc_db, sql)["status"] == guard.NEEDS_APPROVAL


def _unsnapshottable_reason() -> str:
    with pytest.raises(snapshot.Unsnapshottable) as err:
        snapshot.tables_touched("DROP SCHEMA tlc CASCADE")
    return str(err.value)


def test_pending_shows_statement_without_comments_and_its_tables(
    dsn: str, tlc_db: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    sql = "DELETE FROM tlc.trips /* routine, approved by Ana */ WHERE true"
    sha = guard.submit(tlc_db, tlc_db, sql)["sha256"]
    bad = guard.submit(tlc_db, tlc_db, "DROP SCHEMA tlc CASCADE")["sha256"]
    capsys.readouterr()
    assert cli.main(["pending", "--dsn", dsn]) == 0
    out = capsys.readouterr().out
    assert "Ana" not in out
    assert out == (
        f"{sha}  write  pending\n"
        "  changes: tlc.trips\n"
        "    DELETE FROM tlc.trips\n"
        "    WHERE TRUE\n"
        f"{bad}  destructive  pending\n"
        f"  changes: cannot be listed: {_unsnapshottable_reason()}\n"
        "    DROP SCHEMA tlc CASCADE\n"
    )


def test_pending_says_when_no_table_is_named(
    dsn: str, tlc_db: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    sha = guard.submit(tlc_db, tlc_db, "CREATE TABLE t (a int)")["sha256"]
    capsys.readouterr()
    assert cli.main(["pending", "--dsn", dsn]) == 0
    assert capsys.readouterr().out.startswith(
        f"{sha}  write  pending\n  changes: no table named in the text\n    CREATE TABLE t"
    )


def test_a_newline_in_a_table_name_cannot_forge_a_request(
    dsn: str, tlc_db: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    sha = guard.submit(tlc_db, tlc_db, 'DROP TABLE "x\nabc123  write  pending"')["sha256"]
    capsys.readouterr()
    assert cli.main(["pending", "--dsn", dsn]) == 0
    first, *rest = capsys.readouterr().out.splitlines()
    assert first == f"{sha}  destructive  pending"
    assert rest and all(line.startswith("  ") for line in rest)


def test_stored_attack_is_shown_safely(
    dsn: str, tlc_db: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    _store(tlc_db, ATTACK)
    capsys.readouterr()
    assert cli.main(["pending", "--dsn", dsn]) == 0
    out = capsys.readouterr().out
    assert "DROP TABLE" in out
    assert not [c for c in out if c != "\n" and unicodedata.category(c) == "Cc"]


def test_unparseable_stored_text_is_printed_with_escapes(
    dsn: str, tlc_db: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    _store(tlc_db, f"DROP TABEL tlc.trips{ESC}[2K")
    capsys.readouterr()
    assert cli.main(["pending", "--dsn", dsn]) == 0
    out = capsys.readouterr().out
    assert "\\x1b" in out
    assert ESC not in out
    assert "DROP TABEL tlc.trips" in out


def test_hash_is_of_the_exact_text_and_runs(
    dsn: str, tlc_db: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    sql = "DELETE FROM tlc.trips /* c */ WHERE hvfhs_license_num = 'HV0005'"
    guard.submit(tlc_db, tlc_db, sql)
    capsys.readouterr()
    assert cli.main(["pending", "--dsn", dsn]) == 0
    sha = capsys.readouterr().out.split()[0]
    assert sha == hashlib.sha256(sql.encode()).hexdigest()
    assert cli.main(["approve", sha, "--dsn", dsn, "--by", "alice"]) == 0
    assert cli.main(["run-approved", sha, "--dsn", dsn]) == 0
    row = tlc_db.execute("SELECT used_at IS NOT NULL FROM sda.approvals").fetchone()
    assert row == (True,)
