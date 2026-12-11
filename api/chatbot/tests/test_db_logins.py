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

from chatbot.services import db_logins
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
def login():
    """The test login's name; dropped afterwards, whatever address it is for."""
    yield USER
    with connection.cursor() as cursor:
        cursor.execute("SELECT Host FROM mysql.user WHERE User = %s", [USER])
        for (host,) in cursor.fetchall():
            cursor.execute("DROP USER %s@%s", [USER, host])


ELSEWHERE = "10.255.255.1"


@pytest.fixture
def bastion_at(monkeypatch):
    """Sets the bastion's private address: "here" is this test's own address,
    as the server sees it."""

    def _set(address):
        if address == "here":
            with connection.cursor() as cursor:
                cursor.execute("SELECT SUBSTRING_INDEX(USER(), '@', -1)")
                address = cursor.fetchone()[0]
        monkeypatch.setenv("DB_BASTION_PRIVATE_IP", address)

    return _set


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


def _cut_off(conn):
    """True when the server has ended the session (errors 2006 and 2013)."""
    with pytest.raises(MySQLdb.OperationalError) as error:
        conn.cursor().execute("SELECT 1")
    return error.value.args[0] in (2006, 2013)


def test_dropping_a_login_ends_its_open_sessions(login):
    password = create_login(login, [GRANTED])
    conn = _connect(login, password)
    try:
        conn.cursor().execute(f"SELECT COUNT(*) FROM {GRANTED}")

        drop_login(login)

        assert _cut_off(conn)
    finally:
        conn.close()


def test_login_is_dropped_even_if_its_sessions_cannot_be_ended(
    login, monkeypatch, caplog
):
    # As on a server where the app may use neither way: this one has no rds_kill.
    monkeypatch.setattr(db_logins, "KILLS", ("CALL mysql.rds_kill(%s)",))
    password = create_login(login, [GRANTED])
    conn = _connect(login, password)
    try:
        drop_login(login)

        assert _user_count() == 0
        assert f"session of {login} is still open" in caplog.text
    finally:
        conn.close()


def test_creating_again_rotates_the_password(login):
    old = create_login(login, [GRANTED])

    new = create_login(login, [GRANTED])

    assert _cannot_connect(login, old)
    _connect(login, new).close()


def test_login_is_created_with_no_tls_requirement(login):
    # People reach the database through an SSH tunnel; see db_logins.py.
    with CaptureQueriesContext(connection) as queries:
        create_login(login, [GRANTED])

    with connection.cursor() as cursor:
        cursor.execute("SELECT ssl_type FROM mysql.user WHERE User = %s", [login])
        assert cursor.fetchone()[0] == ""
    assert not any("REQUIRE" in query["sql"] for query in queries)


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


# ── Only from the bastion ────────────────────────────────────────────────────


def test_login_works_from_the_bastions_address_and_nowhere_else(login, bastion_at):
    bastion_at(ELSEWHERE)
    assert _cannot_connect(login, create_login(login, [GRANTED]))

    bastion_at("here")
    _connect(login, create_login(login, [GRANTED])).close()
    assert _user_count() == 1


def test_without_the_bastions_address_a_login_works_from_anywhere(login, monkeypatch):
    monkeypatch.delenv("DB_BASTION_PRIVATE_IP", raising=False)

    _connect(login, create_login(login, [GRANTED])).close()


def test_moving_a_login_keeps_its_password_and_tables(login, bastion_at):
    password = create_login(login, [GRANTED])  # for any address, as before

    bastion_at(ELSEWHERE)
    assert db_logins.move_login(login)
    assert _cannot_connect(login, password)

    bastion_at("here")  # the bastion was rebuilt with a new address
    assert db_logins.move_login(login)
    conn = _connect(login, password)
    try:
        conn.cursor().execute(f"SELECT COUNT(*) FROM {GRANTED}")
        assert _refused(conn, "SELECT COUNT(*) FROM auth_user")
    finally:
        conn.close()
    assert _user_count() == 1
    assert not db_logins.move_login(login)  # already there


def test_set_tables_moves_the_login_first(login, bastion_at):
    password = create_login(login, [GRANTED])
    bastion_at("here")

    set_tables(login, ["chatbot_utterance"])

    conn = _connect(login, password)
    try:
        conn.cursor().execute("SELECT COUNT(*) FROM chatbot_utterance")
        assert _refused(conn, f"SELECT COUNT(*) FROM {GRANTED}")
    finally:
        conn.close()
    assert _user_count() == 1


def test_drop_login_drops_a_login_made_for_another_address(login, bastion_at):
    create_login(login, [GRANTED])
    bastion_at(ELSEWHERE)

    drop_login(login)

    assert _user_count() == 0
