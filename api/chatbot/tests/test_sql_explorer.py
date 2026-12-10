"""
Tests for the SQL page (django-sql-explorer at /api/admin/explorer/).

SQL against the study data in the browser. Three things must hold: only
superusers and Data viewers get in, nobody but a superuser gets a row from
outside the study-data tables, and nothing typed there can change data.

The page has two connections (settings.DATABASES):
  - "explorer", the default: a database login that can read the study-data
    tables only (test_sql_page_login.py)
  - "explorer_all_tables": the app's own login, for superusers only

The browser names the connection, and a saved query keeps its own, so the
second one is refused for anyone else where it gives out a cursor
(chatbotlab/db/base.py), whatever page asked.

Coverage:
  - anonymous, plain staff and Config editors are refused; so is a user who
    may export only some of the participant data, or is inactive or not staff
  - a Data viewer gets in and reads study data
  - a superuser reads study data on the default connection and every table on
    the other; downloads as CSV; the access log records it; every page opens
  - a Data viewer, on every page that runs SQL or lists
    tables: refused (403) when the request names the all-tables connection or
    a query saved on it, and no row of auth_user is in the answer; the same
    request from a superuser does show the row
  - on the default connection the same SQL is refused by MySQL (1142)
  - the table list never shows a table outside the study data, also not from
    the cache a superuser filled
  - the download escapes spreadsheet formulas, on both connections
  - both connections are read-only: writes fail; SET is refused; SET hidden in
    a MySQL executable comment does not last to the next statement; a query
    cannot carry a second statement
  - the package's assistant, connection pages, emailed results, usage
    statistics, tasks and token access stay off
"""

import importlib
import uuid
from contextlib import contextmanager

import pytest
from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import Group, Permission, User
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import DatabaseError, connections
from django.test import Client
from explorer import app_settings
from explorer.models import DatabaseConnection, Query, QueryLog

from chatbot.models import AccessLog, Persona
from chatbot.services.db_logins import drop_login
from chatbotlab.db.base import all_tables

create_roles = importlib.import_module("chatbot.migrations.0043_iam_roles").create_roles

EXPLORER = "/api/admin/explorer/"
STUDY, ALL = "explorer", "explorer_all_tables"
# Study data: both connections read it.
SQL = "SELECT name FROM chatbot_persona"
ROW = b"a-persona-row"
# Not study data: only the all-tables connection reads it.
ALL_SQL = "SELECT username FROM auth_user"
ALL_ROW = b"a-row-of-auth-user"
# Each one succeeds on a read-write connection of the app's login.
WRITES = (
    "INSERT INTO auth_group (name) VALUES ('sql-explorer-test')",
    "UPDATE auth_group SET name = CONCAT(name, ' (edited)')",
    "DELETE FROM auth_group_permissions",
)
READ_WRITE = "SET SESSION TRANSACTION READ WRITE"

# Both aliases are further connections to the same (test) database.
# transaction=True: otherwise the test runner holds those connections inside one
# transaction, which stays read-only whatever a query sets for the next one, and
# the page would look safer here than it is in production.
pytestmark = pytest.mark.django_db(databases=["default", STUDY, ALL], transaction=True)


@pytest.fixture(autouse=True)
def migration_rows(transactional_db):
    """The roles, which migrations created and an earlier transaction=True
    test's flush removed (serialized_rollback would restore them, but collides
    with the content types flush recreates); and what the app makes at start:
    the limited database login, the connection rows, an empty table-list cache."""
    create_roles(apps, None)
    call_command("ensure_sql_page_login")
    Persona.objects.create(name=ROW.decode(), instructions="-")
    User.objects.create_user(username=ALL_ROW.decode())
    yield
    drop_login(settings.SQL_PAGE_LOGIN["USER"])


