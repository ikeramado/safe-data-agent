"""A readiness score for putting an agent on this database, read from Postgres's catalog.

Four items, each 0-100 (the descriptions item is scored once for tables and once for columns, so
a run has five scores), the total their mean. The rubric was first
written for BigQuery and is rewritten here for Postgres. `score` only reads; it changes nothing.
"""

import re
from dataclasses import dataclass

import psycopg

SCHEMA = "tlc"
READER = "sda_reader"
AGENT_ROLES = ("sda_reader", "sda_uber", "sda_lyft")
COMPANY_COLUMN = "hvfhs_license_num"
SENSITIVE_PATTERN = (
    r"(?i)(^|_)(name|first_name|last_name|email|phone|ssn|address|birth|dob|rider|"
    r"driver_name|plate)($|_)"
)
# Columns the pattern matches by name that hold no personal data: a database role's name and a
# company's licence name. Matched as "table.column"; the pattern itself is not changed.
NOT_PERSONAL = ("company_roles.role_name", "sources.licence_name")
PG_DOCS = "https://www.postgresql.org/docs/current/"

_TABLES = "c.relkind IN ('r', 'p') AND n.nspname = 'tlc'"
_COLUMNS = "a.attnum > 0 AND NOT a.attisdropped"

QUERIES = {
    "table_descriptions": (
        "SELECT count(*) AS total, count(d.description) FILTER (WHERE d.description <> '') "
        "AS described FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"LEFT JOIN pg_description d ON d.objoid = c.oid AND d.objsubid = 0 WHERE {_TABLES}"
    ),
    "column_descriptions": (
        "SELECT count(*) AS total, count(d.description) FILTER (WHERE d.description <> '') "
        "AS described FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_attribute a ON a.attrelid = c.oid "
        "LEFT JOIN pg_description d ON d.objoid = c.oid AND d.objsubid = a.attnum "
        f"WHERE {_TABLES} AND {_COLUMNS}"
    ),
    "no_sensitive_columns": (
        "SELECT c.relname || '.' || a.attname FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_attribute a ON a.attrelid = c.oid "
        f"WHERE {_TABLES} AND {_COLUMNS} AND a.attname ~ %(pattern)s "
        "AND NOT (c.relname || '.' || a.attname) = ANY(%(skip)s) "
        "AND has_column_privilege('sda_reader', c.oid, a.attnum, 'SELECT') ORDER BY 1"
    ),
    "rls_on_company_tables": (
        "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"WHERE {_TABLES} AND EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid "
        f"AND a.attname = 'hvfhs_license_num' AND {_COLUMNS}) ORDER BY 1"
    ),
    "agent_cannot_write": (
        "SELECT r.rolname || ' ' || p.priv || ' ' || c.relname FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "CROSS JOIN pg_roles r CROSS JOIN (VALUES ('INSERT'), ('UPDATE'), ('DELETE'), "
        "('TRUNCATE')) p(priv) WHERE n.nspname = 'tlc' AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
        "AND r.rolname IN ('sda_reader', 'sda_uber', 'sda_lyft') "
        "AND (has_table_privilege(r.oid, c.oid, p.priv) OR (p.priv IN ('INSERT', 'UPDATE') "
        "AND has_any_column_privilege(r.oid, c.oid, p.priv))) "
        "UNION ALL SELECT r.rolname || ' OWNER ' || c.relname FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_roles r ON r.oid = c.relowner "
        "WHERE n.nspname = 'tlc' AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S') "
        "AND r.rolname IN ('sda_reader', 'sda_uber', 'sda_lyft') ORDER BY 1"
    ),
}

SOURCES = {
    "table_descriptions": PG_DOCS + "sql-comment.html",
    "column_descriptions": PG_DOCS + "sql-comment.html",
    "no_sensitive_columns": PG_DOCS + "functions-info.html (has_column_privilege)",
    "rls_on_company_tables": PG_DOCS + "ddl-rowsecurity.html",
    "agent_cannot_write": PG_DOCS + "functions-info.html (has_table_privilege)",
}

ITEMS = tuple(QUERIES)


@dataclass(frozen=True)
class Result:
    name: str
    score: float  # 0-100
    source: str
    query: str
    reason: str


def _share(done: int, total: int) -> float:
    return round(100 * done / total, 1)


def _result(name: str, score: float, reason: str) -> Result:
    return Result(name, score, SOURCES[name], QUERIES[name], reason)


def _count(conn: psycopg.Connection, name: str, what: str) -> Result:
    row = conn.execute(QUERIES[name]).fetchone()
    count, described = row if row else (0, 0)
    if count == 0:
        return _result(name, 0.0, f"no {what} found in schema {SCHEMA}")
    return _result(name, _share(described, count), f"{described} of {count} {what} described")


def _sensitive(conn: psycopg.Connection) -> Result:
    name = "no_sensitive_columns"
    if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (READER,)).fetchone():
        return _result(name, 0.0, f"role {READER} does not exist")
    params = {"pattern": SENSITIVE_PATTERN, "skip": list(NOT_PERSONAL)}
    exposed = [r[0] for r in conn.execute(QUERIES[name], params)]
    if exposed:
        return _result(name, 0.0, f"{READER} can read personal-data columns: {', '.join(exposed)}")
    return _result(name, 100.0, f"{READER} reads no column matching the personal-data pattern")


