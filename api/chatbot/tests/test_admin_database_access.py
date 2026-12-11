"""
The "Database access" admin page (chatbot.admin_database_access): a researcher
registers an SSH key and an address, and gets a personal read-only MySQL login.

AWS is a FakeEC2 behind the real db_firewall (conftest.py); the MySQL logins
are real, so a password shown on the page is tried against the server. CREATE
USER commits, hence transaction=True.
"""

import re
import subprocess
from datetime import timedelta

import MySQLdb
import pytest
from botocore.exceptions import ClientError
from django.contrib.auth.models import Permission, User
from django.db import connection
from django.test import Client
from django.utils import timezone

from chatbot.models import AccessLog, DatabaseAccess
from chatbot.tests.conftest import RIGHT, connect_as, mysql_logins

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "mysql", reason="needs MySQL or MariaDB"),
    pytest.mark.usefixtures("real_logins"),
]

URL = "/api/admin/database-access/"
HOME = "93.184.216.34"
OFFICE = "151.101.1.69"


def _user(name="ada", superuser=True, right=False, perms=()):
    user = User.objects.create_user(
        name, f"{name}@example.org", is_staff=True, is_superuser=superuser
    )
    codenames = [*perms, RIGHT] if right else perms
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    return user


def _client(user):
    client = Client()
    client.force_login(user)
    return client


@pytest.fixture
def key(ssh_keygen):
    return ssh_keygen("-t", "ed25519", "-C", "ada@laptop")


def _save(client, key, ip=HOME):
    return client.post(URL, {"action": "save", "public_key": key, "ip": ip})


def _password(response):
    shown = re.search(r'id="password">([^<]+)<', response.content.decode())
    return shown and shown.group(1)


def _can_read(login, password, table="chatbot_conversation"):
    try:
        conn = connect_as(login, password)
    except MySQLdb.OperationalError:
        return False
    try:
        conn.cursor().execute(f"SELECT COUNT(*) FROM {table}")
        return True
    except MySQLdb.OperationalError:
        return False
    finally:
        conn.close()


# ── Who may open it ──────────────────────────────────────────────────────────


def test_anonymous_and_non_staff_are_sent_to_login(firewall, key):
    participant = _client(User.objects.create_user("p"))

    for client in (Client(), participant):
        for response in (client.get(URL), _save(client, key)):
            assert response.status_code == 302
            assert response["Location"].startswith("/api/admin/login/")
    assert not DatabaseAccess.objects.exists()
    assert not firewall.rules


def test_staff_without_the_right_get_403(firewall, key):
    client = _client(_user(superuser=False, perms=["view_conversation"]))

    assert client.get(URL).status_code == 403
    assert _save(client, key).status_code == 403
    assert not DatabaseAccess.objects.exists()
    assert not firewall.rules
    assert not mysql_logins()


def test_front_page_lists_it_only_for_those_who_may_open_it(firewall):
    holder = _client(_user("holder", superuser=False, right=True))
    other = _client(_user("other", superuser=False, perms=["view_conversation"]))

    assert URL in holder.get("/api/admin/").content.decode()
    assert URL not in other.get("/api/admin/").content.decode()


# ── Switched off ─────────────────────────────────────────────────────────────


def test_without_a_bastion_the_page_says_so_and_calls_nothing(monkeypatch, key):
    monkeypatch.delenv("DB_BASTION_SECURITY_GROUP_ID", raising=False)

    def no_aws():
        raise AssertionError("AWS was called")

    monkeypatch.setattr("chatbot.services.db_firewall._client", no_aws)
    client = _client(_user())

    for response in (client.get(URL), _save(client, key)):
        html = response.content.decode()
        assert response.status_code == 200
        assert "not set up on this deployment" in html
        assert "<form" not in html.split('id="content-main"')[1]
    assert not DatabaseAccess.objects.exists()
    assert not mysql_logins()


# ── The page ─────────────────────────────────────────────────────────────────


def test_page_offers_the_form_with_the_visitors_address(firewall, monkeypatch):
    monkeypatch.setenv("DB_BASTION_HOST", "bastion.example.org")

    response = _client(_user()).get(URL, HTTP_X_FORWARDED_FOR=f"{HOME}, 3.172.0.1")
    html = response.content.decode()

    assert response.status_code == 200
    assert response.context["form"]["ip"].value() == HOME
    assert 'name="public_key"' in html
    assert "csrfmiddlewaretoken" in html
    assert "bastion.example.org" in html
    assert "tunnel" in html
    assert connection.settings_dict["HOST"] in html
    # MySQL 8.4 refuses a password over an unencrypted connection unless the
    # tool fetches the server's key, which most tools will not do unasked
    # ("RSA public key is not available client side"). SSL in the tool avoids it.
    assert "SSL" in html
    assert "allowPublicKeyRetrieval" in html


