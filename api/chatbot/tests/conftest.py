"""
Shared pytest fixtures for all chatbot tests.

Conventions:
  - `db_models`: autouse — ensures default AI models exist in test DB.
  - `mock_llm`: opt-in — patches engine factory + Kani so no real API calls are made.
  - `make_bot` / `make_conversation`: lightweight factory fixtures.
"""

import subprocess
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import MySQLdb
import pytest
from django.contrib.auth.models import Permission, User
from django.db import connection
from django.utils import timezone

from chatbot.models import Bot, Conversation, DatabaseAccess, Model

RIGHT = "use_database_access"


@pytest.fixture
def db_models(db):
    """Ensure default providers and models exist. Request this explicitly in tests that need it."""
    Model.get_or_create_default_models()


@pytest.fixture
def openai_model(db_models):
    # The name is historical: the default test model is the app's default, on Bedrock.
    return Model.objects.get(
        provider__name="Bedrock", model_id="us.anthropic.claude-haiku-5-5"
    )


@pytest.fixture
def make_bot(openai_model):
    """Factory: create a minimal Bot. Keyword args override defaults."""
    created = []

    def _make(**kwargs):
        defaults = {
            "name": f"bot_{uuid.uuid4().hex[:8]}",
            "prompt": "You are a test assistant.",
            "ai_model": openai_model,
        }
        defaults.update(kwargs)
        bot = Bot.objects.create(**defaults)
        created.append(bot)
        return bot

    yield _make

    for b in created:
        # A bot with conversations can't be deleted (Bot.delete); tests that
        # start conversations through the views leave some behind.
        Conversation.objects.filter(bot_name=b.name).delete()
        b.delete()


@pytest.fixture
def make_conversation(make_bot):
    """Factory: create a Conversation (creates a bot if not provided)."""
    created = []

    def _make(bot=None, **kwargs):
        if bot is None:
            bot = make_bot()
        defaults = {
            "conversation_id": f"conv_{uuid.uuid4().hex[:8]}",
            "bot_name": bot.name,
            "participant_id": "p001",
        }
        defaults.update(kwargs)
        conv = Conversation.objects.create(**defaults)
        created.append(conv)
        return conv

    yield _make

    for c in created:
        c.delete()


@pytest.fixture
def mock_llm():
    """
    Patches the LLM engine factory and Kani class so no real API calls are made.

    Usage:
        def test_something(mock_llm):
            mock_llm.response = "Custom reply."
            # run chat round ...

    The fixture yields an object with a `response` attribute you can set.
    """
    controller = MagicMock()
    controller.response = "Mock LLM response."

    mock_kani = AsyncMock()

    async def _full_round(query, **kwargs):
        msg = MagicMock()
        msg.text = controller.response
        yield msg

    mock_kani.full_round = _full_round

    with (
        patch(
            "chatbot.services.runchat.get_or_create_engine_from_model",
            return_value=MagicMock(),
        ),
        patch("chatbot.services.runchat.Kani", return_value=mock_kani),
    ):
        yield controller


@pytest.fixture
def ssh_keygen(tmp_path):
    """Factory: make a real key pair with ssh-keygen; returns the public key line."""

    def _make(*args):
        for old in tmp_path.glob("key*"):
            old.unlink()
        subprocess.run(
            ["ssh-keygen", "-q", "-N", "", "-f", str(tmp_path / "key"), *args],
            check=True,
        )
        return (tmp_path / "key.pub").read_text().strip()

    return _make


@pytest.fixture
def make_access(db, ssh_keygen):
    """Factory: a user holding the right, with a record that expires tomorrow."""

    def _make(username="ada", **kwargs):
        user = User.objects.create_user(username, f"{username}@example.org")
        user.user_permissions.add(Permission.objects.get(codename=RIGHT))
        defaults = {
            "public_key": " ".join(ssh_keygen("-t", "ed25519").split(" ")[:2]),
            "ip": "203.0.113.7",
            "expires_at": timezone.now() + timedelta(days=1),
        }
        return DatabaseAccess.objects.create(user=user, **{**defaults, **kwargs})

    return _make


class FakeEC2:
    """boto3's EC2 client for the bastion's security group, kept in memory:
    address -> rule description. Set `error` to make every call fail."""

    def __init__(self):
        self.rules = {}
        self.error = None

    def _address(self, IpPermissions):
        if self.error:
            raise self.error
        (ip_range,) = IpPermissions[0]["IpRanges"]
        return ip_range["CidrIp"].removesuffix("/32"), ip_range.get("Description")

    def authorize_security_group_ingress(self, GroupId, IpPermissions):
        address, description = self._address(IpPermissions)
        self.rules.setdefault(address, description)

    def revoke_security_group_ingress(self, GroupId, IpPermissions):
        address, _ = self._address(IpPermissions)
        self.rules.pop(address, None)

    def describe_security_groups(self, GroupIds):
        if self.error:
            raise self.error
        ranges = [{"CidrIp": f"{address}/32"} for address in self.rules]
        rule = {"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "IpRanges": ranges}
        return {"SecurityGroups": [{"IpPermissions": [rule]}]}


@pytest.fixture
def firewall(monkeypatch):
    """Database access switched on, with a FakeEC2 in place of AWS."""
    fake = FakeEC2()
    monkeypatch.setenv("DB_BASTION_SECURITY_GROUP_ID", "sg-0bastion")
    monkeypatch.setattr("chatbot.services.db_firewall._client", lambda: fake)
    return fake


def mysql_logins():
    """The names of the MySQL logins db_logins has made."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT User FROM mysql.user WHERE User LIKE %s", ["dbx\\_%"])
        return {name for (name,) in cursor.fetchall()}


@pytest.fixture
def real_logins():
    """Drops the real MySQL logins db_logins made in the test. CREATE USER
    commits, so the test needs transaction=True."""
    yield
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT User, Host FROM mysql.user WHERE User LIKE %s", ["dbx\\_%"]
        )
        for name, host in cursor.fetchall():
            cursor.execute("DROP USER %s@%s", [name, host])


def connect_as(username, password):
    """A new connection as a MySQL login, to the server and database Django uses."""
    database = connection.settings_dict
    return MySQLdb.connect(
        host=database["HOST"],
        port=int(database["PORT"] or 3306),
        user=username,
        password=password,
        database=database["NAME"],
    )