def _client(group=None, **fields):
    user = User.objects.create_user(
        username=f"u_{uuid.uuid4().hex[:8]}", is_staff=True, **fields
    )
    if group:
        user.groups.add(Group.objects.get(name=group))
    client = Client()
    client.force_login(user)
    return client


@pytest.fixture
def superuser():
    return _client(is_superuser=True)


@pytest.fixture
def viewer():
    return _client("Data viewer")


def _id(alias):
    return DatabaseConnection.objects.get(alias=alias).id


def _form(sql, alias):
    """What the page posts. Without an alias the browser names no connection."""
    return {"sql": sql, **({"database_connection": _id(alias)} if alias else {})}


def _run(client, sql=SQL, alias=None, query=""):
    return client.post(EXPLORER + "play/" + query, _form(sql, alias))


def _download(client, sql=SQL, alias=None, query=""):
    return client.post(EXPLORER + "download" + query, _form(sql, alias))


def _saved(alias=ALL):
    """A query a superuser saved on the connection."""
    return Query.objects.create(
        title="saved", sql=ALL_SQL, database_connection_id=_id(alias)
    ).id


@contextmanager
def _as_superuser():
    """What urls.py does around a superuser's request to the page."""
    token = all_tables.set(True)
    try:
        yield
    finally:
        all_tables.reset(token)


def _rows():
    """What WRITES would change."""
    with connections["default"].cursor() as cursor:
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


@pytest.mark.parametrize("group", [None, "Config editor"])
def test_staff_without_the_data_viewer_role_are_refused(group):
    _assert_refused(_client(group))


def test_some_of_the_participant_data_is_not_enough():
    """The rule of the exports: the page reads all four tables, so the user
    must be allowed to export all four."""
    client = _client()
    user = User.objects.get(pk=client.session["_auth_user_id"])
    codenames = ["view_conversation", "view_utterance", "view_keystroke"]
    user.user_permissions.set(Permission.objects.filter(codename__in=codenames))
    _assert_refused(client)


@pytest.mark.parametrize("fields", [{"is_active": False}, {"is_staff": False}])
def test_data_viewer_who_is_inactive_or_not_staff_is_refused(fields):
    client = _client("Data viewer")
    User.objects.filter(pk=client.session["_auth_user_id"]).update(**fields)
    _assert_refused(client)


def test_data_viewer_opens_the_pages(viewer):
    pages = ("", "new/", "play/", "logs/", "favorites/", f"schema/{_id(STUDY)}")
    for page in pages:
        assert viewer.get(EXPLORER + page).status_code == 200, page


def test_superuser_runs_and_downloads_a_select(superuser):
    page = _run(superuser)
    assert page.status_code == 200
    assert ROW in page.content

    download = _download(superuser)
    assert download["Content-Type"].startswith("text/csv")
    assert ROW in download.content
    assert AccessLog.objects.filter(path=EXPLORER + "download").exists()


def test_superuser_reads_every_table_on_the_all_tables_connection(superuser):
    assert ALL_ROW in _run(superuser, ALL_SQL, ALL).content
    assert ALL_ROW in _download(superuser, ALL_SQL, ALL).content
    assert ROW in _run(superuser, SQL, ALL).content


@pytest.mark.parametrize("who", ["superuser", "viewer"])
def test_default_connection_reads_study_data_only(who, request):
    """MySQL refuses, not the page: the login has no right to the table."""
    client = request.getfixturevalue(who)
    assert ROW in _run(client).content
    assert ROW in _download(client).content
    for response in (_run(client, ALL_SQL), _download(client, ALL_SQL)):
        assert b"SELECT command denied" in response.content
        assert ALL_ROW not in response.content


