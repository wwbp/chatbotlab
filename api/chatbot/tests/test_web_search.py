"""
Web search as a tool a bot may use, chosen per bot by the researcher.

The server decides what is possible: one search backend, named in
settings.WEB_SEARCH_BACKEND (none by default). The researcher decides what a
bot does with it, in the admin: off, the open web, or only listed sites, and
how much. These tests use a fake backend; no search provider is involved.

Coverage:
  - a new bot has search off; a bot with search on gets the tool, and only
    when the server has a backend
  - the open web sends no site list; "listed sites" sends exactly the
    researcher's sites, and refuses to run with none
  - what the model is given: the date of the search and each result's title,
    address, date and text
  - limits: results per search, searches per reply, searches per conversation
    (counted in the database at the moment of each search, so parallel
    requests cannot beat it), and model calls per reply
  - the query is moderated like a participant's message; a blocked query is
    never sent to the backend
  - a backend that fails or hangs gives the model a plain "failed", not a crash
  - a whole chat round: the model searches, the participant gets only the
    answer, and the record holds the query and the results
  - the settings are on the bot's admin page and in the bot's saved copy
"""

import asyncio
import json
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth.models import User
from django.test import Client, override_settings
from kani import ChatMessage, FunctionCall, ToolCall
from kani.engines.base import BaseEngine, Completion

from chatbot.models import Bot, Utterance
from chatbot.services import web_search
from chatbot.services.moderation import ModerationResult
from chatbot.services.runchat import run_chat_round
from chatbot.services.web_search import SearchResult, search_tools

FAKE = "chatbot.tests.test_web_search.FakeBackend"
RESULTS = [
    SearchResult(
        title=f"Crab facts {i}",
        url=f"https://example.org/crabs/{i}",
        published="2026-11-02",
        text=f"Crabs have ten legs ({i}).",
    )
    for i in range(1, 9)
]


class FakeBackend:
    """Records what it was asked; returns as many results as asked for."""

    calls: list[dict] = []
    error: Exception | None = None
    delay: float = 0

    async def search(self, query, *, sites, num_results):
        FakeBackend.calls.append(
            {"query": query, "sites": sites, "num_results": num_results}
        )
        if FakeBackend.delay:
            await asyncio.sleep(FakeBackend.delay)
        if FakeBackend.error:
            raise FakeBackend.error
        return RESULTS[:num_results]


@pytest.fixture(autouse=True)
def fresh_backend():
    FakeBackend.calls, FakeBackend.error, FakeBackend.delay = [], None, 0
    with (
        override_settings(WEB_SEARCH_BACKEND=FAKE),
        patch(
            "chatbot.services.web_search.moderate_message",
            return_value=ModerationResult(),
        ) as moderation,
    ):
        yield moderation


def _bot(**settings):
    """An unsaved bot is enough for the tool: it only reads the settings."""
    return Bot(name="b", prompt="p", **{"web_search": "open_web", **settings})


async def _search(bot, query="crab legs"):
    (tool,) = search_tools(bot)
    return await tool(query=query)


# ── Who gets the tool ────────────────────────────────────────────────────────


def test_a_new_bot_has_search_off():
    assert Bot(name="b", prompt="p").web_search == "off"
    assert search_tools(Bot(name="b", prompt="p")) == []


def test_a_bot_with_search_on_gets_one_tool_named_web_search():
    (tool,) = search_tools(_bot())

    assert tool.name == "web_search"
    assert list(tool.json_schema["properties"]) == ["query"]


@override_settings(WEB_SEARCH_BACKEND="")
def test_without_a_backend_on_the_server_no_bot_gets_the_tool():
    assert search_tools(_bot()) == []


# ── Where it looks ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_open_web_sends_no_site_list():
    await _search(_bot(web_search="open_web", web_search_sites="cdc.gov"))

    assert FakeBackend.calls == [{"query": "crab legs", "sites": [], "num_results": 5}]


@pytest.mark.asyncio
async def test_listed_sites_sends_exactly_the_researchers_sites():
    sites = " cdc.gov \nhttps://www.NIH.gov/health\n\nwho.int"

    await _search(_bot(web_search="listed_sites", web_search_sites=sites))

    assert FakeBackend.calls[0]["sites"] == ["cdc.gov", "nih.gov", "who.int"]


def test_listed_sites_with_no_sites_gives_no_tool():
    assert search_tools(_bot(web_search="listed_sites", web_search_sites=" \n")) == []


# ── What the model is given ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_model_gets_the_search_date_and_each_result():
    text = await _search(_bot(web_search_results=2))

    assert text.startswith("Web search run on ")
    assert "[1] Crab facts 1" in text
    assert "https://example.org/crabs/2" in text
    assert "Published: 2026-11-02" in text
    assert "Crabs have ten legs (2)." in text
    assert "Crab facts 3" not in text


