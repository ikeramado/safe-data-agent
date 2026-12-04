"""Read-only analyst roles per company, with row-level security Postgres enforces.

`apply` is idempotent and takes the superuser's connection. Roles are cluster-wide, so they are
created only when missing; grants, the table and the policy belong to the connected database.
"""

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

SCHEMA = "tlc"
GROUP_ROLE = "sda_reader"
SERVER_ROLE = "sda_server"  # the safe server's login: it can only add requests to the approval list
COMPANIES = {"uber": "HV0003", "lyft": "HV0005"}  # company -> hvfhs_license_num
STATEMENT_TIMEOUT = "10s"

COMMENTS = {
    "table": "Maps each analyst login role to the licence whose trips it may read; the "
    "row-level security policy on tlc.trips reads it. Only the superuser can change it.",
    "columns": {
        "role_name": "The analyst login role (sda_uber or sda_lyft).",
        "licence": "The hvfhs_license_num value whose trips that role sees; a role with "
        "no matching licence sees no rows.",
    },
}


class SecurityError(Exception):
    """A company other than uber or lyft was asked for."""


def role_for(company: str) -> str:
    if company not in COMPANIES:
        raise SecurityError(f"unknown company {company!r}: expected one of {sorted(COMPANIES)}")
    return f"sda_{company}"


def dsn_for(dsn: str, company: str) -> str:
    """The superuser DSN with its user replaced by the company's analyst role."""
    return make_conninfo(dsn, user=role_for(company))


def server_dsn(dsn: str) -> str:
    """The DSN with its user replaced by the safe server's login; the password is dropped."""
    params = {k: v for k, v in conninfo_to_dict(dsn).items() if k not in ("password", "passfile")}
    return make_conninfo(**{**params, "user": SERVER_ROLE})


def _create_role(conn: psycopg.Connection, name: str, options: str) -> None:
    exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,)).fetchone()
    if not exists:
        conn.execute(sql.SQL("CREATE ROLE {} " + options).format(sql.Identifier(name)))


def apply(conn: psycopg.Connection) -> None:
    """Create the roles, the licence map and the forced policy; safe to run again."""
    schema, trips = sql.Identifier(SCHEMA), sql.Identifier(SCHEMA, "trips")
    roles = sql.Identifier(SCHEMA, "company_roles")
    reader = sql.Identifier(GROUP_ROLE)
    with conn.transaction():
        _create_role(conn, GROUP_ROLE, "NOLOGIN NOSUPERUSER NOBYPASSRLS")
        conn.execute(sql.SQL("ALTER ROLE {} NOLOGIN NOSUPERUSER NOBYPASSRLS").format(reader))
        for company in COMPANIES:
            name = role_for(company)
            _create_role(conn, name, "LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE")
            who = sql.Identifier(name)
            conn.execute(
                sql.SQL(
                    "ALTER ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE"
                ).format(who)
            )
            extra = conn.execute(
                "SELECT g.rolname FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member "
                "JOIN pg_roles g ON g.oid = m.roleid WHERE r.rolname = %s AND g.rolname <> %s",
                (name, GROUP_ROLE),
            ).fetchall()
            for (other,) in extra:  # members of sda_reader only
                conn.execute(sql.SQL("REVOKE {} FROM {}").format(sql.Identifier(other), who))
            conn.execute(
                sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(who)
            )
            conn.execute(
                sql.SQL("ALTER ROLE {} SET statement_timeout = {}").format(
                    who, sql.Literal(STATEMENT_TIMEOUT)
                )
            )
            conn.execute(sql.SQL("GRANT {} TO {}").format(reader, who))

        conn.execute(
            sql.SQL(
                "CREATE TABLE IF NOT EXISTS {} (role_name text PRIMARY KEY, licence text)"
            ).format(roles)
        )
        for company, licence in COMPANIES.items():
            conn.execute(
                sql.SQL(
                    "INSERT INTO {} VALUES (%s, %s) "
                    "ON CONFLICT (role_name) DO UPDATE SET licence = EXCLUDED.licence"
                ).format(roles),
                (role_for(company), licence),
            )
        conn.execute(
            sql.SQL("COMMENT ON TABLE {} IS {}").format(roles, sql.Literal(COMMENTS["table"]))
        )
        for column, text in COMMENTS["columns"].items():
            conn.execute(
                sql.SQL("COMMENT ON COLUMN {}.{} IS {}").format(
                    roles, sql.Identifier(column), sql.Literal(text)
                )
            )

        conn.execute(
            sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA {} FROM {}").format(schema, reader)
        )
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, reader))
        conn.execute(
            sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(schema, reader)
        )

        # sources.row_count is the whole table's size: the reader gets every other column.
        sources = sql.Identifier(SCHEMA, "sources")
        columns = conn.execute(
            "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(%s) "
            "AND attnum > 0 AND NOT attisdropped AND attname <> 'row_count' ORDER BY attnum",
            (f"{SCHEMA}.sources",),
        ).fetchall()
        if columns:
            conn.execute(sql.SQL("REVOKE SELECT ON {} FROM {}").format(sources, reader))
            conn.execute(
                sql.SQL("GRANT SELECT ({}) ON {} TO {}").format(
                    sql.SQL(", ").join(sql.Identifier(c) for (c,) in columns), sources, reader
                )
            )

        conn.execute(sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(trips))
        conn.execute(sql.SQL("ALTER TABLE {} FORCE ROW LEVEL SECURITY").format(trips))
        conn.execute(sql.SQL("DROP POLICY IF EXISTS company_licence ON {}").format(trips))
        conn.execute(
            sql.SQL(
                "CREATE POLICY company_licence ON {} FOR SELECT TO {} USING (hvfhs_license_num = "
                "(SELECT licence FROM {} WHERE role_name = current_user))"
            ).format(trips, reader, roles)
        )
