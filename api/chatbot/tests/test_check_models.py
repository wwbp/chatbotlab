"""
check_models: one tiny real call per model, through the app's own engine path.

The command builds each engine with server.engine.initialize_engine_from_model
and sends one message with services.runchat.kani_reply, which is what
run_chat_round uses. Tests swap in fake engines: no network, no keys.

Also here: the request the app sends gpt-5-mini (gpt-5 models reject max_tokens
and non-default temperature). The Bedrock models' request is checked in
test_stock_engine_bedrock.py.

Coverage:
  - every active model is called once and reported OK with latency
  - a failure (exception, or an empty reply) is reported and exits non-zero
  - --all includes retired models, whose failures don't fail the run
  - the command never writes to the database
  - the request the app sends gpt-5-mini
  - a Bedrock Claude reply through the app's own call (kani_reply)
"""

import os
from unittest.mock import AsyncMock, patch

import pytest
from asgiref.sync import async_to_sync
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from kani import ChatMessage
from kani.engines.base import BaseEngine, Completion
from openai.types.chat import ChatCompletion

from chatbot.models import Model, ModelProvider
from chatbot.services.runchat import kani_reply
from chatbot.tests.test_stock_engine_bedrock import FakeBedrock, _engine
from server.engine import initialize_engine_from_model

FACTORY = "chatbot.management.commands.check_models.initialize_engine_from_model"
# Two models offered for new bots, to make fail.
SONNET = "us.anthropic.claude-sonnet-4-6"
HAIKU = "us.anthropic.claude-haiku-5-5"


class FakeEngine(BaseEngine):
    max_context_size = 10_000

    def __init__(self, reply="OK", error=None):
        self.reply, self.error, self.calls = reply, error, 0

    def message_len(self, message):
        return 1

    async def prompt_len(self, messages, functions=None, **kwargs):
        return len(messages)

    async def predict(self, messages, functions=None, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return Completion(ChatMessage.assistant(self.reply))


def _run(engines, *args):
    """Run the command; engines maps model_id -> FakeEngine (default: OK)."""
    made = {}

    def factory(model):
        made[model.model_id] = engines.get(model.model_id) or FakeEngine()
        return made[model.model_id]

    with patch(FACTORY, side_effect=factory):
        try:
            call_command("check_models", *args)
            error = None
        except CommandError as e:
            error = e
    return made, error


def _active_ids():
    return set(
        Model.objects.filter(is_active=True, provider__is_active=True).values_list(
            "model_id", flat=True
        )
    )


@pytest.mark.django_db
def test_every_active_model_is_called_once_and_reported(capsys):
    made, error = _run({})
    out = capsys.readouterr().out
    assert error is None
    assert set(made) == _active_ids()
    assert all(engine.calls == 1 for engine in made.values())
    for model_id in made:
        line = next(line for line in out.splitlines() if model_id in line)
        assert "OK" in line
        assert "ms" in line


@pytest.mark.django_db
def test_a_failing_model_is_reported_and_exits_non_zero(capsys):
    _, error = _run({SONNET: FakeEngine(error=RuntimeError("boom\ntrace"))})
    out = capsys.readouterr().out
    assert error is not None
    line = next(line for line in out.splitlines() if SONNET in line)
    assert "FAIL" in line
    assert "boom" in line
    assert "trace" not in out  # one short line per model


@pytest.mark.django_db
def test_an_empty_reply_is_a_failure(capsys):
    """A reasoning model that spends its output on thinking returns no text."""
    _, error = _run({HAIKU: FakeEngine(reply="")})
    assert error is not None
    line = next(ln for ln in capsys.readouterr().out.splitlines() if HAIKU in ln)
    assert "FAIL" in line


@pytest.mark.django_db
def test_an_engine_that_cannot_be_built_is_a_failure(capsys):
    def factory(model):
        raise ValueError("Missing OPENAI_API_KEY.")

    with patch(FACTORY, side_effect=factory), pytest.raises(CommandError):
        call_command("check_models")
    assert "Missing OPENAI_API_KEY" in capsys.readouterr().out


@pytest.mark.django_db
def test_all_includes_retired_models_without_failing_on_them(capsys):
    made, error = _run({"gpt-4": FakeEngine(error=RuntimeError("deprecated"))}, "--all")
    assert "gpt-4" in made  # retired since 0048
    assert set(made) == set(Model.objects.values_list("model_id", flat=True))
    assert error is None


@pytest.mark.django_db
def test_never_writes_to_the_database():
    with CaptureQueriesContext(connection) as queries:
        _run({SONNET: FakeEngine(error=RuntimeError("x"))}, "--all")
    writes = [
        q["sql"]
        for q in queries.captured_queries
        if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    assert writes == []


# ── The request the app sends to the curated models ──────────────────────────


@pytest.mark.django_db
def test_gpt5_mini_request_carries_no_params_it_rejects():
    # Not offered for new bots any more, but bots already on it still call it.
    model = Model.objects.get_or_create(
        provider=ModelProvider.objects.get_or_create(name="OpenAI")[0],
        model_id="gpt-5-mini",
    )[0]
    with patch.dict(os.environ, {"OPENAI_API_KEY": "test-not-a-key"}):
        engine = initialize_engine_from_model(model)
    completion = ChatCompletion.model_validate(
        {
            "id": "c1",
            "object": "chat.completion",
            "created": 0,
            "model": "gpt-5-mini",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "OK"},
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
        }
    )
    create = AsyncMock(return_value=completion)
    with patch.object(engine.client.chat.completions, "create", create):
        reply = async_to_sync(kani_reply)(engine, "Be brief.", [], "Say OK.")
    assert reply == "OK"
    sent = create.call_args.kwargs
    assert sent["model"] == "gpt-5-mini"
    for rejected in ("max_tokens", "temperature", "top_p"):
        assert rejected not in sent


def test_a_bedrock_reply_through_the_apps_own_call():
    """kani_reply on the real engine: a chat that opens with the bot's greeting,
    and a reply whose reasoning block comes before its text."""
    fake = FakeBedrock(
        [
            {"type": "thinking", "thinking": "hm", "signature": "sig"},
            {"type": "text", "text": "OK"},
        ]
    )
    history = [ChatMessage.assistant("Hi, I am your study bot.")]

    reply = async_to_sync(kani_reply)(_engine(fake), "Be brief.", history, "Say OK.")

    assert reply == "OK"
    sent = fake.body()
    assert "Be brief." in str(sent["system"])
    assert [m["role"] for m in sent["messages"]] == ["assistant", "user"]
