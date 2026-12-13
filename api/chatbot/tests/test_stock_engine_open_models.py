"""
Open-weight models, and OpenAI's GPT models, run on Bedrock through kani's
stock OpenAI engine (chatbot/engines/stock.py) and Bedrock's OpenAI-style
endpoint.

Bedrock is faked at the HTTP layer, as in test_stock_engine_bedrock.py.

Coverage:
  - the request: Bedrock's own host and path, signed with AWS credentials
    (no API key), the bot prompt as the system message, max_tokens 1000
  - a tool round: the model asks, the tool runs, its answer goes back
  - GPT models use the Responses style, the only one that gives them tools,
    and ask Bedrock not to store the conversation
  - a reply with no text is an error, never saved as an empty message
  - a hanging call is cut off within a minute
  - a Bedrock model the app cannot serve (e.g. Llama) is refused by name
  - the factory picks the right engine for each Bedrock model
  - one live call with a tool per model (integration, skipped by default)
"""

import json

import httpx
import pytest
from botocore.credentials import Credentials
from kani import AIFunction, ChatRole, Kani

from chatbot.engines.stock import (
    OPENAI_STYLE_MODELS,
    BedrockClaudeEngine,
    BedrockOpenAIEngine,
    bedrock_engine,
    bedrock_openai_engine,
)

MODEL = "openai.gpt-oss-120b-1:0"
TEXT = {"role": "assistant", "content": "Kani means crab."}
TOOL_CALL = {
    "role": "assistant",
    "content": None,
    "tool_calls": [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "lookup", "arguments": '{"word": "kani"}'},
        }
    ],
}


class FakeBedrock:
    """Answers each call with the next message in `replies`."""

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        message = self.replies[len(self.requests) - 1]
        return httpx.Response(
            200,
            json={
                "id": "c1",
                "object": "chat.completion",
                "created": 0,
                "model": MODEL,
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls"
                        if message.get("tool_calls")
                        else "stop",
                        "message": message,
                    }
                ],
                "usage": {
                    "prompt_tokens": 5,
                    "completion_tokens": 1,
                    "total_tokens": 6,
                },
            },
        )

    def body(self, i=0):
        return json.loads(self.requests[i].content)


def _engine(fake, model_id=MODEL):
    return bedrock_openai_engine(
        model_id,
        region="us-east-1",
        credentials=Credentials("test", "test"),
        transport=httpx.MockTransport(fake),
    )


async def _round(fake, calls=None):
    def lookup(word: str):
        """Look a word up."""
        (calls if calls is not None else []).append(word)
        return "crab"

    ai = Kani(
        _engine(fake),
        system_prompt="You are a dictionary.",
        functions=[AIFunction(lookup)],
    )
    return [
        m async for m in ai.full_round("What does kani mean?", max_function_rounds=2)
    ]


@pytest.mark.asyncio
async def test_the_request_bedrock_gets():
    fake = FakeBedrock(TEXT)

    await _round(fake)

    assert len(fake.requests) == 1
    request = fake.requests[0]
    assert request.url.host == "bedrock-runtime.us-east-1.amazonaws.com"
    assert request.url.path == "/openai/v1/chat/completions"
    # signed with AWS credentials: no API key leaves the server
    assert request.headers["authorization"].startswith("AWS4-HMAC-SHA256")
    assert "/bedrock/aws4_request" in request.headers["authorization"]
    body = fake.body()
    assert body["model"] == MODEL
    assert body["messages"][0] == {"role": "system", "content": "You are a dictionary."}
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert [t["function"]["name"] for t in body["tools"]] == ["lookup"]
    assert body["max_tokens"] == 1000


@pytest.mark.asyncio
async def test_a_tool_round_runs_on_the_stock_engine():
    fake, calls = FakeBedrock(TOOL_CALL, TEXT), []

    messages = await _round(fake, calls)

    assert calls == ["kani"]
    assert [m.role for m in messages] == [
        ChatRole.ASSISTANT,
        ChatRole.FUNCTION,
        ChatRole.ASSISTANT,
    ]
    assert messages[-1].text == "Kani means crab."
    assert "crab" in json.dumps(fake.body(1)["messages"])


GPT = "us.openai.gpt-6.2-sol"