def test_post_without_a_csrf_token_is_refused(firewall, key):
    client = Client(enforce_csrf_checks=True)
    client.force_login(_user())

    assert _save(client, key).status_code == 403
    assert not DatabaseAccess.objects.exists()


# ── Saving ───────────────────────────────────────────────────────────────────


def test_first_save_opens_the_firewall_and_shows_a_working_password_once(
    firewall, key, tmp_path
):
    user = _user()
    client = _client(user)

    response = _save(client, key + "\n")

    assert response.status_code == 200
    access = DatabaseAccess.objects.get(user=user)
    assert access.public_key == " ".join(key.split(" ")[:2])
    assert access.ip == HOME
    assert abs(access.expires_at - (timezone.now() + timedelta(days=30))) < timedelta(
        minutes=1
    )
    label = firewall.rules[HOME]
    assert "ada" in label
    assert access.expires_at.strftime("%Y-%m-%d") in label
    password = _password(response)
    assert _can_read(access.login_name, password)
    html = response.content.decode()
    assert access.login_name in html
    fingerprint = subprocess.run(
        ["ssh-keygen", "-lf", str(tmp_path / "key.pub")],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()[1]
    assert fingerprint in html
    assert access.public_key not in html.split("<textarea")[0]

    # Shown once: not on the next page, and never in what the server keeps.
    assert password not in client.get(URL).content.decode()
    assert not any(
        password in f"{row.path}{row.query}" for row in AccessLog.objects.all()
    )
    assert list(
        AccessLog.objects.filter(path=URL).values_list("action", flat=True)
    ) == [
        "view",
        "change",
    ]


def test_login_reads_only_the_tables_the_user_may_export(firewall, key):
    user = _user(
        superuser=False, right=True, perms=["view_conversation", "view_keystroke"]
    )

    password = _password(_save(_client(user), key))

    login = user.database_access.login_name
    assert _can_read(login, password, "chatbot_conversation")
    assert _can_read(login, password, "chatbot_keystroke")
    assert not _can_read(login, password, "chatbot_utterance")
    assert not _can_read(login, password, "chatbot_bot")
    assert not _can_read(login, password, "auth_user")


def test_user_who_may_export_nothing_gets_no_login(firewall, key):
    client = _client(_user(superuser=False, right=True))

    response = _save(client, key)

    assert response.status_code == 200
    assert "may not export any table" in response.content.decode()
    assert not DatabaseAccess.objects.exists()
    assert not firewall.rules
    assert not mysql_logins()


def test_saving_again_renews_and_keeps_the_password(firewall, key, ssh_keygen):
    user = _user()
    client = _client(user)
    password = _password(_save(client, key))
    DatabaseAccess.objects.update(expires_at=timezone.now() + timedelta(days=1))
    new_key = ssh_keygen("-t", "ed25519")

    response = _save(client, new_key)

    access = DatabaseAccess.objects.get(user=user)
    assert access.public_key == " ".join(new_key.split(" ")[:2])
    assert access.expires_at > timezone.now() + timedelta(days=29)
    assert _password(response) is None
    assert _can_read(access.login_name, password)


def test_changing_the_address_closes_the_old_one(firewall, key):
    client = _client(_user())
    _save(client, key, HOME)

    _save(client, key, OFFICE)

    assert set(firewall.rules) == {OFFICE}
    assert DatabaseAccess.objects.get().ip == OFFICE


def test_old_address_stays_open_while_another_active_user_has_it(
    firewall, key, make_access
):
    make_access("grace", ip=HOME)
    client = _client(_user())
    _save(client, key, HOME)

    _save(client, key, OFFICE)

    assert set(firewall.rules) == {HOME, OFFICE}


def test_old_address_closes_when_the_other_user_on_it_has_expired(
    firewall, key, make_access
):
    make_access("grace", ip=HOME, expires_at=timezone.now() - timedelta(days=1))
    client = _client(_user())
    _save(client, key, HOME)

    _save(client, key, OFFICE)

    assert set(firewall.rules) == {OFFICE}


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"public_key": "-----BEGIN OPENSSH PRIVATE KEY-----\nb3Bl\n"}, "public_key"),
        ({"public_key": 'command="/bin/sh" ssh-ed25519 AAAA'}, "public_key"),
        ({"public_key": ""}, "public_key"),
        ({"ip": "10.0.0.8"}, "ip"),
        ({"ip": "127.0.0.1"}, "ip"),
        ({"ip": "93.184.216.0/24"}, "ip"),
        ({"ip": "2001:4860:4860::8888"}, "ip"),
    ],
)
def test_bad_key_or_address_is_a_form_error_and_changes_nothing(
    firewall, key, change, field
):
    client = _client(_user())
    data = {"action": "save", "public_key": key, "ip": HOME, **change}

    response = client.post(URL, data)

    assert response.status_code == 200
    assert list(response.context["form"].errors) == [field]
    assert not DatabaseAccess.objects.exists()
    assert not firewall.rules
    assert not mysql_logins()


