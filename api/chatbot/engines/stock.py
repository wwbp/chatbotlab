"""Bedrock models through kani's own engines.

A route to a model is a client, not a new engine. Claude goes through kani's
Anthropic engine with the Anthropic SDK's Bedrock client; open-weight models and
OpenAI's GPT models go through kani's OpenAI engine pointed at Bedrock's
OpenAI-style endpoint. Both
sign each call with AWS credentials, so no API key is involved, and kani does
the rest (system prompt, tool calls, reasoning blocks).
"""

import json
import os

import boto3
import httpx
from anthropic import AsyncAnthropicBedrock
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from kani.engines.anthropic import AnthropicEngine
from kani.engines.anthropic.model_constants import CONTEXT_SIZES_BY_PREFIX
from kani.engines.openai import OpenAIEngine
from openai import AsyncOpenAI

MAX_TOKENS = 1000
TEMPERATURE = 0.7
# The SDKs wait ten minutes by default; the web server gives up at two.
TIMEOUT = 60.0

# Models that reject temperature/top_p (the 5.5 models reject any non-default
# value, so they are sent none). Every other model keeps its temperature, so
# bots on older models are sent what they always were. A new model that
# belongs here fails check_models until it is added.
_NO_SAMPLING_PARAMS = (
    "claude-opus-4-7",
    "claude-opus-4-8",
    "claude-haiku-5-5",
    "claude-sonnet-5-5",
    "claude-opus-5-5",
)

# The models served through Bedrock's OpenAI-style endpoint, each checked with
# a real tool call, and what kani's OpenAI engine is given for each.
# ponytail: 128k context for all is a safe floor, not each model's real limit;
# it only decides when old messages are dropped. Raise per model if needed.
_CHAT = {
    "max_context_size": 128_000,
    "api_type": "chat_completions",
    "max_tokens": MAX_TOKENS,
}
# OpenAI's GPT models take tools only in the Responses style. They reject
# max_tokens; the Responses limit also counts their reasoning, so it is four
# times the others': room to think, and still an upper limit on every request.
# store=False: Bedrock keeps no copy of the conversation.
_RESPONSES = {
    "max_context_size": 128_000,
    "api_type": "responses",
    "store": False,
    "max_output_tokens": 4 * MAX_TOKENS,
}
OPENAI_STYLE_MODELS = {
    # open weights
    "openai.gpt-oss-120b-1:0": _CHAT,
    "mistral.mistral-large-3-675b-instruct": _CHAT,
    "qwen.qwen3-next-80b-a3b": _CHAT,
    # Amazon's own
    "us.amazon.ergo-1.0": _CHAT,
    # OpenAI's own
    "us.openai.gpt-6.3-astra": _RESPONSES,
    "us.openai.gpt-6.2-sol": _RESPONSES,
}


def _region() -> str:
    return os.getenv("AWS_REGION", "us-east-1")


class _BedrockEngine:
    """What both Bedrock engines add on top of kani's."""

    async def prompt_len(self, messages, functions=None, **kwargs) -> int:
        # ponytail: no token-count call is made (Bedrock's Anthropic route has
        # none, and these are not OpenAI's tokenizers), so estimate at 3.2
        # characters per token, kani's own overestimate. It only decides when
        # old messages are dropped; use Bedrock's CountTokens API if exact
        # trimming matters.
        chars = sum(
            len(m.text or "")
            + len(json.dumps([tc.model_dump() for tc in m.tool_calls or []]))
            for m in messages
        )
        chars += sum(
            len(json.dumps(f.json_schema)) + len(f.desc or "") for f in functions or []
        )
        return int(chars / 3.2) + 1

    async def predict(self, messages, functions=None, **hyperparams):
        completion = await super().predict(messages, functions, **hyperparams)
        message = completion.message
        if not (message.text or "").strip() and not message.tool_calls:
            # E.g. thinking used up max_tokens. Fail like any other engine
            # error rather than save an empty reply to the conversation.
            raise RuntimeError("model returned no text")
        return completion


class BedrockClaudeEngine(_BedrockEngine, AnthropicEngine):
    """kani's Anthropic engine on Bedrock."""


class BedrockOpenAIEngine(_BedrockEngine, OpenAIEngine):
    """kani's OpenAI engine on Bedrock's OpenAI-style endpoint."""


class _SigV4(httpx.Auth):
    """Signs each request with AWS credentials, as the AWS SDKs do."""

    requires_request_body = True

    def __init__(self, credentials, region):
        self.credentials, self.region = credentials, region

    def auth_flow(self, request):
        # Sign only what cannot change on the way; the default chain's
        # credentials refresh themselves, so read them per request.
        signed = AWSRequest(
            method=request.method,
            url=str(request.url),
            data=request.content,
            headers={
                "host": request.url.netloc.decode(),
                "content-type": request.headers.get("content-type", "application/json"),
            },
        )
        SigV4Auth(self.credentials, "bedrock", self.region).add_auth(signed)
        request.headers.update(dict(signed.headers))
        yield request


def bedrock_claude_engine(model_id: str, **client_options) -> BedrockClaudeEngine:
    """The engine for one Bedrock Claude model.

    No credentials are passed: the client uses the default AWS chain, which is
    the instance role in production and the developer's own keys locally.
    """
    # "us.anthropic.claude-…" → "claude-…", the name kani's tables know.
    bare = model_id.split("anthropic.")[-1]
    client_options.setdefault("aws_region", _region())
    client_options.setdefault("timeout", TIMEOUT)
    sampling = (
        {} if bare.startswith(_NO_SAMPLING_PARAMS) else {"temperature": TEMPERATURE}
    )
    return BedrockClaudeEngine(
        model=model_id,
        client=AsyncAnthropicBedrock(**client_options),
        max_tokens=MAX_TOKENS,
        max_context_size=next(
            size for prefix, size in CONTEXT_SIZES_BY_PREFIX if bare.startswith(prefix)
        ),
        **sampling,
    )


def bedrock_openai_engine(
    model_id: str, *, region=None, credentials=None, transport=None
) -> BedrockOpenAIEngine:
    """The engine for one model on Bedrock's OpenAI-style endpoint.

    `credentials` and `transport` are for tests; by default the credentials
    come from the default AWS chain, as for Claude.
    """
    region = region or _region()
    client = AsyncOpenAI(
        base_url=f"https://bedrock-runtime.{region}.amazonaws.com/openai/v1",
        api_key="unused",  # the SDK insists on one; _SigV4 replaces the header
        http_client=httpx.AsyncClient(
            auth=_SigV4(credentials or boto3.Session().get_credentials(), region),
            transport=transport,
            timeout=TIMEOUT,
        ),
    )
    return BedrockOpenAIEngine(
        model=model_id, client=client, **OPENAI_STYLE_MODELS[model_id]
    )


def bedrock_engine(model_id: str):
    """The engine for any Bedrock model the app serves."""
    if "anthropic." in model_id:
        return bedrock_claude_engine(model_id)
    if model_id in OPENAI_STYLE_MODELS:
        return bedrock_openai_engine(model_id)
    raise ValueError(
        f"{model_id} is not a Bedrock model this app can serve. It serves Claude "
        f"models and: {', '.join(sorted(OPENAI_STYLE_MODELS))}."
    )
