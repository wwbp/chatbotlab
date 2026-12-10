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

import pytest
from django.contrib.auth.models import Permission, User
from django.utils import timezone

from chatbot.models import Bot, Conversation, DatabaseAccess, Model

RIGHT = "use_database_access"


@pytest.fixture
def db_models(db):
    """Ensure default providers and models exist. Request this explicitly in tests that need it."""
    Model.get_or_create_default_models()


@pytest.fixture
def openai_model(db_models):
    return Model.objects.get(provider__name="OpenAI", model_id="gpt-4o-mini")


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
