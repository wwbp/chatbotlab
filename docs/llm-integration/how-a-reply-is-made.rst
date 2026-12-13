How a Reply Is Made
===================

This page follows one participant message from the browser to the bot's reply,
and shows where each setting in the admin console takes effect. It is the
standard: the code follows this sequence, and where it does not yet, the gap is
listed at the end.

The short version
-----------------

1. The participant sends a message.
2. The message is checked by moderation.
3. The server gathers what the model needs: the bot's prompt, the persona, the
   survey answers and the earlier messages.
4. The model is called once and returns a reply.
5. The message, the reply and everything that was sent to the model are saved.
6. The reply goes back to the browser, which shows it with typing delays.

One message, step by step
-------------------------

.. mermaid::

   sequenceDiagram
      autonumber
      actor P as Participant
      participant W as Chat page
      participant S as ChatbotLab server
      participant M as Moderation
      participant C as Cache
      participant D as Database
      participant L as Model provider

      P->>W: types a message
      W->>S: POST /api/chatbot/
      S->>D: load the bot and its settings
      S->>M: check the message
      alt message is flagged
         S->>D: save the message and a warning, with the category
         S-->>W: a generic warning
      else message is fine
         S->>C: get earlier messages
         Note over S,D: if the cache is empty, they are read from the database
         S->>S: keep the latest messages only (transcript limit)
         S->>D: load the persona and survey answers for this conversation
         S->>S: build the system prompt
         S->>L: system prompt + earlier messages + new message
         L-->>S: reply
         S->>C: add the message and the reply
         S->>D: save both, with everything sent to the model
         S->>S: split the reply into chunks and work out typing delays
         S-->>W: reply, chunks and delays
         W-->>P: shows the reply, chunk by chunk
      end

Notes on the steps:

- **Step 4, moderation,** runs on the participant's message before anything
  else. A flagged message never reaches the model. The participant sees a
  generic warning and is not told the category.
- **Steps 7 to 9, history.** Earlier messages are kept in a cache for one hour
  so the database is not read on every message. The transcript limit is applied
  to the earlier messages only; the new message is always sent.
- **Step 11, the system prompt,** is built from the bot's prompt, the persona
  and the survey answers, always in the same order. See
  :doc:`system-prompt-format`.
- **Step 12, the model call.** One call per message. The server waits for the
  whole reply; nothing is streamed to the participant.
- **Step 15, the record.** Each saved message keeps the rendered system prompt
  and a structured copy of everything sent to the model, so any reply can be
  traced to its exact input.
- **Steps 16 to 18, pacing.** The server works out the chunks and delays; the
  chat page only plays them.

Starting a conversation
-----------------------

Before the first message, the chat page asks the server to start the
conversation.

.. mermaid::

   sequenceDiagram
      autonumber
      participant W as Chat page
      participant S as ChatbotLab server
      participant D as Database

      W->>S: start conversation (bot, participant, survey)
      S->>D: load the bot
      S->>S: pick one persona at random, if the bot has any
      S->>D: save the conversation, the persona and a copy of the bot's settings
      S->>D: save the bot's opening message, if it has one
      S-->>W: opening message and display settings

The persona is picked once and stays for the whole conversation. The copy of the
bot's settings is a record of how the bot was set up when the conversation
began; see *Settings take effect at once* below.

Follow-up when the participant goes quiet
-----------------------------------------

If follow-up is turned on, the chat page starts a timer after each reply. When
the idle time passes, it asks the server for a follow-up.

.. mermaid::

   sequenceDiagram
      autonumber
      participant W as Chat page
      participant S as ChatbotLab server
      participant D as Database
      participant L as Model provider

      W->>S: POST /api/followup/ (idle time reached)
      S->>D: load the bot, earlier messages, persona, survey answers
      S->>S: build the system prompt
      S->>L: system prompt + earlier messages + follow-up instruction
      L-->>S: reply
      S->>D: save the reply only
      S-->>W: reply

The follow-up instruction is sent to the model in the place of a participant
message. It is not saved as a message and the participant never sees it.

What each admin setting changes
-------------------------------

.. list-table::
   :header-rows: 1
   :widths: 26 34 40

   * - Admin section
     - Setting
     - Where it acts
   * - Basic Information
     - AI model
     - Which model is called, and through which provider (step 12).
   * - Configuration
     - Prompt
     - The instructions block of the system prompt (step 11).
   * - Configuration
     - Initial utterance
     - Saved as the bot's first message when the conversation starts.
   * - Personas
     - Personas
     - One is picked at random when the conversation starts and added to the
       system prompt on every message (step 11).
   * - Response Settings
     - Max transcript length
     - How many earlier messages are sent (step 9). ``0`` sends none; a
       negative number sends all.
   * - Response Settings
     - Chunk messages, humanlike delay
     - Whether the reply is split and paced (step 16).
   * - Humanlike Delay Configuration
     - Reading and writing speeds, jitter, pauses
     - The delays worked out in step 16.
   * - Survey Context
     - Enabled, preamble, in follow-up
     - Whether the participant's survey answers are added to the system prompt
       (step 11), and whether follow-ups get them too.
   * - Follow-up Settings
     - On idle, idle time, instruction, recurring
     - The timer on the chat page and the instruction sent to the model.
   * - Moderation Settings
     - A threshold per category
     - How strict the check in step 4 is for this bot. A site-wide switch can
       turn moderation off for every bot.
   * - Avatar Settings
     - Avatar type, prompt, image
     - What the chat page shows. Not sent to the model.

Settings take effect at once
----------------------------

Each message uses the bot's settings as they are at that moment. This is a
deliberate rule: a fix to a prompt or a setting reaches every conversation
straight away, including ones already under way.

The copy of the settings saved when a conversation starts is a record of how
the bot was set up at that point. It is not what later messages use. To see
exactly what the model was sent for any one message, read that message's saved
prompt (below).

**For a running study:** do not edit a bot that participants are talking to,
unless you mean to change it for all of them. To try a change, use *Save as
new* to make a copy and edit the copy.

What is saved for each message
------------------------------

- The text, who said it, and when.
- The rendered system prompt and the structured copy of everything sent to the
  model (see :doc:`system-prompt-format`).
- For a flagged message: the moderation category and scores.

See :doc:`../data/schema` for the tables.

Where the code does not yet follow this standard
------------------------------------------------

These are known gaps, listed so nobody is surprised by them.

- **Only participant messages are moderated.** Bot replies and follow-ups are
  not checked.
- **Follow-up is a second copy of the reply steps.** It must be kept in line
  with the main path by hand.
- **Voice messages use a different speaker label** (``participant`` where text
  uses ``user``), so they would be read as the bot's own turns if they were
  sent to the model.
- **Nothing is recorded beyond text.** There is no place yet for tool calls or
  sources, which web search will need.
