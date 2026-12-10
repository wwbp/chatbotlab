"""
Personal read-only MySQL logins (services/db_logins.py), proved against the
real test database: each test connects as the new login and tries things.

CREATE USER commits implicitly, so these run outside Django's per-test
transaction and the fixture drops the user afterwards.
"""

import MySQLdb
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from chatbot.services.db_logins import create_login, drop_login, set_tables

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "mysql", reason="needs MySQL or MariaDB"),
]

USER = "dbx_test_login"
GRANTED = "chatbot_conversation"


def _user_count(username=USER):
    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM mysql.user WHERE User = %s", [username])
        return cursor.fetchone()[0]


@pytest.fixture
def login(settings):
    """The test login's name; no TLS needed to use it; dropped afterwards."""
    settings.DB_LOGIN_REQUIRE_SSL = False
    yield USER
    with connection.cursor() as cursor:
        cursor.execute("DROP USER IF EXISTS %s@%s", [USER, "%"])


@pytest.mark.parametrize(
    "username",
    [
        "root",
        "dbx_",
        "dbx_" + "a" * 25,
        "DBX_abc",
        "dbx_a'b",
        "dbx_a`b",
        "dbx_a;b",
        "dbx_a b",
        "dbx_a@localhost",
        "dbx_abc\n",
        "dbx_a'; DROP TABLE auth_user; -- ",
    ],
)
def test_bad_username_is_refused_before_any_sql(username):
    with CaptureQueriesContext(connection) as queries:
        with pytest.raises(ValueError, match="bad login name"):
            create_login(username, [GRANTED])
        with pytest.raises(ValueError, match="bad login name"):
            drop_login(username)
    assert len(queries) == 0


@pytest.mark.parametrize(
    "table",
    [
        "no_such_table",
        "mysql.user",
        "chatbot_conversation`",
        "chatbot_conversation'",
        "chatbot_conversation; DROP TABLE auth_user",
        "chatbot_conversation auth_user",
        "chatbot_conversation`, `auth_user",
        "*",
    ],
)
def test_bad_table_is_refused_and_no_login_is_made(login, table):
    with pytest.raises(ValueError, match="not tables of this database"):
        create_login(login, [GRANTED, table])
    assert _user_count() == 0


def test_no_tables_is_refused(login):
    with pytest.raises(ValueError, match="at least one table"):
        create_login(login, [])
    assert _user_count() == 0


def _connect(username, password):
    """A new connection as the login, to the server and database Django uses."""
    db = connection.settings_dict
    return MySQLdb.connect(
        host=db["HOST"],
        port=int(db["PORT"] or 3306),
        user=username,
        password=password,
        database=db["NAME"],
    )


def _refused(conn, sql):
    """True when the server refuses `sql` for lack of privilege (error 1142)."""
    with pytest.raises(MySQLdb.OperationalError) as error:
        conn.cursor().execute(sql)
    return error.value.args[0] == 1142


def _cannot_connect(username, password):
    """True when the server turns the login away (error 1045)."""
    with pytest.raises(MySQLdb.OperationalError) as error:
        _connect(username, password)
    return error.value.args[0] == 1045


def test_login_can_only_select_from_its_tables(login):
    password = create_login(login, [GRANTED])

    conn = _connect(login, password)
    try:
        cursor = conn.cursor()
        cursor.execute(f"SELECT COUNT(*) FROM {GRANTED}")
        assert cursor.fetchone() == (0,)
        assert _refused(conn, "SELECT COUNT(*) FROM auth_user")
        assert _refused(conn, f"INSERT INTO {GRANTED} () VALUES ()")
        assert _refused(conn, f"UPDATE {GRANTED} SET id = id")
        assert _refused(conn, f"DELETE FROM {GRANTED}")
        # Nothing else: the bare account (USAGE) and one grant per table.
        cursor.execute("SHOW GRANTS")
        assert len(cursor.fetchall()) == 2
    finally:
        conn.close()


def test_password_is_long_and_new_each_time(login):
    first = create_login(login, [GRANTED])
    assert len(first) >= 32
    assert create_login(login, [GRANTED]) != first


def test_dropped_login_cannot_connect(login):
    password = create_login(login, [GRANTED])
    _connect(login, password).close()

    drop_login(login)

    assert _cannot_connect(login, password)
    drop_login(login)  # already gone: no error


def test_creating_again_rotates_the_password(login):
    old = create_login(login, [GRANTED])

    new = create_login(login, [GRANTED])

    assert _cannot_connect(login, old)
    _connect(login, new).close()


def test_login_requires_tls_unless_the_setting_turns_it_off(login, settings):
    def ssl_type():
        with connection.cursor() as cursor:
            cursor.execute("SELECT ssl_type FROM mysql.user WHERE User = %s", [login])
            return cursor.fetchone()[0]

    create_login(login, [GRANTED])
    assert ssl_type() == ""

    del settings.DB_LOGIN_REQUIRE_SSL  # production: the setting is not set
    with CaptureQueriesContext(connection) as queries:
        create_login(login, [GRANTED])
    assert ssl_type() == "ANY"
    assert any("REQUIRE SSL" in query["sql"] for query in queries)


def test_set_tables_swaps_the_grants_and_keeps_the_password(login):
    password = create_login(login, [GRANTED, "chatbot_utterance"])

    set_tables(login, ["chatbot_utterance", "chatbot_keystroke"])

    conn = _connect(login, password)  # a new session, same password
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM chatbot_utterance")
        cursor.execute("SELECT COUNT(*) FROM chatbot_keystroke")
        assert _refused(conn, f"SELECT COUNT(*) FROM {GRANTED}")
        assert _refused(conn, "INSERT INTO chatbot_keystroke () VALUES ()")
        cursor.execute("SHOW GRANTS")
        assert len(cursor.fetchall()) == 3  # the bare account and two tables
    finally:
        conn.close()


def test_set_tables_takes_a_table_away_from_an_open_session(login):
    password = create_login(login, [GRANTED, "chatbot_utterance"])
    conn = _connect(login, password)
    try:
        conn.cursor().execute(f"SELECT COUNT(*) FROM {GRANTED}")

        set_tables(login, ["chatbot_utterance"])

        assert _refused(conn, f"SELECT COUNT(*) FROM {GRANTED}")
    finally:
        conn.close()


def test_set_tables_validates_like_create_login_and_then_changes_nothing(login):
    password = create_login(login, [GRANTED])

    with pytest.raises(ValueError, match="bad login name"):
        set_tables("dbx_a'b", [GRANTED])
    with pytest.raises(ValueError, match="at least one table"):
        set_tables(login, [])
    with pytest.raises(ValueError, match="not tables of this database"):
        set_tables(login, ["mysql.user"])

    conn = _connect(login, password)
    try:
        conn.cursor().execute(f"SELECT COUNT(*) FROM {GRANTED}")
    finally:
        conn.close()
