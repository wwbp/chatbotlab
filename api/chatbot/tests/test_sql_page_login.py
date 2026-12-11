"""
The SQL page's own database login (manage.py ensure_sql_page_login), proved
against the real test database by connecting as that login.

It reads the study-data tables and nothing else, its password comes from
SECRET_KEY and is stored nowhere, and the command is safe to run again (every
app server runs it at start).
"""

import hashlib
import hmac

import pytest
from django.conf import settings
from django.core.management import call_command
from django.db import connection

from chatbot.admin_studies import EXPORT_FILES
from chatbot.models import Bot, Persona
from chatbot.services.db_logins import drop_login, logins

from .test_db_logins import ELSEWHERE, _cannot_connect, _connect, _refused

pytestmark = pytest.mark.django_db(transaction=True)

STUDY_DATA = (
    "chatbot_conversation",
    "chatbot_utterance",
    "chatbot_keystroke",
    "chatbot_surveyresponse",
    "chatbot_bot",
    "chatbot_persona",
)


def test_the_tables_are_the_participant_data_and_bots_and_personas():
    models = (*(model for _filename, model in EXPORT_FILES), Bot, Persona)
    assert set(STUDY_DATA) == {m._meta.db_table for m in models}  # noqa: SLF001
    assert settings.SQL_PAGE_TABLES == STUDY_DATA


@pytest.fixture
def login():
    """The login's name and password; dropped afterwards."""
    call_command("ensure_sql_page_login")
    yield settings.SQL_PAGE_LOGIN["USER"], settings.SQL_PAGE_LOGIN["PASSWORD"]
    drop_login(settings.SQL_PAGE_LOGIN["USER"])


def _assert_reads_study_data_only(conn):
    cursor = conn.cursor()
    for table in STUDY_DATA:
        cursor.execute(f"SELECT COUNT(*) FROM {table}")
    for table in ("auth_user", "django_session", "chatbot_surveyingesttoken"):
        assert _refused(conn, f"SELECT COUNT(*) FROM {table}"), table
    assert _refused(conn, "DELETE FROM chatbot_conversation")
    # Nothing else: the bare account (USAGE) and one grant per table.
    cursor.execute("SHOW GRANTS")
    assert len(cursor.fetchall()) == 1 + len(STUDY_DATA)


def test_the_sweep_of_personal_logins_does_not_see_it(login):
    """expire_database_access drops every login in logins() with no record."""
    assert login[0] not in logins()


def test_login_reads_the_study_data_tables_and_nothing_else(login):
    conn = _connect(*login)
    try:
        _assert_reads_study_data_only(conn)
    finally:
        conn.close()


def test_it_works_from_the_app_also_where_a_bastion_is_set(monkeypatch):
    """Personal logins work only from the bastion's address. This login is the
    app's own: the app servers use it, from addresses that change, so it must
    never be made for, or moved to, the bastion's address."""
    monkeypatch.setenv("DB_BASTION_PRIVATE_IP", ELSEWHERE)
    name = settings.SQL_PAGE_LOGIN["USER"]
    try:
        call_command("ensure_sql_page_login")
        call_command("ensure_sql_page_login")  # every start, on every server
        conn = _connect(name, settings.SQL_PAGE_LOGIN["PASSWORD"])
        try:
            _assert_reads_study_data_only(conn)
        finally:
            conn.close()
        with connection.cursor() as cursor:
            cursor.execute("SELECT Host FROM mysql.user WHERE User = %s", [name])
            assert cursor.fetchall() == (("%",),)
    finally:
        drop_login(name)


def test_running_again_changes_nothing(login):
    call_command("ensure_sql_page_login")
    conn = _connect(*login)
    try:
        _assert_reads_study_data_only(conn)
    finally:
        conn.close()


def test_a_grant_added_by_hand_is_taken_away_again(login):
    with connection.cursor() as cursor:
        cursor.execute(
            f"GRANT SELECT ON {connection.settings_dict['NAME']}.auth_user TO %s@%s",
            [login[0], "%"],
        )
    call_command("ensure_sql_page_login")
    conn = _connect(*login)
    try:
        _assert_reads_study_data_only(conn)
    finally:
        conn.close()


def test_password_comes_from_secret_key_and_follows_it(login, settings):
    name, password = login
    assert (
        password
        == hmac.new(
            settings.SECRET_KEY.encode(), b"explorer-db-login", hashlib.sha256
        ).hexdigest()
    )
    # Not the per-person pattern (dbx_u<user id>) of the Database access page.
    assert not name.startswith("dbx_u")

    # SECRET_KEY was rotated: the next start sets the new password.
    settings.SQL_PAGE_LOGIN = {"USER": name, "PASSWORD": "from-the-new-secret-key"}
    call_command("ensure_sql_page_login")
    assert _cannot_connect(name, password)
    _connect(name, "from-the-new-secret-key").close()


def test_the_password_is_never_printed(login, capsys):
    call_command("ensure_sql_page_login")
    output = capsys.readouterr()
    assert login[1] not in output.out + output.err
    assert login[0] in output.out
