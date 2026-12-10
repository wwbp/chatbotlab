"""
Personal read-only MySQL logins for the "Database access" feature.

MySQL cannot bind identifiers as parameters, so the checks in _check_username
and _check_tables are the injection guard: nothing reaches SQL unless it matched
the username pattern or is the name of an existing table.
"""

import re
import secrets

from django.conf import settings
from django.db import connection

HOST = "%"

USERNAME = re.compile(r"dbx_[a-z0-9_]{1,24}")


def _check_username(username: str) -> None:
    # fullmatch: "$" alone would let a trailing newline through.
    if not USERNAME.fullmatch(username):
        raise ValueError(f"bad login name: {username!r}")


def _check_tables(tables: list[str]) -> None:
    if not tables:
        raise ValueError("a login needs at least one table")
    unknown = set(tables) - set(connection.introspection.table_names())
    if unknown:
        raise ValueError(f"not tables of this database: {sorted(unknown)}")


def _grant(cursor, username, tables):
    quote = connection.ops.quote_name
    database = quote(connection.settings_dict["NAME"])
    for table in tables:
        cursor.execute(
            f"GRANT SELECT ON {database}.{quote(table)} TO {quote(username)}@%s",
            [HOST],
        )


def create_login(username: str, tables: list[str]) -> str:
    """Create the login, able to SELECT from `tables` only; return its password."""
    _check_username(username)
    _check_tables(tables)
    user = connection.ops.quote_name(username)
    password = secrets.token_urlsafe(32)
    # Tests turn TLS off: their database server may not offer it.
    require = "SSL" if getattr(settings, "DB_LOGIN_REQUIRE_SSL", True) else "NONE"
    drop_login(username)
    with connection.cursor() as cursor:
        # The driver (mysqlclient) escapes and quotes the parameters itself, so
        # the server receives the password as a string literal in the statement.
        cursor.execute(
            f"CREATE USER {user}@%s IDENTIFIED BY %s REQUIRE {require}",
            [HOST, password],
        )
        _grant(cursor, username, tables)
    return password


def set_tables(username: str, tables: list[str]) -> None:
    """Make an existing login able to SELECT from exactly `tables`. Its password
    stays; open sessions lose the tables taken away."""
    _check_username(username)
    _check_tables(tables)
    with connection.cursor() as cursor:
        cursor.execute(
            "REVOKE ALL PRIVILEGES, GRANT OPTION FROM "
            f"{connection.ops.quote_name(username)}@%s",
            [HOST],
        )
        _grant(cursor, username, tables)


def drop_login(username: str) -> None:
    """Drop the login; nothing happens if there is none."""
    _check_username(username)
    with connection.cursor() as cursor:
        cursor.execute(
            f"DROP USER IF EXISTS {connection.ops.quote_name(username)}@%s", [HOST]
        )