# Every page of the package that runs SQL or lists tables (urls.py mounts them;
# the rest only read the page's own tables: the list of saved queries, the log,
# favourites, delete, format). Each request names the all-tables connection, or
# a query or log entry saved on it.
ALL_TABLES_REQUESTS = {
    "play": lambda c: _run(c, ALL_SQL, ALL),
    "play, full screen": lambda c: _run(c, ALL_SQL, ALL, "?fullscreen=1"),
    "play, again from the log": lambda c: c.get(
        EXPLORER
        + "play/?querylog_id="
        + str(QueryLog.objects.create(sql=ALL_SQL, database_connection_id=_id(ALL)).id)
    ),
    "download": lambda c: _download(c, ALL_SQL, ALL),
    "download, JSON": lambda c: _download(c, ALL_SQL, ALL, "?format=json"),
    "saved query": lambda c: c.get(EXPLORER + f"{_saved()}/"),
    "saved query, full screen": lambda c: c.get(EXPLORER + f"{_saved()}/?fullscreen=1"),
    "saved query, edited": lambda c: c.post(
        EXPLORER + f"{_saved(STUDY)}/", {"title": "t", **_form(ALL_SQL, ALL)}
    ),
    "saved query, download": lambda c: c.get(EXPLORER + f"{_saved()}/download"),
    "saved query, download JSON": lambda c: c.get(
        EXPLORER + f"{_saved()}/download?format=json"
    ),
    "saved query, stream": lambda c: c.get(EXPLORER + f"{_saved()}/stream"),
    "new query": lambda c: c.post(
        EXPLORER + "new/", {"title": "t", **_form(ALL_SQL, ALL)}, follow=True
    ),
}
TABLE_LISTS = ("schema/", "schema.json/")


@pytest.mark.parametrize("name", ALL_TABLES_REQUESTS)
def test_all_tables_connection_is_refused_unless_superuser(name, viewer):
    response = ALL_TABLES_REQUESTS[name](viewer)
    assert response.status_code == 403
    assert ALL_ROW not in response.content


@pytest.mark.parametrize("name", ALL_TABLES_REQUESTS)
def test_the_same_request_from_a_superuser_shows_the_row(name, superuser):
    """So the test above would see a leak."""
    response = ALL_TABLES_REQUESTS[name](superuser)
    assert response.status_code == 200
    assert ALL_ROW in response.content


def test_pages_that_show_a_saved_query_without_running_it(viewer, superuser):
    """They put the connection's table list in the page: refused, until a
    superuser's visit has cached that list. Then the SQL text is shown (as in
    the log), with no row and no table outside the study data."""
    pages = (f"play/?query_id={_saved()}", f"{_saved()}/?show=0")
    for page in pages:
        assert viewer.get(EXPLORER + page).status_code == 403
    superuser.get(EXPLORER + pages[0])
    for page in pages:
        response = viewer.get(EXPLORER + page)
        assert response.status_code == 200
        assert ALL_ROW not in response.content
        assert b"django_session" not in response.content


@pytest.mark.parametrize("page", TABLE_LISTS)
def test_table_list_of_the_all_tables_connection_is_refused(page, viewer):
    assert viewer.get(EXPLORER + page + str(_id(ALL))).status_code == 403


@pytest.mark.parametrize("page", TABLE_LISTS)
@pytest.mark.parametrize("alias", [STUDY, ALL])
def test_table_list_shows_study_data_only_also_from_the_cache(
    page, alias, superuser, viewer
):
    """The package caches the list per connection, for everyone. A superuser
    fills the cache; what it holds must be fit for anyone let into the page."""
    for client in (superuser, viewer):
        response = client.get(EXPLORER + page + str(_id(alias)))
        assert response.status_code == 200
        assert b"chatbot_conversation" in response.content
        for table in (b"auth_user", b"django_session", b"chatbot_surveyingesttoken"):
            assert table not in response.content


def test_all_tables_connection_gives_no_cursor_outside_a_superusers_request():
    with pytest.raises(PermissionDenied):
        connections[ALL].cursor()
    with _as_superuser(), connections[ALL].cursor() as cursor:
        cursor.execute(ALL_SQL)
    with pytest.raises(PermissionDenied):
        connections[ALL].cursor()


