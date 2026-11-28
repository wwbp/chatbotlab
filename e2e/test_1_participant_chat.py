"""Journey 1: a participant opens a bot link and chats. The reply arrives with
the bot's delays (the typing indicator, then each chunk as its own bubble, no
sooner than the reading delay), and the conversation is stored (a reload
shows it).

One real chat turn per run against a deployed stack (cents); with MOCK_LLM
locally, none.
"""

import os
import time
import uuid
from urllib.parse import urlencode

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.not_read_only  # creates a conversation


def test_participant_chat(page):
    bot = os.getenv("E2E_BOT_NAME", "E2E Bot")
    link = "/conversation?" + urlencode(
        {
            "bot_name": bot,
            "conversation_id": f"e2e-{uuid.uuid4().hex[:12]}",
            "participant_id": "e2e-participant",
            "study_name": "e2e-journeys",
        }
    )
    with page.expect_response("**/api/initialize_conversation/") as init:
        page.goto(link)
    assert init.value.ok, init.value.text()
    greeting = init.value.json()["initial_utterance"].strip()
    bot_bubbles = page.get_by_test_id("message-bot")
    if greeting:
        expect(bot_bubbles).to_have_text([greeting])

    page.get_by_test_id("chat-input").fill("Hello! How are you today?")
    with page.expect_response("**/api/chatbot/") as chat:
        page.get_by_test_id("chat-send").click()
    answered = time.monotonic()
    expect(page.get_by_test_id("message-you")).to_have_text(
        ["Hello! How are you today?"]
    )
    assert chat.value.ok, chat.value.text()
    reply = chat.value.json()
    delays = reply["delay_config"]
    segments = [s["content"] for s in delays["response_segments"]]
    assert segments, reply

    if reply["humanlike_delay"]:
        expect(page.get_by_test_id("typing-indicator")).to_be_visible()
    before = [greeting] if greeting else []
    expect(bot_bubbles).to_have_text(before + segments, timeout=60_000)
    if reply["humanlike_delay"]:
        # The frontend waits at least min_reading_delay after the reply.
        assert time.monotonic() - answered >= delays["min_reading_delay"]
    expect(page.get_by_test_id("typing-indicator")).to_be_hidden()

    # Stored: the same link again loads the conversation from the server,
    # the reply as one message (chunks are a display effect).
    page.reload()
    expect(page.get_by_test_id("message-you")).to_have_text(
        ["Hello! How are you today?"]
    )
    expect(bot_bubbles).to_have_text(before + [reply["response"]])
