"""Claude on Bedrock through kani's own Anthropic engine.

A route to a model is a client, not a new engine: the Anthropic SDK's Bedrock
client signs each call with AWS credentials, and kani's engine does the rest
(system prompt, tool calls, reasoning blocks).
"""

import json
import os

from anthropic import AsyncAnthropicBedrock
from kani.engines.anthropic import AnthropicEngine
from kani.engines.anthropic.model_constants import CONTEXT_SIZES_BY_PREFIX

MAX_TOKENS = 1000
TEMPERATURE = 0.7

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


def _bare(model_id: str) -> str:
    """ "us.anthropic.claude-…" → "claude-…", the name kani's tables know."""
    return model_id.split("anthropic.")[-1]


class BedrockClaudeEngine(AnthropicEngine):
    """kani's Anthropic engine, minus the one call Bedrock does not serve."""

    async def prompt_len(self, messages, functions=None, **kwargs) -> int:
        # ponytail: Bedrock has no token-count call, so estimate at 3.2 characters
        # per token (kani's own overestimate). It only decides when old messages
        # are dropped; use Bedrock's CountTokens API if exact trimming matters.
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


def bedrock_claude_engine(model_id: str, **client_options) -> BedrockClaudeEngine:
    """Build the engine for one Bedrock Claude model.

    No credentials are passed: the client uses the default AWS chain, which is
    the instance role in production and the developer's own keys locally.
    """
    bare = _bare(model_id)
    client_options.setdefault("aws_region", os.getenv("AWS_REGION", "us-east-1"))
    # The SDK waits ten minutes by default; the old boto3 client waited 60 s.
    client_options.setdefault("timeout", 60.0)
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
