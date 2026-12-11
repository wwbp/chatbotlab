"""
GET /api/export/corpus.zip: one study as a zipped ConvoKit corpus, for an
analysis tool (ckviz) that cannot open a browser session. It sends the user's
personal token (models.ExportToken) as "Authorization: Bearer <token>".

This hands participant data to whoever holds a token, so:

- The token only says who is asking. What they get is decided from their
  account now, by the rule of the Studies export page: an active staff user
  whom the Conversation and the Utterance admin both let export.
- The token is read from the Authorization header and nowhere else. A URL is
  kept in server logs, proxies and shell history.
- A token that is missing, malformed, unknown, expired, revoked or older
  than the user's password gets one and the same 401, before the study is
  looked at.
- Every answer to a known user goes in the access log (the middleware does
  not see this path: there is no session). A refused token does not: anyone
  on the internet could fill the table. It goes to the application log.
"""

import hashlib
import hmac
import logging

from django.contrib import admin
from django.db.models import F
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.utils.text import slugify
from django.views.decorators.http import require_GET

from .access_log import _write as write_access_log
from .access_log import client_ip
from .admin_studies import study_conversations
from .models import AccessLog, Conversation, ExportToken, Utterance
from .services.convokit_corpus import corpus_zip
from .utils.rate_limit import within_rate_limit

logger = logging.getLogger(__name__)

# A lab can share one address, and a download is one request. Counted before
# the token is read, so it also slows guessing and repeated heavy downloads.
REQUESTS_PER_MINUTE_PER_IP = 30


def _refuse(status, message, **headers):
    return JsonResponse(
        {"error": message},
        status=status,
        headers={"Cache-Control": "no-store", **headers},
    )


def may_export_corpus(request):
    """The rule of the Studies export page (admin_studies.studies_export_view)
    for the two tables a corpus is made of: each table's own admin decides.
    Plus what the admin site asks of everyone: active and staff."""
    return admin.site.has_permission(request) and all(
        admin.site.get_model_admin(model).has_export_permission(request)
        for model in (Conversation, Utterance)
    )


def _token_user(request):
    """The user whose token the request carries, or None: no such token, it
    has expired, or the user's password has changed since it was made."""
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    digest = ExportToken.hash(token.strip())
    found = (
        ExportToken.objects.select_related("user")
        .filter(token_hash=digest, expires_at__gt=timezone.now())
        .first()
    )
    # The database compares with its collation (case does not count) and may
    # stop at the first differing byte; this comparison is exact and takes
    # the same time whatever differs.
    if (
        found
        and hmac.compare_digest(found.token_hash, digest)
        and hmac.compare_digest(
            found.password_fingerprint, found.user.get_session_auth_hash()
        )
    ):
        return found.user
    return None


def _corpus(request):
    if not may_export_corpus(request):
        return _refuse(403, "Your account may not export this data.")
    try:
        conversations = study_conversations(request.GET)
    except ValueError as error:
        return _refuse(400, str(error))
    if not conversations.exists():
        return _refuse(404, "No conversations match this study and these filters.")

    # The columns of the CSV exports (chatbot/admin.py, the Resources).
    utterances = (
        Utterance.objects.filter(conversation__in=conversations)
        .order_by("conversation_id", "created_time", "pk")
        .values(
            "id",
            "speaker_id",
            "bot_name",
            "text",
            "created_time",
            "moderation_category",
            convo=F("conversation__conversation_id"),
        )
    )
    name = request.GET.get("study_name") or "unnamed"
    # ponytail: the zip is built in memory, like the study export, and the
    # MySQL driver holds the whole result set while it is read. The SHA-256
    # header has to be sent before the body, so the body cannot be streamed
    # as it is made. Fine up to about 100k utterances; beyond that, build
    # into a temporary file and send that, or build in a background job.
    body = corpus_zip(
        name,
        conversations.values(
            "conversation_id",
            "participant_id",
            "study_name",
            "user_group",
            "survey_id",
            "bot_name",
            "started_time",
        ).iterator(),
        ({**u, "conversation_id": u["convo"]} for u in utterances.iterator()),
    )
    return HttpResponse(
        body,
        content_type="application/zip",
        headers={
            # ckviz refuses the download unless this matches (sha256_header).
            "X-Export-Sha256": hashlib.sha256(body).hexdigest(),
            "Cache-Control": "no-store",
            "Content-Disposition": content_disposition_header(
                True, f"corpus-{slugify(name) or 'unnamed'}.zip"
            ),
        },
    )


@require_GET
def corpus_export_view(request):
    ip = client_ip(request)
    if not within_rate_limit(f"corpus-export-ip:{ip}", REQUESTS_PER_MINUTE_PER_IP, 60):
        return _refuse(429, "Too many requests. Try again in a minute.")
    user = _token_user(request)
    if user is None:
        logger.warning("corpus export: token refused (from %s)", ip)
        return _refuse(
            401, "Missing, invalid or expired token.", **{"WWW-Authenticate": "Bearer"}
        )
    # The export rule asks the admins, and they ask request.user.
    request.user = user
    response = _corpus(request)
    write_access_log(
        request, user, AccessLog.Action.EXPORT, status_code=response.status_code
    )
    return response
