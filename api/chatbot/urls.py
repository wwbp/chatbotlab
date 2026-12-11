from django.conf import settings
from django.urls import path

from .corpus_export import corpus_export_view
from .services.avatar import AvatarAPIView, AvatarDetailAPIView
from .services.bots import BotDetailAPIView, ListBotsAPIView
from .services.conversation import InitializeConversationAPIView
from .services.followup import FollowupAPIView
from .services.keystroke import update_keystrokes
from .services.survey import survey_response
from .services.upload import get_presigned_url
from .services.voicechat import get_realtime_session, upload_voice_utterance
from .views import (
    ChatbotAPIView,
    db_access_keys,
    health_check,
    health_ready,
    test_upload,
)

urlpatterns = [
    path("health/", health_check, name="health_check"),
    # Under /api/ because CloudFront only forwards /api/* to the backend;
    # /health/ is reachable from the load balancer but not from the internet.
    path("api/health/ready/", health_ready, name="health_ready"),
    # The database bastion calls exactly this path.
    path("api/db-access/keys/", db_access_keys, name="db_access_keys"),
    # A study as a ConvoKit corpus, for ckviz; a personal token, not a session.
    path("api/export/corpus.zip", corpus_export_view, name="corpus_export"),
    path(
        "api/initialize_conversation/",
        InitializeConversationAPIView.as_view(),
        name="initialize_conversation",
    ),
    path("api/chatbot/", ChatbotAPIView.as_view(), name="chatbot_api"),
    path("api/followup/", FollowupAPIView.as_view(), name="followup_api"),
    path("api/bots/", ListBotsAPIView.as_view(), name="list_bots"),
    path("api/bots/<int:pk>/", BotDetailAPIView.as_view(), name="bot-detail"),
    path("api/update_keystrokes/", update_keystrokes, name="update_keystrokes"),
    path("api/survey_response/", survey_response, name="survey_response"),
    path("api/session/", get_realtime_session, name="get_realtime_session"),
    path(
        "api/upload_voice_utterance/",
        upload_voice_utterance,
        name="upload_voice_utterance",
    ),
    path("api/avatar/", AvatarAPIView.as_view(), name="avatar"),
    path(
        "api/avatar/<str:bot_name>/",
        AvatarDetailAPIView.as_view(),
        name="avatar-detail",
    ),
    path("api/avatar-upload/", get_presigned_url, name="avatar-upload"),
]

if settings.DEBUG:
    urlpatterns += [
        path("test-upload/", test_upload, name="test_upload"),
    ]
