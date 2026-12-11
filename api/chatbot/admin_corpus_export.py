"""
The Corpus export page: a researcher makes or revokes their personal export
token (models.ExportToken) and copies the datasets.yaml line with which ckviz
downloads a study from GET /api/export/corpus.zip (corpus_export.py).

Wired into the admin by ChatbotLabAdminSite.get_urls (admin_site.py).
"""

from django.conf import settings
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.utils.text import slugify

from .corpus_export import may_export_corpus
from .models import Conversation, ExportToken

# The environment variable the lines read the token from. The token itself is
# never written into a line: datasets.yaml is a file people share.
TOKEN_VARIABLE = "CHATBOTLAB_EXPORT_TOKEN"


def _datasets(request):
    """One datasets.yaml line per study, as ckviz's `zip_url` kind reads it."""
    # Links come from SITE_URL: behind CloudFront the request does not carry
    # the public host. Without it (local development), from the request.
    endpoint = reverse("corpus_export")
    if settings.SITE_URL:
        endpoint = settings.SITE_URL.rstrip("/") + endpoint
    else:
        endpoint = request.build_absolute_uri(endpoint)
    names = (
        Conversation.objects.order_by("study_name")
        .values_list("study_name", flat=True)
        .distinct()
    )
    lines = []
    for name in names:
        study = {"study_name__isnull": "True"} if name is None else {"study_name": name}
        # urlencode leaves nothing YAML or ckviz could read as its own: no
        # quote, no backslash, and no "$" (ckviz fills in ${VAR} everywhere).
        # ponytail: two names with the same slug give the same key, and YAML
        # keeps the last; rename one by hand if that ever happens.
        lines.append(
            f'{slugify(name) or "unnamed"}: {{zip_url: "{endpoint}?{urlencode(study)}", '
            f'bearer: "${{{TOKEN_VARIABLE}}}", sha256_header: X-Export-Sha256}}'
        )
    return "\n".join(lines)


def corpus_export_page(request):
    # The endpoint's own rule, so the page is for exactly those it would serve.
    if not may_export_corpus(request):
        raise PermissionDenied

    token = notice = None
    action = request.POST.get("action")
    if action == "new":
        token = ExportToken.issue(request.user)
    elif action == "revoke":
        ExportToken.objects.filter(user=request.user).delete()
        notice = "Your token was revoked. It no longer works."

    record = ExportToken.objects.filter(user=request.user).first()
    return TemplateResponse(
        request,
        "admin/corpus_export.html",
        {
            **admin.site.each_context(request),
            "title": "Corpus export",
            "token": token,
            "notice": notice,
            "record": record,
            "expired": record and record.expires_at <= timezone.now(),
            "days": ExportToken.LIFETIME.days,
            "variable": TOKEN_VARIABLE,
            "datasets": _datasets(request),
        },
    )
