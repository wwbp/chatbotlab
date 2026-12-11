"""
manage.py expire_database_access: take away what an expired, deactivated or
demoted user's Database access left behind (firewall rule, MySQL login,
record), and close any address on the bastion no active record uses.

AWS is a FakeEC2 behind the real db_firewall; the MySQL logins are real.
"""

from datetime import timedelta
from io import StringIO

import pytest
from botocore.exceptions import ClientError
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.db import connection
from django.utils import timezone

from chatbot.models import DatabaseAccess
from chatbot.services.db_logins import create_login
from chatbot.tests.conftest import RIGHT, mysql_logins

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "mysql", reason="needs MySQL or MariaDB"),
    pytest.mark.usefixtures("real_logins"),
]

HOME = "93.184.216.34"
OFFICE = "151.101.1.69"
YESTERDAY = timedelta(days=-1)


@pytest.fixture
def grant(make_access, firewall):
    """Factory: a record with its firewall rule and MySQL login, as the page
    leaves them."""

    def _grant(username, ip, expires_in=timedelta(days=1)):
        access = make_access(username, ip=ip, expires_at=timezone.now() + expires_in)
        firewall.rules.setdefault(ip, username)
        create_login(access.login_name, ["chatbot_conversation"])
        return access

    return _grant


def _run(*args):
    out = StringIO()
    call_command("expire_database_access", *args, stdout=out)
    return out.getvalue()


def _usernames():
    return set(DatabaseAccess.objects.values_list("user__username", flat=True))


def test_expired_access_is_removed_and_active_access_is_left_alone(grant, firewall):
    gone = grant("ada", HOME, expires_in=YESTERDAY)
    kept = grant("grace", OFFICE)

    output = _run()

    assert _usernames() == {"grace"}
    assert set(firewall.rules) == {OFFICE}
    assert mysql_logins() == {kept.login_name}
    assert "ada" in output
    assert HOME in output
    assert gone.login_name in output
    assert "grace" not in output
    assert OFFICE not in output
    # Names and addresses, but never a key.
    assert gone.public_key.split()[1] not in output


def test_deactivated_users_access_is_removed(grant, firewall):
    user = grant("ada", HOME).user
    user.is_active = False
    user.save()

    _run()

    assert not DatabaseAccess.objects.exists()
    assert not firewall.rules
    assert not mysql_logins()


def test_access_of_a_user_who_lost_the_right_is_removed(grant, firewall):
    grant("ada", HOME).user.user_permissions.remove(
        Permission.objects.get(codename=RIGHT)
    )

    _run()

    assert not DatabaseAccess.objects.exists()
    assert not firewall.rules
    assert not mysql_logins()


def test_address_stays_open_while_an_active_user_has_it(grant, firewall):
    grant("ada", HOME, expires_in=YESTERDAY)
    kept = grant("grace", HOME)

    output = _run()

    assert _usernames() == {"grace"}
    assert set(firewall.rules) == {HOME}
    assert mysql_logins() == {kept.login_name}
    assert "ada" in output


def test_address_two_expired_users_shared_is_closed(grant, firewall):
    grant("ada", HOME, expires_in=YESTERDAY)
    grant("grace", HOME, expires_in=YESTERDAY)

    _run()

    assert not DatabaseAccess.objects.exists()
    assert not firewall.rules
    assert not mysql_logins()


def test_address_no_active_record_uses_is_closed(grant, firewall):
    grant("grace", OFFICE)
    firewall.rules[HOME] = "left behind"

    output = _run()

    assert set(firewall.rules) == {OFFICE}
    assert HOME in output
    assert _usernames() == {"grace"}


def test_login_no_active_record_stands_for_is_dropped(grant, firewall):
    kept = grant("grace", OFFICE)
    create_login("dbx_u999999", ["chatbot_conversation"])

    output = _run()

    assert mysql_logins() == {kept.login_name}
    assert "dbx_u999999" in output
    assert kept.login_name not in output


def test_active_login_made_for_any_address_is_moved_to_the_bastions(
    grant, firewall, monkeypatch
):
    kept = grant("grace", OFFICE)
    monkeypatch.setenv("DB_BASTION_PRIVATE_IP", "10.0.1.5")

    output = _run()

    with connection.cursor() as cursor:
        cursor.execute("SELECT User, Host FROM mysql.user WHERE User LIKE 'dbx%'")
        assert cursor.fetchall() == ((kept.login_name, "10.0.1.5"),)
    assert kept.login_name in output
    assert _run() == ""


def test_move_logins_moves_every_login_and_does_nothing_else(
    grant, firewall, monkeypatch
):
    # As at start-up: the database only, so AWS cannot hold the server up.
    kept = grant("grace", OFFICE)
    expired = grant("ada", HOME, expires_in=YESTERDAY)
    monkeypatch.setenv("DB_BASTION_PRIVATE_IP", "10.0.1.5")
    firewall.error = AssertionError("AWS was called")

    output = _run("--move-logins")

    with connection.cursor() as cursor:
        cursor.execute("SELECT Host FROM mysql.user WHERE User LIKE 'dbx%'")
        assert set(cursor.fetchall()) == {("10.0.1.5",)}
    assert kept.login_name in output
    assert expired.login_name in output
    assert _usernames() == {"ada", "grace"}
    assert _run("--move-logins") == ""


def test_running_again_changes_and_prints_nothing(grant, firewall):
    grant("ada", HOME, expires_in=YESTERDAY)
    grant("grace", OFFICE)
    _run()

    assert _run() == ""
    assert _usernames() == {"grace"}
    assert set(firewall.rules) == {OFFICE}


def test_without_a_bastion_it_does_nothing_and_succeeds(make_access, monkeypatch):
    monkeypatch.delenv("DB_BASTION_SECURITY_GROUP_ID", raising=False)

    def no_aws():
        raise AssertionError("AWS was called")

    monkeypatch.setattr("chatbot.services.db_firewall._client", no_aws)
    make_access("ada", ip=HOME, expires_at=timezone.now() + YESTERDAY)

    output = _run()

    assert "not set up" in output
    assert _usernames() == {"ada"}


def test_aws_error_fails_the_run_and_the_next_run_finishes(grant, firewall):
    grant("ada", HOME, expires_in=YESTERDAY)
    firewall.error = ClientError(
        {"Error": {"Code": "RequestLimitExceeded", "Message": "slow down"}},
        "RevokeSecurityGroupIngress",
    )

    with pytest.raises(ClientError):
        _run()
    assert _usernames() == {"ada"}

    firewall.error = None
    _run()

    assert not DatabaseAccess.objects.exists()
    assert not firewall.rules
    assert not mysql_logins()
