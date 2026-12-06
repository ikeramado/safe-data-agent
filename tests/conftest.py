"""A real Postgres for the tests, with no network."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import fakesnow
import psycopg
import pytest
import snowflake.connector

from safe_data_agent import load, warehouse
from safe_data_agent import pg as pglocal


@pytest.fixture(scope="session")
def pg_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[pglocal.Server]:
    """One Postgres for the whole session, stopped at the end."""
    server = pglocal.start(tmp_path_factory.mktemp("pg") / "data")
    try:
        yield server
    finally:
        pglocal.stop(server)


@pytest.fixture
def pg(pg_server: pglocal.Server) -> Iterator[psycopg.Connection]:
    """A fresh database per test, dropped afterwards; yields a superuser connection to it."""
    name = f"t_{pglocal.free_port()}"
    with psycopg.connect(pg_server.uri, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        with psycopg.connect(pg_server.uri_for(name), autocommit=True) as conn:
            yield conn
    finally:
        with psycopg.connect(pg_server.uri, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _no_policy_on_fakesnow(monkeypatch: pytest.MonkeyPatch) -> None:
    """fakesnow cannot parse SHOW ROW ACCESS POLICIES: no policy exists there.

    test_sf_security.py puts `warehouse.policy_exists` back and check the statements as text."""
    monkeypatch.setattr(warehouse, "policy_exists", lambda conn: False)


@pytest.fixture
def sf() -> Iterator[Any]:
    """A fresh fakesnow database (a Snowflake emulator, no network) with a connection to it."""
    with fakesnow.patch():
        conn = snowflake.connector.connect(database="SDA", schema="TLC")
        try:
            yield conn
        finally:
            conn.close()


@pytest.fixture
def tlc_db(pg: psycopg.Connection) -> Iterator[psycopg.Connection]:
    """A fresh database with the fixture slice loaded into schema tlc; a superuser connection."""
    load.load(
        pg,
        FIXTURES / "fhvhv_2026-07_sample.parquet",
        FIXTURES / "taxi_zone_lookup.csv",
        FIXTURES / "SOURCES.json",
    )
    yield pg
