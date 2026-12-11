"""
The ConvoKit corpus of one study (chatbot.services.convokit_corpus), which
ckviz downloads as a zip.

ConvoKit is not installed here, so the zip is read the way ckviz reads one
(convokit-viz, src/ckviz/datasets.py `unpack` and `corpus_dir`, then ConvoKit's
Corpus loader): safe member names, the five ConvoKit files next to each other,
and every utterance pointing at a speaker, a conversation and an earlier
utterance that exist. No database: the builder takes plain rows.
"""

import datetime as dt
import io
import json
import zipfile
from pathlib import PurePosixPath

from chatbot.services.convokit_corpus import corpus_zip

T0 = dt.datetime(2026, 3, 1, 9, 0, 0, tzinfo=dt.UTC)


def _conversation(conversation_id, participant_id, **extra):
    return {
        "conversation_id": conversation_id,
        "participant_id": participant_id,
        "study_name": "stress",
        "user_group": "warm",
        "survey_id": "SV_1",
        "bot_name": "Sage",
        "started_time": T0,
        **extra,
    }


def _utterance(pk, conversation_id, speaker_id, text, seconds, **extra):
    return {
        "id": pk,
        "conversation_id": conversation_id,
        "speaker_id": speaker_id,
        "bot_name": "Sage" if speaker_id == "assistant" else None,
        "text": text,
        "created_time": T0 + dt.timedelta(seconds=seconds),
        "moderation_category": None,
        **extra,
    }


CONVERSATIONS = [
    _conversation("R_one", "P1"),
    _conversation("R_two", "P2", user_group=None),
    _conversation("R_empty", "P3"),  # opened the chat, never wrote
]
UTTERANCES = [
    _utterance(11, "R_one", "assistant", "Hello. How was your day?", 0),
    _utterance(12, "R_one", "user", "Fine, thanks — café ☕", 30.5),
    _utterance(13, "R_one", "assistant", "Glad to hear it.", 33),
    # Voice chat stores the participant as "participant", not "user".
    _utterance(21, "R_two", "participant", "=1+1", 60),
    _utterance(
        22, "R_two", "assistant", "Let us stay on topic.", 62, moderation_category="x"
    ),
]


def _read(body):
    """What ckviz does with a download, as far as it can be done without
    ConvoKit. Returns (utterances, speakers, conversations, corpus)."""
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        names = archive.namelist()
        for name in names:
            path = PurePosixPath(name)
            assert not path.is_absolute()
            assert ".." not in path.parts
            assert not name.lower().endswith(".p")  # ckviz refuses pickles
        # corpus_dir: utterances.jsonl at the top, or in one single folder.
        (lines,) = [n for n in names if PurePosixPath(n).name == "utterances.jsonl"]
        folder = PurePosixPath(lines).parent

        def load(filename):
            return json.loads(archive.read(str(folder / filename)))

        index = load("index.json")
        for key in ("utterances", "speakers", "conversations", "overall"):
            assert isinstance(index[f"{key}-index"], dict)
        utterances = [
            json.loads(line) for line in archive.read(lines).decode().splitlines()
        ]
        return (
            utterances,
            load("speakers.json"),
            load("conversations.json"),
            load("corpus.json"),
        )


def test_zip_is_a_convokit_corpus_ckviz_can_read():
    utterances, speakers, conversations, corpus = _read(
        corpus_zip("stress", CONVERSATIONS, UTTERANCES)
    )

    assert corpus["name"] == "stress"
    assert len(utterances) == 5
    seen = set()
    for utterance in utterances:
        assert set(utterance) == {
            "id",
            "speaker",
            "conversation_id",
            "reply_to",
            "timestamp",
            "text",
            "meta",
        }
        assert isinstance(utterance["id"], str)
        assert utterance["id"] not in seen
        assert utterance["speaker"] in speakers
        assert utterance["conversation_id"] in conversations
        # A reply points at an utterance already read: no forward references.
        assert utterance["reply_to"] is None or utterance["reply_to"] in seen
        assert isinstance(utterance["timestamp"], int | float)
        seen.add(utterance["id"])


def test_each_conversation_is_one_chain_in_time_order():
    utterances, _, _, _ = _read(corpus_zip("stress", CONVERSATIONS, UTTERANCES))

    assert [(u["id"], u["conversation_id"], u["reply_to"]) for u in utterances] == [
        ("11", "R_one", None),
        ("12", "R_one", "11"),
        ("13", "R_one", "12"),
        ("21", "R_two", None),
        ("22", "R_two", "21"),
    ]
    assert utterances[1]["timestamp"] == T0.timestamp() + 30.5


def test_participants_and_bots_are_different_speakers():
    utterances, speakers, _, _ = _read(corpus_zip("stress", CONVERSATIONS, UTTERANCES))

    assert [u["speaker"] for u in utterances] == [
        "bot:Sage",
        "P1",
        "bot:Sage",
        "P2",
        "bot:Sage",
    ]
    # P3 never wrote, so is no speaker; the conversation is still listed.
    assert speakers == {
        "bot:Sage": {"type": "bot"},
        "P1": {"type": "participant"},
        "P2": {"type": "participant"},
    }


def test_text_and_meta_carry_the_export_columns_unchanged():
    utterances, _, conversations, _ = _read(
        corpus_zip("stress", CONVERSATIONS, UTTERANCES)
    )

    assert utterances[1]["text"] == "Fine, thanks — café ☕"
    # JSON, not a spreadsheet: no formula escaping, as in the JSON exports.
    assert utterances[3]["text"] == "=1+1"
    assert utterances[4]["meta"] == {
        "speaker_id": "assistant",
        "bot_name": "Sage",
        "moderation_category": "x",
    }
    assert conversations["R_two"] == {
        "participant_id": "P2",
        "study_name": "stress",
        "condition": None,
        "survey_id": "SV_1",
        "bot_name": "Sage",
        "started_time": "2026-03-01T09:00:00+00:00",
        "message_count": 2,
    }
    assert conversations["R_empty"]["message_count"] == 0


def test_rows_may_come_from_a_one_pass_iterator():
    """The endpoint hands in a database cursor, which can be read only once."""
    body = corpus_zip("stress", iter(CONVERSATIONS), iter(UTTERANCES))

    assert len(_read(body)[0]) == 5