def test_bad_address_on_a_later_save_keeps_the_record_as_it_was(firewall, key):
    client = _client(_user())
    _save(client, key, HOME)

    response = _save(client, key, "10.0.0.8")

    assert list(response.context["form"].errors) == ["ip"]
    assert DatabaseAccess.objects.get().ip == HOME
    assert response.context["access"].ip == HOME
    assert set(firewall.rules) == {HOME}


# ── New password, remove ─────────────────────────────────────────────────────


def test_new_password_replaces_the_old_one(firewall, key):
    client = _client(_user())
    old = _password(_save(client, key))
    login = DatabaseAccess.objects.get().login_name

    response = client.post(URL, {"action": "new_password"})

    new = _password(response)
    assert new != old
    assert _can_read(login, new)
    assert not _can_read(login, old)
    assert new not in client.get(URL).content.decode()


def test_new_password_without_a_record_makes_no_login(firewall):
    response = _client(_user()).post(URL, {"action": "new_password"})

    assert response.status_code == 200
    assert _password(response) is None
    assert not mysql_logins()


def test_remove_closes_the_address_drops_the_login_and_deletes_the_record(
    firewall, key
):
    client = _client(_user())
    password = _password(_save(client, key))
    login = DatabaseAccess.objects.get().login_name

    response = client.post(URL, {"action": "remove"})

    assert response.status_code == 200
    assert not DatabaseAccess.objects.exists()
    assert not firewall.rules
    assert not _can_read(login, password)
    assert not mysql_logins()


def test_remove_leaves_an_address_another_active_user_has(firewall, key, make_access):
    make_access("grace", ip=HOME)
    client = _client(_user())
    _save(client, key, HOME)

    client.post(URL, {"action": "remove"})

    assert set(firewall.rules) == {HOME}
    assert list(DatabaseAccess.objects.values_list("user__username", flat=True)) == [
        "grace"
    ]


# ── AWS says no ──────────────────────────────────────────────────────────────


def test_aws_error_is_shown_and_a_second_click_completes_the_save(firewall, key):
    client = _client(_user())
    firewall.error = ClientError(
        {"Error": {"Code": "UnauthorizedOperation", "Message": "no"}},
        "AuthorizeSecurityGroupIngress",
    )

    response = _save(client, key)

    assert response.status_code == 200
    assert "UnauthorizedOperation" in response.content.decode()
    assert _password(response) is None
    assert not DatabaseAccess.objects.exists()
    assert not mysql_logins()

    firewall.error = None
    response = _save(client, key)

    access = DatabaseAccess.objects.get()
    assert set(firewall.rules) == {HOME}
    assert _can_read(access.login_name, _password(response))


def test_aws_error_on_remove_keeps_the_record_for_another_try(firewall, key):
    client = _client(_user())
    _save(client, key)
    firewall.error = ClientError(
        {"Error": {"Code": "RequestLimitExceeded", "Message": "slow down"}},
        "RevokeSecurityGroupIngress",
    )

    response = client.post(URL, {"action": "remove"})

    assert response.status_code == 200
    assert "RequestLimitExceeded" in response.content.decode()
    assert DatabaseAccess.objects.exists()

    firewall.error = None
    client.post(URL, {"action": "remove"})

    assert not DatabaseAccess.objects.exists()
    assert not firewall.rules
    assert not mysql_logins()


# ── What a renewal must not carry over ───────────────────────────────────────


def _lose(user, *codenames):
    user.user_permissions.remove(*Permission.objects.filter(codename__in=codenames))


def test_saving_again_takes_away_tables_the_user_may_no_longer_export(firewall, key):
    user = _user(
        superuser=False, right=True, perms=["view_conversation", "view_keystroke"]
    )
    client = _client(user)
    password = _password(_save(client, key))
    login = user.database_access.login_name
    _lose(user, "view_keystroke")

    response = _save(client, key)

    assert _password(response) is None
    assert _can_read(login, password, "chatbot_conversation")
    assert not _can_read(login, password, "chatbot_keystroke")


@pytest.mark.parametrize("action", ["save", "new_password"])
def test_with_nothing_left_to_export_the_access_is_removed(firewall, key, action):
    user = _user(superuser=False, right=True, perms=["view_conversation"])
    client = _client(user)
    password = _password(_save(client, key))
    login = user.database_access.login_name
    _lose(user, "view_conversation")

    response = client.post(URL, {"action": action, "public_key": key, "ip": HOME})

    assert "may not export any table" in response.content.decode()
    assert _password(response) is None
    assert not _can_read(login, password)
    assert not mysql_logins()
    assert not DatabaseAccess.objects.exists()
    assert not firewall.rules


