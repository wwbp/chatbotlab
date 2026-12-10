"""
GET /api/db-access/keys/: the SSH public keys the database bastion trusts.

The bastion's sshd fetches this at every sign-in, without credentials, and
keeps only the lines that look like a key. The path is fixed: the bastion
already calls it.
"""

import re
from datetime import timedelta

import pytest
from django.contrib.auth.models import Permission
from django.utils import timezone

from chatbot.models import AccessLog
from chatbot.tests.conftest import RIGHT

pytestmark = pytest.mark.django_db

URL = "/api/db-access/keys/"
# The bastion's own filter.
BASTION_LINE = re.compile(
    r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)) [A-Za-z0-9+/=]+$"
)


def test_no_records_gives_an_empty_plain_text_body(client):
    response = client.get(URL)

    assert response.status_code == 200
    assert response.content == b""
    assert response["Content-Type"].startswith("text/plain")
    assert response["Cache-Control"] == "no-store"


def test_only_active_keys_are_listed_one_per_line(client, make_access):
    ada = make_access("ada")
    grace = make_access("grace")
    make_access("expired", expires_at=timezone.now() - timedelta(minutes=1))
    deactivated = make_access("deactivated").user
    deactivated.is_active = False
    deactivated.save()
    make_access("demoted").user.user_permissions.remove(
        Permission.objects.get(codename=RIGHT)
    )

    response = client.get(URL)
    body = response.content.decode()

    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    assert body.endswith("\n")
    lines = body.splitlines()
    assert sorted(lines) == sorted([ada.public_key, grace.public_key])
    assert all(BASTION_LINE.match(line) for line in lines)
    for user in (ada.user, grace.user):
        assert user.username not in body
        assert user.email not in body
    assert ada.ip not in body


def test_the_bastion_polling_is_not_written_to_the_access_log(client, make_access):
    make_access()

    client.get(URL)

    assert not AccessLog.objects.exists()


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_other_methods_are_refused(client, make_access, method):
    make_access()

    response = getattr(client, method)(URL)

    assert response.status_code == 405
    assert response.content == b""
