"""
What the participant is sent when a model round contains tool calls.

A round with a tool yields several messages: the model's request (sometimes
with a line of text such as "Let me check"), the tool's raw result, and the
model's final answer. Only the final answer is the reply. Both the chat round
and the idle follow-up go through reply_text, so neither can leak a tool
result.

Coverage:
  - a plain round: the reply is the one message, as before
  - a tool round: the reply is the final answer only; the tool's result and
    the model's interim text are not in it
  - the same through kani_reply with a real tool, and through the follow-up
"""

from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from kani import AIFunction, ChatMessage, FunctionCall, ToolCall
from kani.engines.base import BaseEngine, Completion

from chatbot.models import Utterance
from chatbot.services.followup import run_followup_chat_round
from chatbot.services.runchat import kani_reply, reply_text

RAW = "RAW-TOOL-RESULT title: Crabs url: https://example.org/crabs"


def _tool_round():
    call = ToolCall.from_function("lookup", word="kani")
    return [
        ChatMessage.assistant("Let me check.", tool_calls=[call]),
        ChatMessage.function("lookup", RAW, tool_call_id=call.id),
        ChatMessage.assistant("Kani means crab."),
    ]


def test_a_plain_round_is_the_one_message():
    assert reply_text([ChatMessage.assistant("  Hello there. ")]) == "Hello there."


def test_a_tool_round_is_the_final_answer_only():
    assert reply_text(_tool_round()) == "Kani means crab."


def test_a_round_with_no_answer_is_empty_not_the_tool_result():
    assert reply_text(_tool_round()[:2]) == "Let me check."
    assert reply_text(_tool_round()[1:2]) == ""


class ScriptedEngine(BaseEngine):
    """Asks for the tool first, then answers."""

    max_context_size = 10_000

    def __init__(self):
        self.calls = 0

    async def prompt_len(self, messages, functions=None, **kwargs):
        return len(messages)

    async def predict(self, messages, functions=None, **kwargs):
        self.calls += 1
        if self.calls == 1:
            call = ToolCall.from_function_call(
                FunctionCall.with_args("lookup", word="kani")
            )
            return Completion(ChatMessage.assistant("Let me check.", tool_calls=[call]))
        return Completion(ChatMessage.assistant("Kani means crab."))


def _lookup(word: str):
    """Look a word up."""
    return RAW


@pytest.mark.asyncio
async def test_kani_reply_with_a_real_tool_returns_only_the_answer():
    engine = ScriptedEngine()

    reply = await kani_reply(
        engine, "You are a dictionary.", [], "What is kani?", [AIFunction(_lookup)]
    )

    assert engine.calls == 2  # the tool ran and the model was asked again
    assert reply == "Kani means crab."


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_the_follow_up_saves_only_the_answer(make_bot, make_conversation):
    """The idle follow-up is a second path to the model; it follows the same rule.

    It offers no tools, so the model's stray tool request comes back as an
    error message in the round. Neither that nor the interim text is saved.
    """
    bot = await sync_to_async(make_bot)()
    conversation = await sync_to_async(make_conversation)(bot=bot)

    with patch(
        "chatbot.services.followup.get_or_create_engine_from_model",
        return_value=ScriptedEngine(),
    ):
        await run_followup_chat_round(
            conversation_id=conversation.conversation_id,
            participant_id=conversation.participant_id,
            bot_name=bot.name,
            followup_instruction="[FOLLOW-UP REQUEST] nudge",
        )

    saved = await sync_to_async(
        Utterance.objects.filter(conversation=conversation, speaker_id="assistant")
        .order_by("-created_time")
        .first
    )()
    assert saved.text == "Kani means crab."