@pytest.mark.asyncio
async def test_no_results_says_so():
    with patch.object(FakeBackend, "search", return_value=[]):
        assert "No results" in await _search(_bot())


# ── Limits ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_searches_per_reply_are_limited():
    (tool,) = search_tools(_bot(web_search_max_per_reply=2))

    first, second, third = [await tool(query=f"q{i}") for i in range(3)]

    assert len(FakeBackend.calls) == 2
    assert "Crab facts" in first
    assert "Crab facts" in second
    assert "limit" in third.lower()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_searches_per_conversation_are_limited(make_conversation):
    bot = _bot(web_search_max_per_reply=5, web_search_max_per_conversation=3)
    conversation = await sync_to_async(make_conversation)(web_searches=2)

    (tool,) = search_tools(bot, conversation)
    await tool(query="one")
    second = await tool(query="two")

    assert len(FakeBackend.calls) == 1
    assert "limit" in second.lower()
    await sync_to_async(conversation.refresh_from_db)()
    assert conversation.web_searches == 3
    assert search_tools(bot, conversation) == []  # used up: no tool next time


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_parallel_requests_cannot_beat_the_conversation_limit(make_conversation):
    """Two requests that both saw "one search left" still get one between them."""
    bot = _bot(web_search_max_per_conversation=1)
    conversation = await sync_to_async(make_conversation)()
    (first,) = search_tools(bot, conversation)
    (second,) = search_tools(bot, conversation)  # built from the same stale count

    answers = await asyncio.gather(first(query="a"), second(query="b"))

    assert len(FakeBackend.calls) == 1
    assert sum("limit" in a.lower() for a in answers) == 1


# ── Safety ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_blocked_query_is_never_sent(fresh_backend):
    fresh_backend.return_value = ModerationResult(category="self-harm/intent")
    bot = _bot()

    text = await _search(bot, query="something harmful")

    assert FakeBackend.calls == []
    assert "not run" in text
    assert "self-harm" not in text  # the model is not told why
    fresh_backend.assert_called_once_with("something harmful", bot)


@pytest.mark.asyncio
async def test_a_backend_that_fails_tells_the_model_plainly():
    FakeBackend.error = RuntimeError("secret-internal-detail")

    text = await _search(_bot())

    assert "failed" in text.lower()
    assert "secret-internal-detail" not in text


@pytest.mark.asyncio
async def test_a_backend_that_hangs_is_cut_off():
    FakeBackend.delay = 5

    with patch.object(web_search, "SEARCH_TIMEOUT", 0.05):
        text = await asyncio.wait_for(_search(_bot()), timeout=2)

    assert "failed" in text.lower()


# ── A whole chat round ───────────────────────────────────────────────────────


class SearchingEngine(BaseEngine):
    """Searches once, then answers from what it was given."""

    max_context_size = 10_000

    def __init__(self):
        self.offered, self.calls = [], 0

    async def prompt_len(self, messages, functions=None, **kwargs):
        return len(messages)

    async def predict(self, messages, functions=None, **kwargs):
        self.calls += 1
        self.offered.append([f.name for f in functions or []])
        if self.calls == 1 and functions:
            call = ToolCall.from_function_call(
                FunctionCall.with_args(
                    "web_search", query="how many legs do crabs have"
                )
            )
            return Completion(ChatMessage.assistant(None, tool_calls=[call]))
        return Completion(ChatMessage.assistant("Crabs have ten legs."))


