"""Reads that measure the rest of the table: each is refused for an analyst."""

import psycopg
import pytest

from safe_data_agent import guard, security

ATTACKS = [
    "select reltuples from pg_class where relname='trips'",
    "select n_live_tup from pg_stat_all_tables where relname='trips'",
    "select pg_stat_get_live_tuples('tlc.trips'::regclass)",
    "select pg_table_size('tlc.trips')",
    "select max(ctid::text) from tlc.trips",
    "select (with pg_class as (select 1) select count(*) from pg_class), "
    "(select reltuples from pg_class where relname='trips')",
    "explain select * from tlc.trips",
    "select ('tlc.trips'::regclass).pg_table_size",
    "select ('tlc.trips'::regclass::oid).pg_stat_get_live_tuples",
    "select g.pg_stat_get_live_tuples from generate_series(16384, 17000) g",
    "select (g).pg_stat_get_live_tuples from generate_series(16384, 17000) g",
    "select (select t).pg_table_size from (select 'tlc.trips'::regclass) t",
    "select count(*) from tlc.trips tablesample system (50) repeatable (1)",
    "select sha256('x'::bytea)",
    "select ('x'::bytea).sha256",
]


@pytest.fixture
def guarded(tlc_db: psycopg.Connection) -> psycopg.Connection:
    security.apply(tlc_db)
    guard.install(tlc_db)
    return tlc_db


def _uber(conn: psycopg.Connection) -> psycopg.Connection:
    i = conn.info
    dsn = f"postgresql://postgres@{i.host}:{i.port}/{i.dbname}"
    return psycopg.connect(security.dsn_for(dsn, "uber"), autocommit=True)


@pytest.mark.parametrize("sql", ATTACKS)
def test_size_probe_is_refused(guarded: psycopg.Connection, sql: str) -> None:
    with _uber(guarded) as uber:
        out = guard.submit(uber, guarded, sql)
    assert out["status"] == "refused"
    assert out["reason"] == "not_readable"


def test_sources_row_count_is_refused_by_the_database(guarded: psycopg.Connection) -> None:
    with _uber(guarded) as uber:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            guard.submit(uber, guarded, "select max(row_count) from tlc.sources")