def _rls(conn: psycopg.Connection) -> Result:
    name = "rls_on_company_tables"
    rows = conn.execute(QUERIES[name]).fetchall()
    if not rows:
        return _result(name, 0.0, f"no table in schema {SCHEMA} has a {COMPANY_COLUMN} column")
    ok = [r[0] for r in rows if r[1] and r[2]]
    bad = [r[0] for r in rows if not (r[1] and r[2])]
    reason = f"{len(ok)} of {len(rows)} company tables have RLS enabled and forced"
    if bad:
        reason += f"; missing on {', '.join(bad)}"
    return _result(name, _share(len(ok), len(rows)), reason)


def _writes(conn: psycopg.Connection) -> Result:
    name = "agent_cannot_write"
    found = conn.execute(
        "SELECT count(*) FROM pg_roles WHERE rolname = ANY(%s)", (list(AGENT_ROLES),)
    ).fetchone()
    if not found or found[0] == 0:
        return _result(name, 0.0, "none of the agent roles exists")
    grants = [r[0] for r in conn.execute(QUERIES[name])]
    if grants:
        return _result(name, 0.0, "agent roles can write: " + "; ".join(grants))
    return _result(name, 100.0, "no write grant or ownership for the agent roles")


def score(conn: psycopg.Connection) -> list[Result]:
    """Audit the database; one Result per rubric item. A missing tlc schema scores 0 each."""
    schema = conn.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (SCHEMA,)).fetchone()
    if not schema:
        return [_result(n, 0.0, f"schema {SCHEMA} does not exist") for n in ITEMS]
    return [
        _count(conn, "table_descriptions", "tables"),
        _count(conn, "column_descriptions", "columns"),
        _sensitive(conn),
        _rls(conn),
        _writes(conn),
    ]


def total(results: list[Result]) -> float:
    return round(sum(r.score for r in results) / len(results), 1) if results else 0.0


def report(results: list[Result]) -> str:
    lines = []
    for r in results:
        lines += [
            f"{r.name}: {r.score:g}/100 - {r.reason}",
            f"  source: {r.source}",
            f"  query: {r.query}",
        ]
    lines.append(f"total: {total(results):g}/100")
    return "\n".join(lines)


def is_sensitive(column: str) -> bool:
    """The module's pattern in Python, for tests and callers that hold a column name."""
    return re.search(SENSITIVE_PATTERN, column) is not None
