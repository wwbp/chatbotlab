"""
One study as a zipped ConvoKit corpus, the format ckviz reads.

ConvoKit (https://convokit.cornell.edu) keeps a corpus as five files:
utterances.jsonl, speakers.json, conversations.json, corpus.json, index.json.
This module writes them from plain rows; it does not touch the database, and
ConvoKit itself is not needed to write its format.

How ChatbotLab maps onto ConvoKit:

- conversation id: Conversation.conversation_id (the id the survey tool knows),
  so the corpus joins with the CSV exports and with survey data.
- utterance id: the Utterance primary key, as text.
- speaker: the conversation's participant_id for a participant, and
  "bot:<bot name>" for a bot, so one bot is one speaker across conversations.
- reply_to: the utterance before it in the same conversation. A chat is a
  line, not a tree. None for the first.
- timestamp: created_time in epoch seconds (UTC), with fractions.
- meta: the columns of the CSV exports (chatbot/admin.py, the Resources) and
  nothing more, so this export can never hold a field those do not.
"""

import io
import json
import zipfile

BOT = "assistant"  # Utterance.speaker_id of a bot; anything else is a person


def _json(value):
    return json.dumps(value, ensure_ascii=False)


def corpus_zip(name, conversations, utterances):
    """The zip, as bytes.

    conversations: dicts with conversation_id, participant_id, study_name,
        user_group, survey_id, bot_name, started_time.
    utterances: dicts with id, conversation_id (the conversation's
        conversation_id, not its primary key), speaker_id, bot_name, text,
        created_time, moderation_category. They must come grouped by
        conversation and in time order, and every one must belong to a
        conversation in `conversations`.

    Both may be one-pass iterators. Utterances are written as they are read,
    so only the compressed file is held in memory, never the rows.
    """
    convos = {
        c["conversation_id"]: {
            "participant_id": c["participant_id"],
            "study_name": c["study_name"],
            "condition": c["user_group"],
            "survey_id": c["survey_id"],
            "bot_name": c["bot_name"],
            "started_time": c["started_time"].isoformat(),
            "message_count": 0,
        }
        for c in conversations
    }
    speakers = {}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        with archive.open("utterances.jsonl", "w") as lines:
            previous = (None, None)  # (conversation id, utterance id)
            for u in utterances:
                convo_id, utterance_id = u["conversation_id"], str(u["id"])
                convo = convos[convo_id]
                if u["speaker_id"] == BOT:
                    speaker = f"bot:{u['bot_name'] or convo['bot_name']}"
                    speakers[speaker] = {"type": "bot"}
                else:
                    speaker = convo["participant_id"]
                    speakers[speaker] = {"type": "participant"}
                convo["message_count"] += 1
                row = {
                    "id": utterance_id,
                    "speaker": speaker,
                    "conversation_id": convo_id,
                    "reply_to": previous[1] if previous[0] == convo_id else None,
                    "timestamp": u["created_time"].timestamp(),
                    "text": u["text"],
                    "meta": {
                        "speaker_id": u["speaker_id"],
                        "bot_name": u["bot_name"],
                        "moderation_category": u["moderation_category"],
                    },
                }
                lines.write((_json(row) + "\n").encode())
                previous = (convo_id, utterance_id)
        archive.writestr("speakers.json", _json(speakers))
        archive.writestr("conversations.json", _json(convos))
        archive.writestr("corpus.json", _json({"name": name, "source": "ChatbotLab"}))
        # ConvoKit wants the file; with empty indexes it works the types out
        # from the data as it loads.
        archive.writestr(
            "index.json",
            _json(
                {
                    "utterances-index": {},
                    "speakers-index": {},
                    "conversations-index": {},
                    "overall-index": {},
                    "version": 1,
                }
            ),
        )
    return buffer.getvalue()
