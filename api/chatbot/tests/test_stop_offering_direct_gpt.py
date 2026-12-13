"""
The three GPT models reached through OpenAI's own API (GPT-4o Mini, GPT-4.1,
GPT-5 Mini) are no longer offered for new bots: Bedrock is the main provider,
and GPT-6 runs there with no OpenAI key.

Migration 0053 turns them off. As with every retirement, nothing is deleted and
no bot is changed: a bot already on one of them keeps it and keeps working.

Coverage:
  - the migration turns exactly those three off, and deletes nothing
  - a bot on one of them keeps its model
  - running it twice changes nothing more
  - a fresh install is not given them
  - a new bot's default model is Claude Haiku 5.5, on Bedrock
  - the bots the app seeds at start are on an offered model
"""

import importlib
import uuid

import pytest
from django.apps import apps as global_apps
from django.core.management import call_command

from chatbot.models import CURATED_MODELS, Bot, Model, ModelProvider

_migration = importlib.import_module("chatbot.migrations.0053_stop_offering_direct_gpt")
DIRECT_GPT = {"gpt-4o-mini", "gpt-4.1", "gpt-5-mini"}


def _active(provider):
    return set(
        Model.objects.filter(provider__name=provider, is_active=True).values_list(
            "model_id", flat=True
        )
    )


@pytest.fixture
def offered_again(db):
    """The world before the migration: the three are offered, one has a bot."""
    openai = ModelProvider.objects.get_or_create(name="OpenAI")[0]
    for model_id in DIRECT_GPT:
        Model.objects.update_or_create(
            provider=openai, model_id=model_id, defaults={"is_active": True}
        )
    model = Model.objects.get(provider=openai, model_id="gpt-4o-mini")
    return Bot.objects.create(
        name=f"b_{uuid.uuid4().hex[:6]}", prompt="p", ai_model=model
    )


def test_the_migration_turns_exactly_those_three_off(offered_again):
    bedrock_before = _active("Bedrock")
    rows_before = set(Model.objects.values_list("pk", flat=True))

    assert _active("OpenAI") == DIRECT_GPT

    _migration.stop_offering(global_apps, None)

    assert _active("OpenAI") == set()
    assert _active("Bedrock") == bedrock_before
    assert set(Model.objects.values_list("pk", flat=True)) == rows_before


def test_a_bot_on_one_of_them_keeps_its_model(offered_again):
    _migration.stop_offering(global_apps, None)

    offered_again.refresh_from_db()
    assert offered_again.ai_model.model_id == "gpt-4o-mini"
    assert offered_again.ai_model.retired


def test_running_it_twice_changes_nothing_more(offered_again):
    _migration.stop_offering(global_apps, None)
    state = list(Model.objects.order_by("pk").values_list("pk", "is_active"))

    _migration.stop_offering(global_apps, None)

    assert list(Model.objects.order_by("pk").values_list("pk", "is_active")) == state


def test_a_fresh_install_is_not_given_them():
    assert not DIRECT_GPT & {
        m["model_id"] for models in CURATED_MODELS.values() for m in models
    }


@pytest.mark.django_db
def test_a_new_bots_default_model_is_claude_haiku_on_bedrock():
    model = Bot.get_default_model()

    assert (model.provider.name, model.model_id) == (
        "Bedrock",
        "us.anthropic.claude-haiku-5-5",
    )
    assert not model.retired


@pytest.mark.django_db
def test_the_bots_seeded_at_start_are_on_an_offered_model():
    call_command("load_bots")

    for bot in Bot.objects.filter(name__in=["Helpful Assistant", "Doctor"]):
        assert bot.ai_model.model_id == "us.anthropic.claude-haiku-5-5"
