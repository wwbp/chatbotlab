"""
Personal read-only MySQL logins for the "Database access" feature.

MySQL cannot bind identifiers as parameters, so the checks in _check_username
and _check_tables are the injection guard: nothing reaches SQL unless it matched
the username pattern or is the name of an existing table.
"""

import logging
import os
import re
import secrets

from django.db import DatabaseError, connection

logger = logging.getLogger(__name__)


def _host() -> str:
    """The address a login works from: the bastion's private address, so the
    password is useless anywhere else in the private network. Where Terraform
    has not set it, any address ("%")."""
    return os.getenv("DB_BASTION_PRIVATE_IP") or "%"


ANY = "%"  # a login that works from any address

# How to end another login's session, tried in turn. Plain MySQL: KILL, which
# needs CONNECTION_ADMIN. RDS: its master user lacks that and calls rds_kill.
KILLS = ("KILL %s", "CALL mysql.rds_kill(%s)")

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


def _grant(cursor, username, tables, host=None):
    quote = connection.ops.quote_name
    database = quote(connection.settings_dict["NAME"])
    for table in tables:
        cursor.execute(
            f"GRANT SELECT ON {database}.{quote(table)} TO {quote(username)}@%s",
            [host or _host()],
        )


def _hosts(cursor, username):
    """The addresses the login exists for: one, unless something went wrong."""
    cursor.execute("SELECT Host FROM mysql.user WHERE User = %s", [username])
    return [host for (host,) in cursor.fetchall()]


def move_login(username: str) -> bool:
    """Move a login made for another address (any address, or a bastion since
    replaced) to _host(). Its password and tables stay. Returns whether it
    moved; nothing happens if it is already there or does not exist."""
    _check_username(username)
    user = connection.ops.quote_name(username)
    with connection.cursor() as cursor:
        others = [host for host in _hosts(cursor, username) if host != _host()]
        for host in others:
            cursor.execute(f"RENAME USER {user}@%s TO {user}@%s", [host, _host()])
    return bool(others)


def logins() -> set[str]:
    """The names of the personal logins (dbx_u<user id>) on the server."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT User FROM mysql.user WHERE User LIKE %s", ["dbx\\_u%"])
        return {name for (name,) in cursor.fetchall()}


def create_login(username: str, tables: list[str]) -> str:
    """Create the login, able to SELECT from `tables` only; return its password.
    A login of that name is dropped first, which ends its open sessions."""
    _check_username(username)
    _check_tables(tables)
    user = connection.ops.quote_name(username)
    password = secrets.token_urlsafe(32)
    drop_login(username)
    with connection.cursor() as cursor:
        # The driver (mysqlclient) escapes and quotes the parameters itself, so
        # the server receives the password as a string literal in the statement.
        # No REQUIRE SSL: logins are reached only through the SSH tunnel, inside
        # the private network (see _host). Add it back if that ever changes.
        cursor.execute(f"CREATE USER {user}@%s IDENTIFIED BY %s", [_host(), password])
        _grant(cursor, username, tables)
    return password


def ensure_login(username: str, password: str, tables: list[str]) -> None:
    """Make the login if there is none, give it this password and let it SELECT
    from exactly `tables`. Safe to repeat."""
    _check_username(username)
    _check_tables(tables)
    user = connection.ops.quote_name(username)
    # For any address, never the bastion's: this is for a login the app itself
    # uses, and the app servers' addresses change.
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE USER IF NOT EXISTS {user}@%s", [ANY])
        cursor.execute(f"ALTER USER {user}@%s IDENTIFIED BY %s", [ANY, password])
    # ponytail: between its REVOKE and GRANTs (milliseconds, at app start) a
    # query as this login is refused; revoke only the surplus if that matters.
    set_tables(username, tables, host=ANY)


def set_tables(username: str, tables: list[str], host: str | None = None) -> None:
    """Make an existing login able to SELECT from exactly `tables`. Its password
    stays; open sessions lose the tables taken away. A personal login is first
    moved to the bastion's address; a login at a given `host` stays there."""
    _check_username(username)
    _check_tables(tables)
    if host is None:
        move_login(username)
    with connection.cursor() as cursor:
        cursor.execute(
            "REVOKE ALL PRIVILEGES, GRANT OPTION FROM "
            f"{connection.ops.quote_name(username)}@%s",
            [host or _host()],
        )
        _grant(cursor, username, tables, host)


def _end_sessions(cursor, username):
    """End the login's open sessions. One that cannot be ended is logged, not
    raised: the login is already dropped and the caller must finish."""
    # Without the PROCESS privilege this lists the app's own sessions only.
    cursor.execute("SHOW PROCESSLIST")
    for session in [row[0] for row in cursor.fetchall() if row[1] == username]:
        errors = []
        for kill in KILLS:
            try:
                cursor.execute(kill, [session])
                break
            except DatabaseError as error:
                errors.append(str(error))
        else:
            logger.error(
                "A session of %s is still open: it could not be ended (%s)",
                username,
                "; ".join(errors),
            )


def drop_login(username: str) -> None:
    """Drop the login, whatever address it was made for, and end its open
    sessions; nothing happens if there is none. MySQL alone would let an open
    session read on until it closes."""
    _check_username(username)
    user = connection.ops.quote_name(username)
    with connection.cursor() as cursor:
        for host in _hosts(cursor, username):
            cursor.execute(f"DROP USER IF EXISTS {user}@%s", [host])
        _end_sessions(cursor, username)
