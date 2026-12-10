import json
import logging

from django.core.cache import cache
from django.db import connection
from django.http import HttpResponse, JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET

from .models import DatabaseAccess
from .services.post_processing import (
    _DEFAULT_BOT_CONFIG,
    calculate_typing_delays,
    human_like_chunks,
)
from .services.runchat import BotNotFound, ConversationNotFound, run_chat_round

logger = logging.getLogger(__name__)


def health_check(request):
    # Liveness only, on purpose: this is the load balancer / Elastic Beanstalk
    # health check path. If it queried the database, a brief database blip
    # would mark every instance unhealthy at once and trigger replacements.
    # Dependency checks live in health_ready below.
    return JsonResponse({"status": "ok"})


def _check_database():
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        cursor.fetchone()


def _check_cache():
    # Round-trip rather than trust set(): django-redis runs with
    # IGNORE_EXCEPTIONS, so a dead Redis drops the write and returns None on
    # the read instead of raising.
    cache.set("health:ready", "ok", 30)
    if cache.get("health:ready") != "ok":
        raise RuntimeError("cache round-trip failed")


@never_cache
def health_ready(request):
    """
    Readiness: can this deployment reach its database and cache?

    Polled by scripts/smoke.sh after a deploy, not by the load balancer. The
    body names which check failed and nothing else — the exception (hostnames,
    credentials) goes to the server log only.
    """
    checks = {}
    for name, check in (("database", _check_database), ("cache", _check_cache)):
        try:
            check()
            checks[name] = "ok"
        except Exception:
            logger.exception("Readiness check failed: %s", name)
            checks[name] = "failed"
    ok = all(result == "ok" for result in checks.values())
    return JsonResponse(
        {"status": "ok" if ok else "unavailable", "checks": checks},
        status=200 if ok else 503,
    )


@require_GET
def db_access_keys(request):
    """
    The SSH public keys the database bastion trusts now, one per line.

    No login: the bastion's sshd asks at every sign-in and has no credentials,
    and public keys are public. Nothing else goes in the body: no names, no
    addresses. Not in the access log (access_log.classify): it is not staff
    activity.
    """
    keys = DatabaseAccess.objects.active().values_list("public_key", flat=True)
    return HttpResponse(
        "".join(f"{key}\n" for key in keys),
        content_type="text/plain",
        headers={"Cache-Control": "no-store"},
    )


@csrf_exempt
def test_upload(request):
    """Simple test endpoint to check if file uploads work"""
    if request.method == "POST":
        if request.FILES:
            file_info = []
            for field_name, uploaded_file in request.FILES.items():
                file_info.append(
                    {
                        "field_name": field_name,
                        "file_name": uploaded_file.name,
                        "file_size": uploaded_file.size,
                        "content_type": uploaded_file.content_type,
                    },
                )
            return JsonResponse(
                {
                    "status": "success",
                    "message": "File upload test successful",
                    "files": file_info,
                },
            )
        else:
            return JsonResponse(
                {
                    "status": "error",
                    "message": "No files received",
                },
                status=400,
            )
    else:
        return JsonResponse(
            {
                "status": "error",
                "message": "Only POST method allowed",
            },
            status=405,
        )


@method_decorator(csrf_exempt, name="dispatch")
class ChatbotAPIView(View):
    async def post(self, request, *args, **kwargs):
        # Hoisted above the try so they're available for error logging even if
        # body parsing itself fails.
        conversation_id = bot_name = participant_id = None
        try:
            data = json.loads(request.body)
            message = data.get("message", "").strip()
            bot_name = data.get("bot_name", "").strip()
            conversation_id = data.get("conversation_id")
            participant_id = data.get("participant_id")

            if not message or not bot_name or not conversation_id:
                return JsonResponse({"error": "Missing required fields."}, status=400)

            # run_chat_round returns (response_text, bot) — bot already fetched inside,
            # no second DB query needed here.
            response_text, bot = await run_chat_round(
                bot_name=bot_name,
                conversation_id=conversation_id,
                participant_id=participant_id,
                message=message,
            )

            if bot is not None:
                use_chunks = bot.chunk_messages
                use_humanlike_delay = bot.humanlike_delay
                response_chunks = (
                    human_like_chunks(response_text) if use_chunks else [response_text]
                )
                delay_data = calculate_typing_delays(message, response_chunks, bot)
            else:
                # bot is None only for the [FOLLOW-UP REQUEST] guard path (shouldn't
                # reach here in practice, but handle gracefully).
                use_chunks = True
                use_humanlike_delay = True
                response_chunks = [response_text]
                delay_data = calculate_typing_delays(
                    message, response_chunks, _DEFAULT_BOT_CONFIG
                )

            delay_config = {
                "reading_time": delay_data["reading_time"],
                "min_reading_delay": delay_data["min_reading_delay"],
                "response_segments": delay_data["response_segments"],
            }

            return JsonResponse(
                {
                    "message": message,
                    "response": response_text,
                    "response_chunks": response_chunks,  # Keep for backward compatibility
                    "bot_name": bot_name,
                    "humanlike_delay": use_humanlike_delay,
                    "chunk_messages": use_chunks,
                    "delay_config": delay_config,
                },
                status=200,
            )

        except BotNotFound:
            # A bot_name with no row is a client error, not a server fault.
            # 404 matches what /api/initialize_conversation/ and the avatar
            # endpoints already return for exactly this condition. Imported as
            # an exception rather than caught as Bot.DoesNotExist so this module
            # still does not import the Bot model — see
            # test_views_does_not_import_bot_model.
            logger.warning(
                "ChatbotAPIView: bot not found "
                "[conversation_id=%s bot_name=%s participant_id=%s]",
                conversation_id,
                bot_name,
                participant_id,
            )
            return JsonResponse(
                {"error": f"No bot found with the name '{bot_name}'."},
                status=404,
            )

        except ConversationNotFound:
            # Missing conversation row is a client error (never initialized /
            # deleted), not a server fault — return 400, not a generic 500.
            logger.warning(
                "ChatbotAPIView: conversation not found "
                "[conversation_id=%s bot_name=%s participant_id=%s]",
                conversation_id,
                bot_name,
                participant_id,
            )
            return JsonResponse(
                {
                    "error": "Conversation not found. "
                    "Please initialize the conversation first."
                },
                status=400,
            )

        except Exception as e:
            # logger.exception attaches the full traceback (exc_info) at ERROR
            # level; we also surface the exception TYPE and request context so a
            # 500 is diagnosable from one log line instead of a bare message.
            logger.exception(
                "❌ [ERROR] ChatbotAPIView %s: %s "
                "[conversation_id=%s bot_name=%s participant_id=%s]",
                type(e).__name__,
                e,
                conversation_id,
                bot_name,
                participant_id,
            )
            return JsonResponse({"error": "An unexpected error occurred."}, status=500)
