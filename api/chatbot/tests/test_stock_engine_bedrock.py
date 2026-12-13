"""
Claude on Bedrock runs on kani's stock Anthropic engine (chatbot/engines/stock.py).

Bedrock is faked at the HTTP layer, so these tests cover everything above it:
kani's tool loop, kani's Anthropic engine and the Anthropic SDK's Bedrock client.

Coverage:
  - the request: Bedrock's invoke URL, signed, the bot prompt in the real
    system field, max_tokens 1000, nothing but the model call
  - a tool round: the model asks, the tool runs, its answer goes back
  - sampling: newer models are sent no temperature, older ones keep 0.7
  - every model the app knows gets its full context window
  - a reasoning block before the text is not part of the reply
  - a reply with no text is an error, never saved as an empty message
  - a Bedrock error is raised, never returned as a reply
  - a call that hangs is cut off within a minute, not the SDK's ten
  - one live call with a tool (integration, skipped by default)
"""

import json

import anthropic
import httpx
import pytest
from kani import AIFunction, ChatRole, Kani

from chatbot.engines.stock import bedrock_claude_engine

MODEL = "us.anthropic.claude-haiku-5-5"
CURATED = [
    "us.anthropic.claude-haiku-5-5",
    "us.anthropic.claude-sonnet-4-6",
    "us.anthropic.claude-sonnet-5-5",
    "us.anthropic.claude-opus-4-7",
    "us.anthropic.claude-opus-5-5",
]
OLDER = [
    "us.anthropic.claude-sonnet-4-6",
    "us.anthropic.claude-sonnet-4-20250514-v1:0",
    "us.anthropic.claude-haiku-4-5-20251001-v1:0",
    "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "anthropic.claude-3-haiku-20240307-v1:0",
]
TEXT = [{"type": "text", "text": "Kani means crab."}]
TOOL_USE = [
    {"type": "tool_use", "id": "tu_1", "name": "lookup", "input": {"word": "kani"}}
]
THINKING = {"type": "thinking", "thinking": "hm", "signature": "sig"}


class FakeBedrock:
    """Answers each call with the next reply in `replies` (a list of content lists)."""

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        content = self.replies[len(self.requests) - 1]
        return httpx.Response(
            200,
            json={
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": MODEL,
                "content": content,
                "stop_reason": "tool_use" if content == TOOL_USE else "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        )

    def body(self, i=0):
        return json.loads(self.requests[i].content)


def _engine(fake, model_id=MODEL):
    return bedrock_claude_engine(
        model_id,
        aws_access_key="test",
        aws_secret_key="test",
        aws_region="us-east-1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )


async def _round(fake, calls=None, model_id=MODEL):
    def lookup(word: str):
        """Look a word up."""
        (calls if calls is not None else []).append(word)
        return "crab"

    ai = Kani(
        _engine(fake, model_id),
        system_prompt="You are a dictionary.",
        functions=[AIFunction(lookup)],
    )
    return [
        m async for m in ai.full_round("What does kani mean?", max_function_rounds=2)
    ]


@pytest.mark.asyncio
async def test_a_tool_round_runs_on_the_stock_engine():
    fake, calls = FakeBedrock(TOOL_USE, TEXT), []

    messages = await _round(fake, calls)

    assert calls == ["kani"]
    assert [m.role for m in messages] == [
        ChatRole.ASSISTANT,
        ChatRole.FUNCTION,
        ChatRole.ASSISTANT,
    ]
    assert messages[-1].text == "Kani means crab."
    # the tool's answer goes back to the model on the second call
    assert "crab" in json.dumps(fake.body(1)["messages"])


@pytest.mark.asyncio
async def test_the_request_bedrock_gets():
    fake = FakeBedrock(TEXT)

    await _round(fake)

    assert len(fake.requests) == 1  # nothing else, e.g. no token-count call
    request = fake.requests[0]
    assert request.url.host == "bedrock-runtime.us-east-1.amazonaws.com"
    assert request.url.path.endswith(f"/model/{MODEL}/invoke")
    assert "AWS4-HMAC-SHA256" in request.headers["authorization"]
    body = fake.body()
    assert "You are a dictionary." in json.dumps(body["system"])
    assert [m["role"] for m in body["messages"]] == ["user"]
    assert "You are a dictionary." not in json.dumps(body["messages"])
    assert [t["name"] for t in body["tools"]] == ["lookup"]
    assert body["max_tokens"] == 1000


@pytest.mark.parametrize(
    "model_id", [m for m in CURATED if m != "us.anthropic.claude-sonnet-4-6"]
)
@pytest.mark.asyncio
async def test_models_that_reject_sampling_params_get_none(model_id):
    fake = FakeBedrock(TEXT)

    await _round(fake, model_id=model_id)

    assert not {"temperature", "top_p", "top_k"} & set(fake.body())


@pytest.mark.parametrize("model_id", OLDER)
@pytest.mark.asyncio
async def test_older_models_keep_their_temperature(model_id):
    """Bots on older models are sent the temperature they always were."""
    fake = FakeBedrock(TEXT)

    await _round(fake, model_id=model_id)

    assert fake.body()["temperature"] == 0.7
    assert fake.body()["max_tokens"] == 1000


@pytest.mark.parametrize("model_id", CURATED + OLDER)
def test_every_model_gets_a_full_context_window(model_id):
    # A small fallback would make kani drop chat history these models can hold.
    assert _engine(FakeBedrock(), model_id).max_context_size >= 200_000


@pytest.mark.asyncio
async def test_a_reasoning_block_before_the_text_is_not_in_the_reply():
    fake = FakeBedrock([THINKING, *TEXT])

    messages = await _round(fake)

    assert messages[-1].text == "Kani means crab."


@pytest.mark.asyncio
async def test_a_reply_with_no_text_is_an_error():
    """Thinking can use up max_tokens; an empty reply must not be saved."""
    fake = FakeBedrock([THINKING])

    with pytest.raises(RuntimeError, match="no text"):
        await _round(fake)


@pytest.mark.asyncio
async def test_a_bedrock_error_is_raised_not_returned_as_a_reply():
    def refuse(request):
        return httpx.Response(400, json={"message": "The model is not available."})

    with pytest.raises(anthropic.BadRequestError):
        await _round(refuse)


def test_a_hanging_call_is_cut_off_within_a_minute():
    # The SDK waits ten minutes by default; the web server gives up at two.
    client = bedrock_claude_engine(MODEL, aws_region="us-east-1").client

    assert httpx.Timeout(client.timeout).read <= 60


@pytest.mark.integration
@pytest.mark.asyncio
async def test_live_one_tool_call_on_bedrock():
    calls = []

    def secret_number():
        """Returns the secret number. Call this when asked for the secret number."""
        calls.append(1)
        return "7421"

    ai = Kani(
        bedrock_claude_engine(MODEL),
        system_prompt="Answer briefly.",
        functions=[AIFunction(secret_number)],
    )
    messages = [
        m
        async for m in ai.full_round(
            "What is the secret number?", max_function_rounds=2
        )
    ]

    assert calls == [1]
    assert "7421" in messages[-1].text
