"""
The record of what tools a reply used.

For research, a reply that used a tool must be traceable: what the model asked
for and exactly what came back, as it was at that moment (a web page changes;
the record does not). It is saved on the bot's utterance as `tool_calls`.

Coverage:
  - tool_records pairs each request with its result, and marks a failed call
  - a long result is cut, and says so
  - a plain round records an empty list: "no tool was used"
  - the chat round and the follow-up both save the record on the bot's
    utterance; a participant's utterance has none
  - the record is shown (read-only) in the admin and is in the CSV export
"""

import json
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth.models import User
from django.test import Client
from kani import ChatMessage, ToolCall

from chatbot.admin import UtteranceResource
from chatbot.models import Utterance
from chatbot.services.followup import run_followup_chat_round
from chatbot.services.moderation import ModerationResult
from chatbot.services.runchat import MAX_RESULT_CHARS, run_chat_round, tool_records
from chatbot.tests.test_reply_text import RAW, ScriptedEngine


def _tool_round(result=RAW, is_error=False):
    call = ToolCall.from_function("lookup", word="kani")
    answer = ChatMessage.function("lookup", result, tool_call_id=call.id)
    answer.is_tool_call_error = is_error
    return [
        ChatMessage.assistant("Let me check.", tool_calls=[call]),
        answer,
        ChatMessage.assistant("Kani means crab."),
    ]


def test_each_request_is_paired_with_its_result():
    assert tool_records(_tool_round()) == [
        {
            "name": "lookup",
            "arguments": {"word": "kani"},
            "result": RAW,
            "is_error": False,
        }
    ]


def test_a_failed_call_is_marked():
    (record,) = tool_records(_tool_round("Search failed.", is_error=True))

    assert record["is_error"] is True
    assert record["result"] == "Search failed."


def test_a_long_result_is_cut_and_says_so():
    (record,) = tool_records(_tool_round("x" * (MAX_RESULT_CHARS + 500)))

    assert len(record["result"]) == MAX_RESULT_CHARS
    assert record["result_truncated"] is True


def test_a_plain_round_records_no_tools():
    assert tool_records([ChatMessage.assistant("Hello.")]) == []


async def _utterances(conversation):
    return await sync_to_async(list)(
        Utterance.objects.filter(conversation=conversation).order_by("created_time")
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_the_chat_round_saves_the_record_on_the_bots_utterance(
    make_bot, make_conversation
):
    bot = await sync_to_async(make_bot)()
    conversation = await sync_to_async(make_conversation)(bot=bot)

    with (
        patch(
            "chatbot.services.runchat.get_or_create_engine_from_model",
            return_value=ScriptedEngine(),
        ),
        patch("chatbot.services.runchat._MOCK_LLM", False),
        patch(
            "chatbot.services.runchat.moderate_message",
            return_value=ModerationResult(),
        ),
    ):
        reply, _ = await run_chat_round(
            bot_name=bot.name,
            conversation_id=conversation.conversation_id,
            participant_id=conversation.participant_id,
            message="What is kani?",
        )

    user, assistant = await _utterances(conversation)
    assert reply == assistant.text == "Kani means crab."
    assert user.tool_calls is None
    # No tool is offered to this bot, so the model's request fails; the record
    # still says what it asked for.
    (record,) = assistant.tool_calls
    assert record["name"] == "lookup"
    assert record["arguments"] == {"word": "kani"}
    assert record["is_error"] is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_the_follow_up_saves_the_record_too(make_bot, make_conversation):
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

    (assistant,) = await _utterances(conversation)
    assert [r["name"] for r in assistant.tool_calls] == ["lookup"]


@pytest.mark.django_db
def test_the_record_is_shown_read_only_in_the_admin(make_conversation):
    utterance = Utterance.objects.create(
        conversation=make_conversation(),
        speaker_id="assistant",
        text="Kani means crab.",
        tool_calls=tool_records(_tool_round()),
    )
    client = Client()
    client.force_login(
        User.objects.create_superuser("root_tool_record", "r@example.org", "x")
    )

    page = client.get(f"/api/admin/chatbot/utterance/{utterance.pk}/change/")

    html = page.content.decode()
    assert page.status_code == 200
    assert "https://example.org/crabs" in html
    assert 'name="tool_calls"' not in html  # shown, not editable


@pytest.mark.django_db
def test_the_record_is_in_the_csv_export(make_conversation):
    Utterance.objects.create(
        conversation=make_conversation(),
        speaker_id="assistant",
        text="Kani means crab.",
        tool_calls=tool_records(_tool_round()),
    )

    row = UtteranceResource().export(Utterance.objects.all()).dict[0]

    assert json.loads(row["tool_calls"])[0]["result"] == RAW
