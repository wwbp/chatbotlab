"""
The "Corpus export" admin page (chatbot.admin_corpus_export): a researcher
makes or revokes their personal export token, and copies the datasets.yaml
line that lets ckviz download a study.

Coverage:
  - who may open it: whoever may export a corpus (the endpoint's own rule);
    others get 403, anonymous users the login page; the front page lists it
    for the same people
  - a new token is on the page once, works on the endpoint, and is not on the
    page again; the page says until when it works
  - revoking ends the token at once
  - making and revoking are POSTs under CSRF protection
  - one ready-to-paste line per study: valid YAML that ckviz's own rules read
    back to a URL which, with the token, returns that study, whatever
    characters the study name holds
"""

import io
import json
import os
import re
import zipfile

import pytest
import yaml
from django.contrib.auth.models import Group, User
from django.test import Client
from django.utils.html import escape

from chatbot.models import ExportToken, Utterance

URL = "/api/admin/corpus-export/"
SITE = "https://bot.example.org"

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def site_url(settings):
    settings.SITE_URL = SITE


def _user(name, role):
    user = User.objects.create_user(name, f"{name}@example.org", is_staff=True)
    user.groups.add(Group.objects.get(name=role))
    return user


def _client(user):
    client = Client()
    client.force_login(user)
    return client


@pytest.fixture
def viewer():
    return _client(_user("vera", "Data viewer"))


@pytest.fixture
def make_study(make_conversation, make_bot):
    bot = make_bot()

    def _make(name, text):
        conversation = make_conversation(bot=bot, study_name=name)
        Utterance.objects.create(
            conversation=conversation, speaker_id="user", text=text
        )

    return _make


def _shown_token(response):
    shown = re.search(r'id="token">([^<]+)<', response.content.decode())
    return shown and shown.group(1)


def _download(token, query=""):
    return Client().get(
        "/api/export/corpus.zip" + query, HTTP_AUTHORIZATION=f"Bearer {token}"
    )


# ── Who may open it ──────────────────────────────────────────────────────────


def test_anonymous_and_non_staff_are_sent_to_login():
    participant = _client(User.objects.create_user("p"))

    for client in (Client(), participant):
        for response in (client.get(URL), client.post(URL, {"action": "new"})):
            assert response.status_code == 302
            assert response["Location"].startswith("/api/admin/login/")
    assert not ExportToken.objects.exists()


def test_staff_who_may_not_export_get_403():
    editor = _client(_user("ed", "Config editor"))

    assert editor.get(URL).status_code == 403
    assert editor.post(URL, {"action": "new"}).status_code == 403
    assert not ExportToken.objects.exists()


def test_front_page_lists_it_only_for_those_who_may_open_it(viewer):
    editor = _client(_user("ed", "Config editor"))

    assert URL in viewer.get("/api/admin/").content.decode()
    assert URL not in editor.get("/api/admin/").content.decode()


# ── The token ────────────────────────────────────────────────────────────────


def test_new_token_is_shown_once_and_works(viewer, make_study):
    make_study("stress", "hello")
    assert _shown_token(viewer.get(URL)) is None

    token = _shown_token(viewer.post(URL, {"action": "new"}))

    assert _download(token, "?study_name=stress").status_code == 200
    again = viewer.get(URL)
    assert _shown_token(again) is None
    assert token not in again.content.decode()
    expires = ExportToken.objects.get().expires_at
    assert f"{expires:%Y-%m-%d}" in again.content.decode()


def test_revoking_ends_the_token_at_once(viewer, make_study):
    make_study("stress", "hello")
    token = _shown_token(viewer.post(URL, {"action": "new"}))

    response = viewer.post(URL, {"action": "revoke"})

    assert response.status_code == 200
    assert not ExportToken.objects.exists()
    assert _download(token, "?study_name=stress").status_code == 401


def test_a_token_is_only_ever_made_by_a_csrf_checked_post():
    user = _user("vera", "Data viewer")
    client = Client(enforce_csrf_checks=True)
    client.force_login(user)

    assert client.post(URL, {"action": "new"}).status_code == 403
    client.get(URL + "?action=new")
    assert not ExportToken.objects.exists()


def test_one_users_page_never_touches_anothers_token(viewer):
    other = ExportToken.issue(_user("omar", "Data viewer"))

    viewer.post(URL, {"action": "new"})
    viewer.post(URL, {"action": "revoke"})

    assert ExportToken.objects.get().token_hash == ExportToken.hash(other)


# ── The datasets.yaml lines ──────────────────────────────────────────────────

AWKWARD = 'a "b" & $HOME/ü: {x}, #1 \\ %41'


def _ckviz_datasets(page):
    """The page's lines, read as ckviz reads datasets.yaml: environment
    variables filled in first, then YAML."""
    block = re.search(r'<pre id="datasets">(.*?)</pre>', page, re.DOTALL).group(1)
    text = block.replace("&quot;", '"').replace("&amp;", "&").replace("&#x27;", "'")
    assert escape(text) == block  # nothing else was escaped
    return yaml.safe_load(os.path.expandvars(text))


def test_each_study_has_a_line_ckviz_can_use(viewer, make_study, monkeypatch):
    make_study("stress", "from stress")
    make_study(AWKWARD, "from awkward")
    make_study(None, "from no name")
    token = _shown_token(viewer.post(URL, {"action": "new"}))
    monkeypatch.setenv("CHATBOTLAB_EXPORT_TOKEN", token)
    monkeypatch.setenv("HOME", "/wrong")  # a "$HOME" in a name must stay as it is

    datasets = _ckviz_datasets(viewer.get(URL).content.decode())

    assert len(datasets) == 3
    texts = set()
    for name, dataset in datasets.items():
        assert re.fullmatch(r"[a-z0-9-]+", name)
        assert set(dataset) == {"zip_url", "bearer", "sha256_header"}
        assert dataset["sha256_header"] == "X-Export-Sha256"
        assert dataset["bearer"] == token
        prefix = SITE + "/api/export/corpus.zip"
        assert dataset["zip_url"].startswith(prefix + "?")
        response = _download(dataset["bearer"], dataset["zip_url"][len(prefix) :])
        assert response.status_code == 200
        lines = zipfile.ZipFile(io.BytesIO(response.content)).read("utterances.jsonl")
        texts.add(json.loads(lines)["text"])
    assert texts == {"from stress", "from awkward", "from no name"}


def test_the_token_is_never_written_into_the_lines(viewer, make_study):
    make_study("stress", "hello")

    page = viewer.post(URL, {"action": "new"}).content.decode()

    block = re.search(r'<pre id="datasets">(.*?)</pre>', page, re.DOTALL).group(1)
    assert "${CHATBOTLAB_EXPORT_TOKEN}" in block
    assert "cbl_" not in block
