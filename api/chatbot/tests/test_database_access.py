"""
DatabaseAccess: a researcher's SSH key and address for the database bastion.

active() is what the bastion is served, so losing the right in any way must
take a record out of it without anyone touching the record.
"""

import re
from datetime import timedelta

import pytest
from django.contrib.auth.models import Group, Permission, User
from django.core.exceptions import ValidationError
from django.utils import timezone

from chatbot.models import DatabaseAccess

pytestmark = pytest.mark.django_db


def _right():
    return Permission.objects.get(
        content_type__app_label="chatbot", codename="use_database_access"
    )


@pytest.fixture
def make_access(ssh_keygen):
    """Factory: a user holding the right, with a record that expires tomorrow."""
    key = " ".join(ssh_keygen("-t", "ed25519").split(" ")[:2])

    def _make(username="ada", **kwargs):
        user = User.objects.create_user(username, f"{username}@example.org")
        user.user_permissions.add(_right())
        defaults = {
            "public_key": key,
            "ip": "203.0.113.7",
            "expires_at": timezone.now() + timedelta(days=1),
        }
        return DatabaseAccess.objects.create(user=user, **{**defaults, **kwargs})

    return _make


def test_active_holds_a_current_record(make_access):
    access = make_access()

    assert list(DatabaseAccess.objects.active()) == [access]
    assert access.user.database_access == access
    assert access.history.count() == 1


def test_expired_record_is_not_active(make_access):
    make_access(expires_at=timezone.now() - timedelta(seconds=1))

    assert not DatabaseAccess.objects.active().exists()


def test_deactivated_user_is_not_active(make_access):
    user = make_access().user
    user.is_active = False
    user.save()

    assert not DatabaseAccess.objects.active().exists()


def test_user_who_lost_the_right_is_not_active(make_access):
    make_access().user.user_permissions.remove(_right())

    assert not DatabaseAccess.objects.active().exists()


def test_right_held_through_a_group_counts(make_access):
    access = make_access()
    access.user.user_permissions.remove(_right())
    group = Group.objects.create(name="database users")
    group.permissions.add(_right())
    access.user.groups.add(group)

    assert list(DatabaseAccess.objects.active()) == [access]

    access.user.groups.remove(group)
    assert not DatabaseAccess.objects.active().exists()


def test_superuser_counts_without_being_given_the_right(make_access):
    access = make_access()
    access.user.user_permissions.remove(_right())
    User.objects.filter(pk=access.user.pk).update(is_superuser=True)

    assert list(DatabaseAccess.objects.active()) == [access]


def test_only_the_active_ones_are_returned(make_access):
    make_access("expired", expires_at=timezone.now() - timedelta(days=1))
    current = make_access("current")

    assert list(DatabaseAccess.objects.active()) == [current]


def test_login_name_fits_the_mysql_login_pattern(make_access):
    access = make_access()

    assert access.login_name == f"dbx_u{access.user_id}"
    # db_logins.USERNAME, spelled out: that module is not on this branch yet.
    assert re.fullmatch(r"dbx_[a-z0-9_]{1,24}", access.login_name)
    assert re.fullmatch(r"dbx_[a-z0-9_]{1,24}", f"dbx_u{2**63 - 1}")  # BigAutoField


def test_cleaning_normalises_the_key(make_access):
    access = make_access()
    access.public_key += " ada@laptop\n"

    access.full_clean()

    assert access.public_key.count(" ") == 1
    assert not access.public_key.endswith("\n")


@pytest.mark.parametrize(
    "change",
    [
        {"public_key": "-----BEGIN OPENSSH PRIVATE KEY-----\nb3Bl\n"},
        {"public_key": 'command="/bin/sh" ssh-ed25519 AAAA'},
        {"ip": "2001:db8::1"},
        {"ip": "203.0.113.0/24"},
    ],
)
def test_bad_key_or_address_does_not_pass_cleaning(make_access, change):
    access = make_access()
    (field,) = change
    setattr(access, field, change[field])

    with pytest.raises(ValidationError) as error:
        access.full_clean()
    assert list(error.value.message_dict) == [field]