def test_renewal_that_cannot_fix_the_grants_renews_nothing(firewall, key, monkeypatch):
    client = _client(_user())
    _save(client, key)
    DatabaseAccess.objects.update(expires_at=timezone.now() + timedelta(days=1))
    firewall.rules.clear()

    def broken(*args):
        raise RuntimeError("no grants today")

    monkeypatch.setattr("chatbot.services.db_logins.set_tables", broken)

    with pytest.raises(RuntimeError):
        _save(client, key)

    assert DatabaseAccess.objects.get().expires_at < timezone.now() + timedelta(days=2)
    assert not firewall.rules


def test_new_password_is_refused_once_the_access_has_expired(firewall, key):
    client = _client(_user())
    old = _password(_save(client, key))
    login = DatabaseAccess.objects.get().login_name
    DatabaseAccess.objects.update(expires_at=timezone.now() - timedelta(minutes=1))

    response = client.post(URL, {"action": "new_password"})

    assert response.status_code == 200
    assert "save again" in response.content.decode()
    assert _password(response) is None
    assert _can_read(login, old)  # the login was not touched

    # Saving goes through the checks again; then a new password is allowed.
    _save(client, key)
    assert _password(client.post(URL, {"action": "new_password"}))


# ── A failure after the firewall was opened ──────────────────────────────────


@pytest.fixture
def fail(monkeypatch, firewall):
    """Make a step of the save fail, once the firewall has let `ip` in."""

    def _fail(target, ip):
        def broken(*args, **kwargs):
            assert ip in firewall.rules
            raise RuntimeError("it broke")

        monkeypatch.setattr(target, broken)

    return _fail


@pytest.mark.parametrize(
    "step",
    ["chatbot.services.db_logins.create_login", "chatbot.models.DatabaseAccess.save"],
)
def test_first_save_that_fails_closes_the_address_it_opened(firewall, key, fail, step):
    client = _client(_user())
    fail(step, HOME)

    with pytest.raises(RuntimeError):
        _save(client, key)

    assert not firewall.rules
    assert not DatabaseAccess.objects.exists()
    assert not mysql_logins()


def test_failed_change_of_address_closes_the_new_address(firewall, key, fail):
    client = _client(_user())
    _save(client, key, HOME)
    fail("chatbot.models.DatabaseAccess.save", OFFICE)

    with pytest.raises(RuntimeError):
        _save(client, key, OFFICE)

    assert OFFICE not in firewall.rules
    assert DatabaseAccess.objects.get().ip == HOME


def test_failed_renewal_leaves_the_records_own_address_open(firewall, key, fail):
    client = _client(_user())
    _save(client, key, HOME)
    fail("chatbot.models.DatabaseAccess.save", HOME)

    with pytest.raises(RuntimeError):
        _save(client, key, HOME)

    assert set(firewall.rules) == {HOME}


def test_failed_save_leaves_an_address_another_active_user_has(
    firewall, key, fail, make_access
):
    make_access("grace", ip=HOME)
    firewall.rules[HOME] = "grace"
    client = _client(_user())
    fail("chatbot.services.db_logins.create_login", HOME)

    with pytest.raises(RuntimeError):
        _save(client, key, HOME)

    assert set(firewall.rules) == {HOME}


# ── The user is deleted ──────────────────────────────────────────────────────


def test_deleting_the_user_drops_the_login_and_closes_the_address(firewall, key):
    user = _user("grace")
    _save(_client(user), key)
    assert firewall.rules
    assert mysql_logins()

    user.delete()

    assert not firewall.rules
    assert not mysql_logins()


def test_deleting_the_user_on_the_admin_page_does_the_same(firewall, key):
    user = _user("grace")
    _save(_client(user), key)

    response = _client(_user()).post(
        f"/api/admin/auth/user/{user.pk}/delete/", {"post": "yes"}
    )

    assert response.status_code == 302
    assert not User.objects.filter(pk=user.pk).exists()
    assert not firewall.rules
    assert not mysql_logins()


def test_user_is_not_deleted_while_the_address_cannot_be_closed(firewall, key):
    user = _user("grace")
    _save(_client(user), key)
    firewall.error = ClientError(
        {"Error": {"Code": "RequestLimitExceeded", "Message": "slow down"}},
        "RevokeSecurityGroupIngress",
    )

    with pytest.raises(ClientError):
        user.delete()

    # Nothing is left that no record stands for: all of it is still there.
    assert DatabaseAccess.objects.filter(user=user).exists()
    assert mysql_logins()