async def _chat(bot, conversation, engine, message="How many legs do crabs have?"):
    with (
        patch(
            "chatbot.services.runchat.get_or_create_engine_from_model",
            return_value=engine,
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
            message=message,
        )
    return reply


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_chat_round_with_a_search(make_bot, make_conversation):
    bot = await sync_to_async(make_bot)(
        web_search="listed_sites", web_search_sites="example.org"
    )
    conversation = await sync_to_async(make_conversation)(bot=bot)
    engine = SearchingEngine()

    reply = await _chat(bot, conversation, engine)

    assert reply == "Crabs have ten legs."
    assert FakeBackend.calls == [
        {
            "query": "how many legs do crabs have",
            "sites": ["example.org"],
            "num_results": 5,
        }
    ]
    saved = await sync_to_async(
        Utterance.objects.filter(conversation=conversation, speaker_id="assistant").get
    )()
    assert saved.text == "Crabs have ten legs."
    (record,) = saved.tool_calls
    assert record["name"] == "web_search"
    assert record["arguments"] == {"query": "how many legs do crabs have"}
    assert "https://example.org/crabs/1" in record["result"]
    assert record["is_error"] is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_bot_with_search_off_is_offered_no_tool(make_bot, make_conversation):
    bot = await sync_to_async(make_bot)()
    conversation = await sync_to_async(make_conversation)(bot=bot)
    engine = SearchingEngine()

    await _chat(bot, conversation, engine)

    assert engine.offered == [[]]
    assert FakeBackend.calls == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_the_conversation_limit_counts_earlier_replies(
    make_bot, make_conversation
):
    bot = await sync_to_async(make_bot)(
        web_search="open_web", web_search_max_per_conversation=1
    )
    conversation = await sync_to_async(make_conversation)(bot=bot)

    await _chat(bot, conversation, SearchingEngine())
    second = SearchingEngine()
    await _chat(bot, conversation, second, message="And lobsters?")

    assert len(FakeBackend.calls) == 1
    assert second.offered == [[]]  # the limit is used up: no tool this time


class AlwaysSearchingEngine(SearchingEngine):
    """Asks to search every time it is offered the tool."""

    silent = False  # True: has nothing to say even when the tool is taken away

    async def predict(self, messages, functions=None, **kwargs):
        self.calls += 1
        if functions:
            call = ToolCall.from_function_call(
                FunctionCall.with_args("web_search", query=f"again {self.calls}")
            )
            return Completion(ChatMessage.assistant(None, tool_calls=[call]))
        return Completion(
            ChatMessage.assistant("" if self.silent else "Crabs have ten legs.")
        )


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_model_that_keeps_asking_is_stopped(make_bot, make_conversation):
    """The limit bounds calls to the model too, not only searches: after the
    allowed rounds the tool is taken away and the model must answer."""
    bot = await sync_to_async(make_bot)(
        web_search="open_web", web_search_max_per_reply=2
    )
    conversation = await sync_to_async(make_conversation)(bot=bot)
    engine = AlwaysSearchingEngine()

    reply = await _chat(bot, conversation, engine)

    assert reply == "Crabs have ten legs."
    assert len(FakeBackend.calls) == 2
    assert engine.calls == 3  # two searching rounds, then one without the tool


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_no_answer_after_searching_is_an_error_not_an_empty_reply(
    make_bot, make_conversation
):
    bot = await sync_to_async(make_bot)(web_search="open_web")
    conversation = await sync_to_async(make_conversation)(bot=bot)
    engine = AlwaysSearchingEngine()
    engine.silent = True

    with pytest.raises(RuntimeError, match="no text"):
        await _chat(bot, conversation, engine)

    saved = await sync_to_async(
        Utterance.objects.filter(
            conversation=conversation, speaker_id="assistant"
        ).count
    )()
    assert saved == 0


# ── The researcher's side ────────────────────────────────────────────────────


@pytest.mark.django_db
def test_the_settings_are_on_the_bots_admin_page(make_bot):
    bot = make_bot()
    client = Client()
    client.force_login(User.objects.create_superuser("root_ws", "r@example.org", "x"))

    html = client.get(f"/api/admin/chatbot/bot/{bot.pk}/change/").content.decode()

    assert "Web Search" in html
    for field in (
        "web_search",
        "web_search_sites",
        "web_search_results",
        "web_search_max_per_reply",
        "web_search_max_per_conversation",
    ):
        assert f'name="{field}"' in html


@pytest.mark.django_db
@override_settings(WEB_SEARCH_BACKEND="")
def test_the_admin_page_says_when_the_server_has_no_search(make_bot):
    bot = make_bot()
    client = Client()
    client.force_login(User.objects.create_superuser("root_ws2", "r2@example.org", "x"))

    html = client.get(f"/api/admin/chatbot/bot/{bot.pk}/change/").content.decode()

    assert "Web search is not set up on this server" in html


@pytest.mark.django_db
def test_listed_sites_needs_at_least_one_site(make_bot):
    from chatbot.admin import BotAdminForm

    bot = make_bot()
    data = {f: getattr(bot, f) for f in ("name", "prompt")}
    form = BotAdminForm(
        {
            **data,
            "ai_model": bot.ai_model_id,
            "web_search": "listed_sites",
            "web_search_sites": "",
        },
        instance=bot,
    )

    assert "web_search_sites" in form.errors


@pytest.mark.django_db
def test_the_settings_are_in_the_conversations_saved_copy_of_the_bot(make_bot):
    bot = make_bot(web_search="listed_sites", web_search_sites="cdc.gov")
    client = Client()

    response = client.post(
        "/api/initialize_conversation/",
        data=json.dumps(
            {
                "bot_name": bot.name,
                "conversation_id": "ws-copy-1",
                "participant_id": "p1",
            }
        ),
        content_type="application/json",
    )

    from chatbot.models import Conversation

    saved = json.loads(Conversation.objects.get(conversation_id="ws-copy-1").bot_config)
    assert response.status_code == 200
    assert saved["web_search"] == "listed_sites"
    assert saved["web_search_sites"] == "cdc.gov"
