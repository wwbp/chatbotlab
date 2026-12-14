AI Models
=========

Each bot is assigned one model in the admin console, under **Basic
Information → AI model**. This page lists the models offered for new bots and
how ChatbotLab reaches them.

Models offered for new bots
---------------------------

.. list-table::
   :header-rows: 1
   :widths: 34 22 44

   * - Model
     - Reached through
     - Notes
   * - Claude Haiku 5.5
     - Amazon Bedrock
     - Fastest and cheapest Claude model.
   * - Claude Sonnet 4.6, Claude Sonnet 5.5
     - Amazon Bedrock
     - A balance of quality and speed.
   * - Claude Opus 4.7, Claude Opus 5.5
     - Amazon Bedrock
     - Highest quality, slower and more costly.
   * - GPT-OSS 120B (open weights)
     - Amazon Bedrock
     - OpenAI's open-weight model.
   * - Mistral Large 3 (open weights)
     - Amazon Bedrock
     - Open-weight model from Mistral AI.
   * - Qwen3 Next 80B (open weights)
     - Amazon Bedrock
     - Open-weight model from Alibaba's Qwen team.
   * - GPT-6.3 Astra, GPT-6.2 Sol
     - Amazon Bedrock
     - OpenAI's current models, with no OpenAI key.
   * - Amazon Ergo 1.0
     - Amazon Bedrock
     - Amazon's own model. AWS describes it as built for software engineering
       work, so try it on your prompt before choosing it for a conversation.

Every model on this list is checked with a real call before it is offered.

Amazon Bedrock is the main provider
-----------------------------------

ChatbotLab reaches models through Amazon Bedrock wherever Bedrock hosts them.

- **No API key.** The server signs each call with its own AWS role.
- **Data stays in your AWS account.** Models on Bedrock run inside AWS; the
  text of a conversation is not sent to the company that made the model.
- **One place to see usage.** Calls appear in your AWS account's logs and bill.

Open-weight models are hosted by AWS in the same way. "Open weights" means the
model itself is published, which matters for studies that need a model others
can run and inspect.

Models that are no longer offered
---------------------------------

A model that its provider retires is marked *not offered for new bots*. Bots
already on it keep their setting, so old studies' records stay as they were,
but such a bot cannot reply until it is moved to a current model.

The GPT models reached through OpenAI's own API (GPT-4o Mini, GPT-4.1, GPT-5
Mini) are in this group, but they still answer: bots already on them keep
working, through the OpenAI API key. New bots use GPT-6 on Bedrock instead.

Meta's Llama models are also in this group, and do not answer: AWS is retiring every Llama model it
hosts, with removal on 30 March 2027.

To see which models answer right now, an administrator can run
``python manage.py check_models``, which sends one short message to each
offered model.

Choosing a model
----------------

- *Smaller models* (Claude Haiku) are faster and cheaper, and
  usually enough for short, scripted conversations.
- *Larger models* (Claude Opus) write more fluently and follow long prompts
  more closely, with longer waits and higher cost.
- For a comparison between closed and open models, pair one Claude or GPT
  model with one open-weight model and keep the bot's prompt the same.
