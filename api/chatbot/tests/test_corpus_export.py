"""
Personal export tokens (chatbot.models.ExportToken) and the endpoint ckviz
downloads a study from (chatbot.corpus_export): GET /api/export/corpus.zip
with "Authorization: Bearer <token>".

The endpoint hands confidential participant data to whoever holds a token, so
most of this is about refusing.

Coverage:
  - a token is long, is shown only when made, and only its SHA-256 is stored;
    making a new one ends the old one
  - a good token gets the study as a ConvoKit zip, with its SHA-256 in
    X-Export-Sha256 (ckviz rejects the download without it), not cacheable
  - only that study, and the same condition and date filters as the Studies page
  - 401, with one and the same answer, for: no header, another scheme, an
    unknown, expired or revoked token, and a token in the URL
  - a password change (by the user, by an admin, or written straight to the
    database) ends the token, with that same 401
  - 403 when the token's user may not export now: deactivated, no longer
    staff, role taken away, or only one of the two tables
  - 400 without a study, 404 for an unknown one, 405 for anything but GET
  - every answer to a known user is in the access log with the study; a
    refused token writes no row; the token itself is never recorded
  - too many requests from one address get 429
"""

import datetime as dt
import hashlib
import io
import json
import zipfile

import pytest
from django.contrib.auth.models import Group, Permission, User
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from chatbot import corpus_export
from chatbot.models import AccessLog, ExportToken, Utterance

URL = "/api/export/corpus.zip"

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def fresh_cache(settings):
    """The rate limit counts in the cache: start every test from zero."""
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def viewer():
    user = User.objects.create_user("vera", "vera@example.org", is_staff=True)
    user.groups.add(Group.objects.get(name="Data viewer"))
    return user


@pytest.fixture
def token(viewer):
    return ExportToken.issue(viewer)


@pytest.fixture
def studies(make_conversation, make_bot):
    """stress: a control chat of two messages and a treatment chat of one;
    sleep: one chat."""
    bot = make_bot(name="Sage")

    def chat(cid, study, condition, *messages):
        conversation = make_conversation(
            bot=bot,
            conversation_id=cid,
            participant_id=f"P_{cid}",
            study_name=study,
            user_group=condition,
        )
        for speaker_id, text in messages:
            Utterance.objects.create(
                conversation=conversation,
                speaker_id=speaker_id,
                bot_name="Sage" if speaker_id == "assistant" else None,
                text=text,
            )

    chat("R_c", "stress", "control", ("user", "hello"), ("assistant", "hi there"))
    chat("R_t", "stress", "treatment", ("user", "stress, treated"))
    chat("R_s", "sleep", "control", ("user", "sleep only"))


def _get(token=None, query="study_name=stress", **headers):
    if token is not None:
        headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    return Client().get(f"{URL}?{query}", **headers)


def _utterances(response):
    assert response.status_code == 200
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    return [json.loads(line) for line in archive.read("utterances.jsonl").splitlines()]


# ── The token ────────────────────────────────────────────────────────────────


def test_only_the_hash_of_a_token_is_stored(viewer):
    token = ExportToken.issue(viewer)

    assert len(token) >= 43  # 256 random bits
    row = ExportToken.objects.get(user=viewer)
    assert row.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert token not in json.dumps(
        list(ExportToken.objects.values()) + list(ExportToken.history.values()),
        default=str,
    )
    assert row.expires_at > timezone.now() + dt.timedelta(days=29)
    assert row.expires_at <= timezone.now() + dt.timedelta(days=30)


def test_a_new_token_ends_the_old_one(viewer, studies):
    old = ExportToken.issue(viewer)
    new = ExportToken.issue(viewer)

    assert old != new
    assert _get(old).status_code == 401
    assert _get(new).status_code == 200
    assert ExportToken.objects.count() == 1


# ── A good request ───────────────────────────────────────────────────────────


def test_good_token_gets_the_study_with_its_sha256(token, studies):
    response = _get(token)

    assert response.status_code == 200
    assert response["Content-Type"] == "application/zip"
    assert response["X-Export-Sha256"] == hashlib.sha256(response.content).hexdigest()
    assert response["Cache-Control"] == "no-store"
    rows = _utterances(response)
    assert [(u["conversation_id"], u["speaker"], u["text"]) for u in rows] == [
        ("R_c", "P_R_c", "hello"),
        ("R_c", "bot:Sage", "hi there"),
        ("R_t", "P_R_t", "stress, treated"),
    ]
    assert rows[1]["reply_to"] == rows[0]["id"]


def test_filters_are_those_of_the_studies_page(token, studies):
    rows = _utterances(_get(token, "study_name=stress&user_group=treatment"))
    assert [u["text"] for u in rows] == ["stress, treated"]

    assert (
        _get(token, "study_name=stress&started_time_to=2000-01-01").status_code == 404
    )


def test_bad_requests(token, studies):
    assert _get(token, "").status_code == 400
    assert _get(token, "study_name=stress&started_time_from=x").status_code == 400
    assert _get(token, "study_name=no+such+study").status_code == 404
    response = Client().post(
        URL + "?study_name=stress", HTTP_AUTHORIZATION=f"Bearer {token}"
    )
    assert response.status_code == 405


# ── Refusing a token ─────────────────────────────────────────────────────────


