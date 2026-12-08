# Seeds the local e2e stack (compose.yml runs it in `manage.py shell`):
# the three staff accounts, a bot to chat with, and one study whose numbers
# expected/local_study.json records. Idempotent. Never run against a real
# deployment.
import datetime as dt
import os
import sys

from chatbot.models import Bot, Conversation, Keystroke, SurveyResponse, Utterance
from django.contrib.auth.models import Group, User
from django.utils import timezone

# Refuses anywhere but the e2e stack: it sets passwords and adds data.
if os.environ.get("MOCK_LLM") != "true":
    print("seed.py runs only on the e2e stack (MOCK_LLM=true)", file=sys.stderr)
    raise SystemExit(1)

for env, role in (
    ("E2E_SUPERUSER", None),
    ("E2E_CONFIG_EDITOR", "Config editor"),
    ("E2E_DATA_VIEWER", "Data viewer"),
):
    username = os.environ[env]
    user, _ = User.objects.get_or_create(
        username=username, defaults={"email": f"{username}@example.com"}
    )
    user.is_staff = True
    user.is_superuser = role is None
    user.set_password(os.environ[f"{env}_PASSWORD"])
    user.save()
    if role:
        user.groups.set([Group.objects.get(name=role)])

Bot.objects.get_or_create(
    name="E2E Bot",
    defaults={
        "prompt": "You are a test bot.",
        "ai_model": Bot.get_default_model(),
        "initial_utterance": "Hi! I am the e2e bot.",
        "humanlike_delay": True,
        "chunk_messages": True,
    },
)

# Study "e2e-study": conditions A (2 conversations) and B (1), 6 utterances,
# 1 keystroke row (conversation 1), 1 survey response (conversation 2).
UTTERANCES = {"e2e-c1": ("A", 2), "e2e-c2": ("B", 3), "e2e-c3": ("A", 1)}
day = timezone.make_aware(dt.datetime(2026, 1, 15, 12))
for conversation_id, (group, n) in UTTERANCES.items():
    conversation, created = Conversation.objects.get_or_create(
        conversation_id=conversation_id,
        defaults={
            "bot_name": "E2E Bot",
            "participant_id": f"p-{conversation_id}",
            "study_name": "e2e-study",
            "user_group": group,
            "survey_id": "e2e-survey",
        },
    )
    if created:
        Conversation.objects.filter(pk=conversation.pk).update(started_time=day)
        for i in range(n):
            Utterance.objects.create(
                conversation=conversation,
                speaker_id="user" if i % 2 == 0 else "assistant",
                text=f"utterance {i}",
            )
Keystroke.objects.get_or_create(
    conversation_id="e2e-c1",
    defaults={
        "total_time_on_page": 10.0,
        "total_time_away_from_page": 0.0,
        "keystroke_count": 5,
        "timestamp": day,
    },
)
SurveyResponse.objects.get_or_create(
    survey_id="e2e-survey", participant_id="p-e2e-c2", defaults={"answers": {}}
)
print("e2e seed done")