def _response(*output):
    return httpx.Response(
        200,
        json={
            "id": "resp_1",
            "object": "response",
            "created_at": 0,
            "model": GPT,
            "status": "completed",
            "output": list(output),
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
            "usage": {
                "input_tokens": 5,
                "output_tokens": 1,
                "total_tokens": 6,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 0},
            },
        },
    )


@pytest.mark.asyncio
async def test_gpt_models_use_the_responses_style_and_are_not_stored():
    requests, calls = [], []
    replies = [
        _response(
            {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_1",
                "name": "lookup",
                "arguments": '{"word": "kani"}',
                "status": "completed",
            }
        ),
        _response(
            {
                "type": "message",
                "id": "msg_1",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {
                        "type": "output_text",
                        "text": "Kani means crab.",
                        "annotations": [],
                    }
                ],
            }
        ),
    ]

    def fake(request):
        requests.append(request)
        return replies[len(requests) - 1]

    def lookup(word: str):
        """Look a word up."""
        calls.append(word)
        return "crab"

    ai = Kani(
        _engine(fake, GPT),
        system_prompt="You are a dictionary.",
        functions=[AIFunction(lookup)],
    )
    messages = [
        m async for m in ai.full_round("What does kani mean?", max_function_rounds=2)
    ]

    assert calls == ["kani"]
    assert messages[-1].text == "Kani means crab."
    assert requests[0].url.path == "/openai/v1/responses"
    assert requests[0].headers["authorization"].startswith("AWS4-HMAC-SHA256")
    body = json.loads(requests[0].content)
    assert body["model"] == GPT
    assert body["store"] is False
    assert "You are a dictionary." in json.dumps(body)
    assert [t["name"] for t in body["tools"]] == ["lookup"]
    # Every request has an upper limit. These models reject max_tokens, and
    # their reasoning counts against the limit, so it is a roomier one.
    assert body["max_output_tokens"] == 4000
    assert not {"max_tokens", "temperature"} & set(body)
    assert "crab" in json.dumps(json.loads(requests[1].content)["input"])


@pytest.mark.asyncio
async def test_a_reply_with_no_text_is_an_error():
    fake = FakeBedrock({"role": "assistant", "content": ""})

    with pytest.raises(RuntimeError, match="no text"):
        await _round(fake)


def test_a_hanging_call_is_cut_off_within_a_minute():
    assert httpx.Timeout(_engine(FakeBedrock()).client.timeout).read <= 60


@pytest.mark.parametrize("model_id", sorted(OPENAI_STYLE_MODELS))
def test_every_open_model_gets_a_context_window(model_id):
    assert _engine(FakeBedrock(), model_id).max_context_size >= 100_000


@pytest.mark.parametrize(
    "model_id",
    ["meta.llama3-8b-instruct-v1:0", "us.meta.llama4-scout-17b-instruct-v1:0"],
)
def test_a_model_the_app_cannot_serve_is_refused_by_name(model_id):
    with pytest.raises(ValueError, match=model_id):
        bedrock_engine(model_id)


def test_every_bedrock_model_offered_for_new_bots_has_an_engine(monkeypatch):
    from chatbot.models import CURATED_MODELS

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")

    for model in CURATED_MODELS["Bedrock"]:
        bedrock_engine(model["model_id"])  # raises for a model with no route


def test_the_factory_picks_the_engine_for_each_bedrock_model(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")

    assert isinstance(
        bedrock_engine("us.anthropic.claude-haiku-5-5"), BedrockClaudeEngine
    )
    assert isinstance(bedrock_engine(MODEL), BedrockOpenAIEngine)


@pytest.mark.integration
@pytest.mark.parametrize("model_id", sorted(OPENAI_STYLE_MODELS))
@pytest.mark.asyncio
async def test_live_one_tool_call(model_id):
    calls = []

    # One required argument, like the search tool this is for. With a tool that
    # takes none, a model now and then invents an argument and the call fails.
    def lookup_number(name: str):
        """Looks up a number by its name, e.g. "secret"."""
        calls.append(name)
        return "7421"

    ai = Kani(
        bedrock_engine(model_id),
        system_prompt="Answer briefly.",
        functions=[AIFunction(lookup_number)],
    )
    messages = [
        m
        async for m in ai.full_round(
            "Look up the number named secret.", max_function_rounds=2
        )
    ]

    assert len(calls) == 1
    assert "7421" in messages[-1].text