@pytest.mark.parametrize("alias", [None, ALL])
@pytest.mark.parametrize("delim", ["", "?delim=tab"])
def test_download_is_formula_safe(delim, alias, superuser):
    """The same rule as the admin's exports (FORMULA_START in chatbot/admin.py):
    text a spreadsheet would run gets an apostrophe; numbers stay numbers."""
    response = _download(
        superuser, "SELECT '=1+1' AS a, '@x' AS b, -5 AS n, 'plain' AS p", alias, delim
    )
    cells = response.content.decode("utf-8-sig").splitlines()[1]
    assert cells.replace("\t", ",") == "'=1+1,'@x,-5,plain"
    # No spreadsheet formats: xlsxwriter would write "=..." as a formula.
    assert [name for name, _ in settings.EXPLORER_DATA_EXPORTERS] == ["csv", "json"]


def test_every_page_opens(superuser):
    """urls.py leaves some of the package's pages out; none of the rest may
    need them."""
    pages = ("", "new/", "play/", "logs/", "favorites/", f"schema/{_id(STUDY)}")
    for page in pages:
        assert superuser.get(EXPLORER + page).status_code == 200, page


@pytest.mark.parametrize("alias", [STUDY, ALL])
@pytest.mark.parametrize("sql", WRITES)
def test_write_fails_on_both_connections(sql, alias):
    before = _rows()
    with _as_superuser(), pytest.raises(DatabaseError):
        connections[alias].cursor().execute(sql)
    assert _rows() == before


@pytest.mark.parametrize("alias", [STUDY, ALL])
def test_session_is_read_only_again_before_every_statement(alias):
    """Whatever the login may do. sqlparse sees a comment, so the page's
    blacklist passes it; MySQL runs what is inside /*! */."""
    with _as_superuser(), connections[alias].cursor() as cursor:
        cursor.execute(f"/*! {READ_WRITE} */")
        cursor.execute("SELECT @@transaction_read_only")
        assert cursor.fetchone() == (1,)


@pytest.mark.parametrize("sql", [*WRITES, READ_WRITE])
def test_page_refuses_writes_and_set(sql, superuser):
    before = _rows()
    response = _run(superuser, sql, ALL)
    assert b"failed the SQL blacklist" in response.content
    assert _rows() == before


def test_read_only_cannot_be_switched_off_inside_a_comment(superuser):
    """The switch must not last to the next query."""
    before = _rows()
    _run(superuser, f"/*! {READ_WRITE} */", ALL)
    _run(superuser, ALL_SQL, ALL)  # the switch only shows after a statement
    for sql in WRITES:
        page = _run(superuser, f"/*! {sql} */", ALL)
        assert b"READ ONLY transaction" in page.content
    assert _rows() == before


def test_a_second_statement_is_refused(superuser):
    """Otherwise the switch and a write could travel in one query."""
    before = _rows()
    response = _run(superuser, f"/*! {READ_WRITE} */; /*! {WRITES[0]} */", ALL)
    assert b"error in your SQL syntax" in response.content
    assert _rows() == before


def test_outbound_features_are_off(superuser):
    assert app_settings.EXPLORER_ENABLE_ANONYMOUS_STATS is False  # no phoning home
    assert not app_settings.ENABLE_TASKS  # snapshots, email
    assert not app_settings.EXPLORER_TOKEN_AUTH_ENABLED()
    assert settings.EXPLORER_CONNECTIONS == {"Study data": STUDY, "All tables": ALL}
    assert settings.EXPLORER_DEFAULT_CONNECTION == STUDY
    # Not mounted at all: the assistant would use the site's OPENAI_API_KEY,
    # the connection pages let any staff user add a database, and email_csv
    # would send a query's result away from the browser.
    for path in ("assistant/", "connections/", "connections/new/", "1/email_csv"):
        assert superuser.post(EXPLORER + path).status_code == 404
