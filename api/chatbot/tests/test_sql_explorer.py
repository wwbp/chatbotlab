"""
Tests for the SQL page (django-sql-explorer at /api/admin/explorer/).

SQL against the study data in the browser. Two things must hold: only
superusers get in (the page can read every table, so Data viewers wait for a
database login limited to study data), and nothing typed there can change data.

Coverage:
  - anonymous, plain staff, Config editors and Data viewers are refused
  - a superuser runs a SELECT and downloads it as CSV; the access log records
    it; every page opens, the table list included
  - the download escapes spreadsheet formulas like the admin's exports
  - INSERT / UPDATE / DELETE fail on the "explorer" connection and through the
    page, and the table is unchanged
  - read-only cannot be switched off: SET is refused; SET hidden in a MySQL
    executable comment does not last to the next query; a query cannot carry a
    second statement
  - the package's assistant, connection pages, usage statistics, tasks and
    token access stay off
"""

import importlib
import uuid

import pytest
from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import Group, User
from django.db import DatabaseError, connections
from django.test import Client
from explorer.models import DatabaseConnection

from chatbot.models import AccessLog

create_roles = importlib.import_module("chatbot.migrations.0043_iam_roles").create_roles

EXPLORER = "/api/admin/explorer/"
SQL = "SELECT name FROM auth_group"
ROW = b"Config editor"
# Each one succeeds on a read-write connection.
WRITES = (
    "INSERT INTO auth_group (name) VALUES ('sql-explorer-test')",
    "UPDATE auth_group SET name = CONCAT(name, ' (edited)')",
    "DELETE FROM auth_group_permissions",
)
READ_WRITE = "SET SESSION TRANSACTION READ WRITE"

# The explorer alias is a second connection to the same (test) database.
# transaction=True: otherwise the test runner holds that connection inside one
# transaction, which stays read-only whatever a query sets for the next one, and
# the page would look safer here than it is in production.
pytestmark = pytest.mark.django_db(databases=["default", "explorer"], transaction=True)


@pytest.fixture(autouse=True)
def migration_rows(transactional_db):
    """The roles and the explorer's connection row, which migrations created
    and an earlier transaction=True test's flush removed. (serialized_rollback
    would restore them, but collides with the content types flush recreates.)"""
    create_roles(apps, None)
    DatabaseConnection.objects.get_or_create(
        alias="explorer", defaults={"engine": DatabaseConnection.DJANGO}
    )


def _client(group=None, **fields):
    user = User.objects.create_user(
        username=f"u_{uuid.uuid4().hex[:8]}", is_staff=True, **fields
    )
    if group:
        user.groups.add(Group.objects.get(name=group))
    client = Client()
    client.force_login(user)
    return client


def _run(client, sql=SQL):
    return client.post(EXPLORER + "play/", {"sql": sql})


def _download(client, sql=SQL):
    return client.post(EXPLORER + "download", {"sql": sql})


def _rows():
    """What WRITES would change."""
    with connections["explorer"].cursor() as cursor:
        cursor.execute(
            "SELECT name FROM auth_group UNION ALL"
            " SELECT COUNT(*) FROM auth_group_permissions ORDER BY 1"
        )
        return cursor.fetchall()


def _assert_refused(client):
    for response in (client.get(EXPLORER), _run(client), _download(client)):
        assert ROW not in response.content
        assert "admin/login.html" in [t.name for t in response.templates]


def test_anonymous_is_refused():
    _assert_refused(Client())


# A Data viewer may export participant data, but the page reads every table
# the app's database login can: sessions, password hashes, ingest tokens.
@pytest.mark.parametrize("group", [None, "Config editor", "Data viewer"])
def test_staff_who_are_not_superusers_are_refused(group):
    _assert_refused(_client(group))


def test_superuser_runs_and_downloads_a_select():
    client = _client(is_superuser=True)

    page = _run(client)
    assert page.status_code == 200
    assert ROW in page.content

    download = _download(client)
    assert download["Content-Type"].startswith("text/csv")
    assert ROW in download.content
    assert AccessLog.objects.filter(path=EXPLORER + "download").exists()


@pytest.mark.parametrize("delim", ["", "?delim=tab"])
def test_download_is_formula_safe(delim):
    """The same rule as the admin's exports (FORMULA_START in chatbot/admin.py):
    text a spreadsheet would run gets an apostrophe; numbers stay numbers."""
    response = _client(is_superuser=True).post(
        EXPLORER + "download" + delim,
        {"sql": "SELECT '=1+1' AS a, '@x' AS b, -5 AS n, 'plain' AS p"},
    )
    cells = response.content.decode("utf-8-sig").splitlines()[1]
    assert cells.replace("\t", ",") == "'=1+1,'@x,-5,plain"
    # No spreadsheet formats: xlsxwriter would write "=..." as a formula.
    assert [name for name, _ in settings.EXPLORER_DATA_EXPORTERS] == ["csv", "json"]


def test_every_page_opens():
    """urls.py leaves some of the package's pages out; none of the rest may
    need them."""
    client = _client(is_superuser=True)
    connection = DatabaseConnection.objects.get(alias="explorer").id
    pages = ("", "new/", "play/", "logs/", "favorites/", f"schema/{connection}")
    for page in pages:
        assert client.get(EXPLORER + page).status_code == 200, page
    assert b"chatbot_conversation" in client.get(EXPLORER + pages[-1]).content


@pytest.mark.parametrize("sql", WRITES)
def test_write_fails_on_the_explorer_connection(sql):
    before = _rows()
    with pytest.raises(DatabaseError), connections["explorer"].cursor() as cursor:
        cursor.execute(sql)
    assert _rows() == before


@pytest.mark.parametrize("sql", [*WRITES, READ_WRITE])
def test_page_refuses_writes_and_set(sql):
    before = _rows()
    response = _run(_client(is_superuser=True), sql)
    assert b"failed the SQL blacklist" in response.content
    assert _rows() == before


def test_read_only_cannot_be_switched_off_inside_a_comment():
    """sqlparse sees a comment, so the blacklist passes it; MySQL and MariaDB
    run what is inside /*! */. The switch must not last to the next query."""
    client, before = _client(is_superuser=True), _rows()
    _run(client, f"/*! {READ_WRITE} */")
    _run(client)  # the switch only shows after a statement that succeeds
    for sql in WRITES:
        assert b"READ ONLY transaction" in _run(client, f"/*! {sql} */").content
    assert _rows() == before


def test_a_second_statement_is_refused():
    """Otherwise the switch and a write could travel in one query."""
    before = _rows()
    response = _run(
        _client(is_superuser=True), f"/*! {READ_WRITE} */; /*! {WRITES[0]} */"
    )
    assert b"error in your SQL syntax" in response.content
    assert _rows() == before


def test_outbound_features_are_off():
    from explorer import app_settings

    assert app_settings.EXPLORER_ENABLE_ANONYMOUS_STATS is False  # no phoning home
    assert not app_settings.ENABLE_TASKS  # snapshots, email
    assert not app_settings.EXPLORER_TOKEN_AUTH_ENABLED()
    assert settings.EXPLORER_CONNECTIONS == {"Study data": "explorer"}
    # Not mounted at all: the assistant would use the site's OPENAI_API_KEY,
    # and the connection pages let any staff user add a database.
    client = _client(is_superuser=True)
    for path in ("assistant/", "connections/", "connections/new/"):
        assert client.post(EXPLORER + path).status_code == 404