def test_every_bad_token_gets_the_same_401(viewer, token, studies):
    expired = User.objects.create_user("old", is_staff=True, is_superuser=True)
    expired_token = ExportToken.issue(expired)
    ExportToken.objects.filter(user=expired).update(
        expires_at=timezone.now() - dt.timedelta(seconds=1)
    )
    revoked = User.objects.create_user("gone", is_staff=True, is_superuser=True)
    revoked_token = ExportToken.issue(revoked)
    ExportToken.objects.filter(user=revoked).delete()

    refused = [
        _get(),
        _get(HTTP_AUTHORIZATION=f"Basic {token}"),
        _get(HTTP_AUTHORIZATION=f"Token {token}"),
        _get(HTTP_AUTHORIZATION="Bearer"),
        _get("not-a-token"),
        _get(token.upper()),
        _get(expired_token),
        _get(revoked_token),
        # A URL ends up in server logs and browser history: never read there.
        _get(query=f"study_name=stress&token={token}"),
        _get(query=f"study_name=stress&access_token={token}"),
    ]

    assert {r.status_code for r in refused} == {401}
    assert len({r.content for r in refused}) == 1
    assert all(r["WWW-Authenticate"] == "Bearer" for r in refused)
    assert all("X-Export-Sha256" not in r for r in refused)
    # Before the study is looked at: a stranger cannot learn which exist.
    assert _get("not-a-token", "study_name=no+such+study").status_code == 401
    assert _get("not-a-token", "").status_code == 401


def _deactivate(user):
    user.is_active = False


def _not_staff(user):
    user.is_staff = False


def _lose_role(user):
    user.groups.clear()


def _keep_one_table(user):
    user.groups.clear()
    user.user_permissions.add(Permission.objects.get(codename="view_conversation"))


@pytest.mark.parametrize(
    "change", [_deactivate, _not_staff, _lose_role, _keep_one_table]
)
def test_403_when_the_user_may_not_export_now(viewer, token, studies, change):
    assert _get(token).status_code == 200

    change(viewer)
    viewer.save()

    response = _get(token)
    assert response.status_code == 403
    assert b"hello" not in response.content
    # Still 403, not 404: what exists is not their business either.
    assert _get(token, "study_name=no+such+study").status_code == 403


def _set_password(user):
    user.set_password("a new passphrase 1")
    user.save()


def _admin_changes_password(user):
    admin = User.objects.create_superuser("root", "root@example.org", "pw")
    client = Client()
    client.force_login(admin)
    response = client.post(
        f"/api/admin/auth/user/{user.pk}/password/",
        {"password1": "a new passphrase 2", "password2": "a new passphrase 2"},
    )
    assert response.status_code == 302


def _raw_hash_write(user):
    # No signal and no save(): whatever writes the column, the token ends.
    User.objects.filter(pk=user.pk).update(password="!unusable")


@pytest.mark.parametrize(
    "change", [_set_password, _admin_changes_password, _raw_hash_write]
)
def test_a_password_change_ends_the_token(viewer, token, studies, change):
    """Someone who changes a password because it leaked expects everything
    made under the old one to stop working, as their sessions do."""
    assert _get(token).status_code == 200

    change(viewer)

    refused = _get(token)
    assert refused.status_code == 401
    assert refused.content == _get("not-a-token").content
    # A token made after the change works.
    viewer.refresh_from_db()
    assert _get(ExportToken.issue(viewer)).status_code == 200


def test_config_editor_gets_403(studies):
    editor = User.objects.create_user("ed", is_staff=True)
    editor.groups.add(Group.objects.get(name="Config editor"))

    assert _get(ExportToken.issue(editor)).status_code == 403


# ── The access log ───────────────────────────────────────────────────────────


def test_export_is_logged_with_the_user_and_the_study(viewer, token, studies):
    _get(token, "study_name=stress&user_group=control", REMOTE_ADDR="93.184.216.34")

    (entry,) = AccessLog.objects.all()
    assert (entry.user, entry.username) == (viewer, "vera")
    assert (entry.action, entry.method) == (AccessLog.Action.EXPORT, "GET")
    assert (entry.path, entry.status_code) == (URL, 200)
    assert entry.query == "study_name=stress&user_group=control"
    assert entry.ip == "93.184.216.34"


def test_refusals_of_a_known_user_are_logged_too(viewer, token, studies):
    _get(token, "study_name=no+such+study")
    viewer.groups.clear()
    _get(token)

    assert sorted(AccessLog.objects.values_list("status_code", flat=True)) == [403, 404]


def test_a_refused_token_writes_no_row_and_no_token_is_recorded(token, studies):
    _get("not-a-token")
    _get(token)

    assert AccessLog.objects.count() == 1
    assert token not in json.dumps(list(AccessLog.objects.values()), default=str)


# ── Rate limit ───────────────────────────────────────────────────────────────


def test_too_many_requests_from_one_address_get_429(token, studies, monkeypatch):
    monkeypatch.setattr(corpus_export, "REQUESTS_PER_MINUTE_PER_IP", 2)

    assert [_get(token).status_code for _ in range(3)] == [200, 200, 429]
    # Counted before the token is read, so guessing is slowed as well.
    assert _get("not-a-token").status_code == 429
    assert _get(token, REMOTE_ADDR="93.184.216.34").status_code == 200
