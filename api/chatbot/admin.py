import datetime as dt
import io
import json
import logging
import numbers
import re
import time
import uuid

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.admin.options import IncorrectLookupParameters
from django.contrib.admin.views.main import PAGE_VAR
from django.contrib.admin.widgets import AdminTextareaWidget
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import Group, User
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Count, Exists, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import format_html, format_html_join
from django.utils.http import urlencode
from django.utils.safestring import mark_safe
from django.utils.timezone import localtime
from explorer import admin as explorer_admin  # noqa: F401 (registers its models)
from explorer.exporters import CSVExporter
from explorer.models import DatabaseConnection, ExplorerValue, Query
from import_export import resources
from import_export.admin import ExportMixin
from import_export.fields import Field
from import_export.formats import base_formats
from PIL import Image
from simple_history.admin import SimpleHistoryAdmin

from .access_log import client_ip
from .admin_studies import in_date_range
from .email_backend import describe_error
from .models import (
    MODERATION_CATEGORIES,
    AccessLog,
    Avatar,
    Bot,
    Conversation,
    Keystroke,
    Model,
    ModerationSettings,
    Persona,
    SurveyIngestToken,
    SurveyResponse,
    Utterance,
)
from .services import web_search
from .services.avatar import generate_avatar
from .services.s3_helper import delete, get_presigned_url, upload
from .staff_auth import send_set_password_email
from .utils.rate_limit import within_rate_limit

# Get logger for this module
logger = logging.getLogger(__name__)


LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_ATTEMPTS_PER_IP = 30  # a lab can share one address
LOGIN_ATTEMPTS_PER_USERNAME = 10


class ThrottledLoginForm(AdminAuthenticationForm):
    """Admin sign-in that refuses guessing before it reaches authenticate().

    Counts every attempt, not just failures: simpler, and a real person never
    signs in 10 times in 15 minutes. A refused attempt never calls
    authenticate(), so it writes no login_failed row to the access log.
    """

    def clean(self):
        username = (self.cleaned_data.get("username") or "").lower()
        ip_ok = within_rate_limit(
            f"login-ip:{client_ip(self.request)}",
            LOGIN_ATTEMPTS_PER_IP,
            LOGIN_WINDOW_SECONDS,
        )
        user_ok = within_rate_limit(
            f"login-user:{username}", LOGIN_ATTEMPTS_PER_USERNAME, LOGIN_WINDOW_SECONDS
        )
        if not (ip_ok and user_ok):
            raise ValidationError(
                "Too many sign-in attempts. Try again in 15 minutes.",
                code="throttled",
            )
        return super().clean()


admin.site.login_form = ThrottledLoginForm


class AvatarImageField(forms.FileField):
    """Custom form field for avatar image upload with validation"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.widget.attrs.update(
            {
                "accept": "image/*",
                "class": "avatar-upload-field",
            },
        )

    def clean(self, data, initial=None):
        """Validate and process uploaded image"""
        if not data:
            return initial

        # Validate file type
        if not data.content_type.startswith("image/"):
            raise ValidationError("Please upload a valid image file.")

        # Validate file size (max 5MB)
        if data.size > 5 * 1024 * 1024:
            raise ValidationError("Image file size must be less than 5MB.")

        return data


# Label for models outside the curated list. Not "dead": some still answer.
NOT_OFFERED = "(not offered for new bots)"


class BotAdminForm(forms.ModelForm):
    """Custom form for Bot admin with avatar upload functionality"""

    avatar_image = AvatarImageField(
        required=False,
        help_text="Upload an image for the bot avatar. Will be processed and stored in S3.",
    )

    remove_avatar = forms.BooleanField(
        required=False,
        label="Remove Avatar",
        help_text="Check this box to remove the current avatar and set avatar type to 'none'.",
    )

    class Meta:
        model = Bot
        fields = "__all__"
        # BotAdmin shortens every other textarea to 3 rows; the prompt is long.
        widgets = {"prompt": AdminTextareaWidget}

    def clean(self):
        cleaned_data = super().clean()
        ai_model = cleaned_data.get("ai_model")

        if not ai_model:
            raise ValidationError(
                {
                    "ai_model": "A model must be selected. Bots cannot function without a model.",
                },
            )

        if cleaned_data.get("web_search") == "listed_sites" and not web_search.sites_of(
            Bot(web_search_sites=cleaned_data.get("web_search_sites"))
        ):
            raise ValidationError(
                {
                    "web_search_sites": "List at least one site, or choose another web search setting.",
                },
            )

        # Validate follow-up configuration
        follow_up_on_idle = cleaned_data.get("follow_up_on_idle")
        follow_up_instruction_prompt = cleaned_data.get("follow_up_instruction_prompt")

        if follow_up_on_idle and not follow_up_instruction_prompt:
            raise ValidationError(
                {
                    "follow_up_instruction_prompt": "Follow-up instruction prompt is required when follow-up is enabled.",
                },
            )

        return cleaned_data

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._limit_models_to_active()
        if self.instance and self.instance.pk:
            # Show current avatar if exists
            try:
                from .models import Avatar

                avatar = Avatar.objects.filter(
                    bot=self.instance,
                    bot_conversation__isnull=True,
                ).first()
                if avatar and avatar.chatbot_avatar:
                    # Check if we're in local development
                    import os

                    is_local = os.getenv("BACKEND_ENVIRONMENT") == "local"

                    if is_local:
                        # For local development, serve from media directory
                        from pathlib import Path

                        from django.conf import settings

                        local_path = (
                            Path(settings.MEDIA_ROOT)
                            / "avatars"
                            / avatar.chatbot_avatar
                        )
                        if local_path.exists():
                            image_url = f"/media/avatars/{avatar.chatbot_avatar}"
                            self.fields["avatar_image"].help_text = format_html(
                                '<div class="current-avatar-section"><strong>Current Avatar:</strong><br>'
                                '<img src="{}" alt="Current Avatar" class="current-avatar" /><br>'
                                "<small>{}</small></div>",
                                image_url,
                                avatar.chatbot_avatar,
                            )
                        else:
                            self.fields[
                                "avatar_image"
                            ].help_text = f"Current avatar: {avatar.chatbot_avatar} (file not found)"
                    else:
                        # Production: Get presigned URL for current avatar
                        image_url = get_presigned_url(
                            "avatar",
                            avatar.chatbot_avatar,
                            expiration=3600,
                        )
                        if image_url:
                            self.fields["avatar_image"].help_text = format_html(
                                '<div class="current-avatar-section"><strong>Current Avatar:</strong><br>'
                                '<img src="{}" alt="Current Avatar" class="current-avatar" /><br>'
                                "<small>{}</small></div>",
                                image_url,
                                avatar.chatbot_avatar,
                            )
                        else:
                            self.fields[
                                "avatar_image"
                            ].help_text = f"Current avatar: {avatar.chatbot_avatar}"

                    # Show remove avatar option only when there's an existing avatar
                else:
                    # Hide remove avatar option if no avatar exists
                    self.fields["remove_avatar"].widget = forms.HiddenInput()
            except Exception:
                # Hide remove avatar option on error
                self.fields["remove_avatar"].widget = forms.HiddenInput()
        else:
            # Hide remove avatar option for new bots
            self.fields["remove_avatar"].widget = forms.HiddenInput()

    def _limit_models_to_active(self):
        """
        Offer only active models — plus the bot's own model, even if retired.

        Bots on retired models are frozen, not migrated: changing a study bot's
        model would change the study. So the current model stays selectable
        (and saving the bot keeps it), but no bot can move *to* a retired one.
        """
        field = self.fields.get("ai_model")
        if field is None:
            return
        # The bot's model as saved now, read from the database: on the history
        # revert view self.instance is an old version, whose model must not
        # count as "current" (that would let a revert move the bot onto it).
        current = (
            Bot.objects.filter(pk=self.instance.pk)
            .values_list("ai_model_id", flat=True)
            .first()
        )
        field.queryset = Model.objects.select_related("provider").filter(
            Q(is_active=True, provider__is_active=True) | Q(pk=current)
        )
        field.label_from_instance = lambda m: (
            f"{m} {NOT_OFFERED}" if m.retired else str(m)
        )
        if current and Model.objects.get(pk=current).retired:
            field.help_text = (
                "This model is not offered for new bots. This bot keeps it so the "
                "study's record stays as it was. It may no longer answer; check "
                "with: manage.py check_models --all"
            )


class BaseAdmin(admin.ModelAdmin):
    """Base admin class with common styling and functionality"""

    def get_list_display(self, request):
        """Add custom styling to list display"""
        list_display = super().get_list_display(request)
        return list_display


class ReadOnlyDataAdmin(BaseAdmin):
    """For participant data: view and delete only, for everyone.

    These tables have no edit history, so an admin edit would change research
    data with no trace. Delete stays (a participant withdraws). Corrections
    need a recorded management command, not the admin.
    """

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class HistoryAdmin(SimpleHistoryAdmin, BaseAdmin):
    """For models with HistoricalRecords: the History button shows field-level
    diffs. Only those models may use it — on any other model SimpleHistoryAdmin's
    history page fails, so they keep BaseAdmin and Django's own action log."""


# Formula escaping. A spreadsheet runs a cell that starts with one of
# = + - @ tab or carriage-return as a formula, and the cells are typed by
# participants ("CSV injection"). In the formats a spreadsheet opens as plain
# text, such a cell gets an apostrophe in front, which spreadsheets read as
# "this is text"; nothing is removed. A cell that already has apostrophes
# before the character gets one more, so removing one always gives back
# exactly what was typed (docs/data/exporting.rst shows analysts how).
#
# JSON, YAML and HTML are read by programs or browsers and are left alone.
# XLSX/XLS/ODS are not installed, so not offered; test_only_text_formats_are_
# offered fails if that changes, because openpyxl writes "=..." as a formula.
#
# It takes two classes because the format is known to the admin and the type
# of a value (text, or a number such as -1 that must stay a number) only to
# the Resource, before it renders everything to strings for CSV. Every admin
# with an Export button uses both; test_every_export_is_formula_safe checks.
FORMULA_ESCAPED_FORMATS = (base_formats.CSV, base_formats.TSV)
FORMULA_START = re.compile(r"'*[=+\-@\t\r]")


class FormulaSafeExportMixin(ExportMixin):
    def get_export_data(self, file_format, request, queryset, **kwargs):
        # import-export hands kwargs down to Resource.export_field.
        kwargs["escape_formulae"] = isinstance(file_format, FORMULA_ESCAPED_FORMATS)
        return super().get_export_data(file_format, request, queryset, **kwargs)


class FormulaSafeResource(resources.ModelResource):
    def export_field(self, field, instance, **kwargs):
        value = super().export_field(field, instance, **kwargs)
        if (
            kwargs.get("escape_formulae")
            and isinstance(value, str)
            and FORMULA_START.match(value)
            # Everything that is not a number is treated as text: safer than
            # listing the text types, should a new kind of field be exported.
            and not isinstance(field.get_value(instance), numbers.Number)
        ):
            value = "'" + value
        return value


class FormulaSafeCSVExporter(CSVExporter):
    """The SQL page's CSV download (settings.EXPLORER_DATA_EXPORTERS), with the
    same rule. Its rows hold database values, so a number is not a str."""

    def _get_output(self, res, **kwargs):
        for row in res.data:
            row[:] = [
                "'" + v if isinstance(v, str) and FORMULA_START.match(v) else v
                for v in row
            ]
        return super()._get_output(res, **kwargs)


class DataExportMixin(FormulaSafeExportMixin):
    """Export for participant data, made to open cleanly in Excel.

    Excel only reads a CSV as UTF-8 when the file starts with a byte-order mark;
    without one, accented letters and emoji in participants' messages turn into
    mojibake. pandas and R read the BOM fine (encoding="utf-8-sig" in pandas).
    Only CSV gets it: a BOM breaks some JSON readers.
    """

    def get_export_data(self, file_format, request, queryset, **kwargs):
        data = super().get_export_data(file_format, request, queryset, **kwargs)
        if isinstance(file_format, base_formats.CSV) and isinstance(data, str):
            data = "\ufeff" + data
        return data


# The export Resources below list their columns explicitly, as an analysis
# would join on them: the conversation_id the survey tool knows (Qualtrics
# ResponseID, never the database pk), study and condition. Prompt, history and
# bot-config fields are left out entirely rather than offered unticked: they
# are several KB per row, make a CSV that Excel truncates and nobody can scan,
# and are rarely analysed. They stay on each row's admin view page; a study
# that needs them in bulk should query the database (docs/data/exporting.rst).
# "user_group" is exported as "condition", the word researchers use for it.


class ConversationResource(FormulaSafeResource):
    condition = Field(attribute="user_group", column_name="condition")
    message_count = Field(attribute="message_count", column_name="message_count")

    class Meta:
        model = Conversation
        fields = (
            "conversation_id",
            "participant_id",
            "study_name",
            "condition",
            "survey_id",
            "bot_name",
            "started_time",
            "message_count",
        )

    def filter_export(self, queryset, **kwargs):
        # One COUNT per conversation would be a query per exported row.
        return queryset.annotate(message_count=Count("utterances"))


class BotResource(FormulaSafeResource):
    """Resource class for exporting Bot data"""

    class Meta:
        model = Bot
        # Export all fields by default


class UtteranceResource(FormulaSafeResource):
    conversation_id = Field(
        attribute="conversation__conversation_id", column_name="conversation_id"
    )
    study_name = Field(attribute="conversation__study_name", column_name="study_name")
    condition = Field(attribute="conversation__user_group", column_name="condition")
    survey_id = Field(attribute="conversation__survey_id", column_name="survey_id")

    class Meta:
        model = Utterance
        fields = (
            "conversation_id",
            "study_name",
            "condition",
            "survey_id",
            "participant_id",
            "bot_name",
            "speaker_id",
            "text",
            "created_time",
            "moderation_category",
            "tool_calls",
        )

    def dehydrate_tool_calls(self, utterance):
        """JSON text, or empty: a list would export as Python's repr."""
        if utterance.tool_calls is None:
            return ""
        return json.dumps(utterance.tool_calls)


class KeystrokeResource(FormulaSafeResource):
    class Meta:
        model = Keystroke
        fields = (
            "conversation_id",
            "keystroke_count",
            "total_time_on_page",
            "total_time_away_from_page",
            "timestamp",
        )


class SurveyResponseResource(FormulaSafeResource):
    # answers is exported as one JSON text cell, e.g. [{"question": ..., "answer":
    # ...}]; json.loads (or jsonlite::fromJSON) turns it back into a list.
    class Meta:
        model = SurveyResponse
        fields = ("survey_id", "participant_id", "received_at", "answers")


@admin.register(Persona)
class PersonaAdmin(HistoryAdmin):
    list_display = (
        "name",
        "instructions_preview",
        "bot_count",
        "created_at",
        "updated_at",
    )
    list_display_links = ("name",)
    search_fields = ("name", "instructions")
    list_filter = ("created_at", "updated_at")
    ordering = ("name",)
    list_per_page = 25

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(n_bots=Count("bots"))

    def instructions_preview(self, obj):
        preview = (
            obj.instructions[:100] + "..."
            if len(obj.instructions) > 100
            else obj.instructions
        )
        return format_html(
            '<span class="instructions-preview" title="{}">{}</span>',
            obj.instructions,
            preview,
        )

    instructions_preview.short_description = "Instructions"

    def bot_count(self, obj):
        count = obj.n_bots
        if count > 0:
            url = (
                reverse("admin:chatbot_bot_changelist")
                + f"?personas__id__exact={obj.id}"
            )
            return format_html('<a href="{}" class="bot-link">{} bots</a>', url, count)
        return format_html('<span class="no-bots">{}</span>', "0 bots")

    bot_count.short_description = "Assigned Bots"

    fieldsets = (
        (
            "Basic Information",
            {
                "fields": ("name",),
            },
        ),
        (
            "Instructions",
            {
                "fields": ("instructions",),
                "description": "Define the personality, behavior, and characteristics for this persona",
            },
        ),
    )


class ConditionFilter(admin.AllValuesFieldListFilter):
    """user_group holds the experimental condition; say so in the sidebar."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.title = "Condition"


class DateRangeFilter(admin.FieldListFilter):
    """Two date boxes in the sidebar: rows from one day to another, inclusive.

    Django's date filter only offers presets (today, past 7 days, this month)
    and date_hierarchy only one year, month or day, so neither can pick, say,
    a study's three weeks of data collection. Parameters are <field>_from and
    <field>_to (YYYY-MM-DD); either may be left empty.
    """

    template = "admin/date_range_filter.html"

    def __init__(self, field, request, params, model, model_admin, field_path):
        self.param_from = f"{field_path}_from"
        self.param_to = f"{field_path}_to"
        super().__init__(field, request, params, model, model_admin, field_path)
        self.title = "date range"

    def expected_parameters(self):
        return [self.param_from, self.param_to]

    def _value(self, param):
        # Django keeps every occurrence of a parameter, as a list.
        return self.used_parameters.get(param, [""])[-1]

    def queryset(self, request, queryset):
        try:
            start, end = (
                dt.date.fromisoformat(value) if value else None
                for value in map(self._value, self.expected_parameters())
            )
        except ValueError as e:
            # The admin turns this into its usual "?e=1" redirect.
            raise IncorrectLookupParameters(e) from e
        return in_date_range(queryset, self.field_path, start, end)

    def choices(self, changelist):
        # One "choice": what the template needs to draw the form. The other
        # filters and the search travel as hidden inputs; the page number is
        # dropped because the result set changes.
        yield {
            "from_name": self.param_from,
            "from_value": self._value(self.param_from),
            "to_name": self.param_to,
            "to_value": self._value(self.param_to),
            "other": [
                (name, value)
                for name, value in changelist.params.items()
                if name not in (*self.expected_parameters(), PAGE_VAR)
            ],
            "clear_url": changelist.get_query_string(remove=self.expected_parameters()),
        }


class SessionHealthFilter(admin.SimpleListFilter):
    """Find sessions that went wrong, so they can be checked or excluded.

    "short" relies on the count ConversationAdmin.get_queryset annotates.
    """

    title = "Session health"
    parameter_name = "health"

    def lookups(self, request, model_admin):
        return (
            ("no_reply", "No bot reply"),
            ("short", "2 or fewer messages"),
            ("no_survey", "No survey answers"),
        )

    def queryset(self, request, queryset):
        if self.value() == "no_reply":
            # Stops at a conversation's first reply instead of counting all.
            return queryset.filter(
                ~Exists(
                    Utterance.objects.filter(
                        conversation=OuterRef("pk"), speaker_id="assistant"
                    )
                )
            )
        if self.value() == "short":
            return queryset.filter(message_count__lte=2)
        if self.value() == "no_survey":
            # Null when no answers were found; [] if the survey sent none.
            return queryset.filter(
                Q(survey_context__isnull=True) | Q(survey_context=[])
            )
        return None


@admin.register(Conversation)
class ConversationAdmin(DataExportMixin, ReadOnlyDataAdmin):
    resource_class = ConversationResource
    # Slim on purpose: one line per row, so a study's sessions can be scanned.
    # bot_config (a large JSON snapshot) lives on the change page only.
    list_display = (
        "conversation_id",
        "started_time",
        "study_name",
        "condition",
        "bot_name",
        "message_count",
        "survey_answers",
        "participant_id",
    )
    list_display_links = ("conversation_id",)
    # IDs are pasted from the survey tool: exact/prefix matches can use an
    # index, unlike LIKE '%...%'. Study, condition and bot are filters instead.
    search_fields = ("=conversation_id", "^participant_id")
    search_help_text = "Exact conversation ID, or the start of a participant ID."
    list_filter = (
        "study_name",
        ("user_group", ConditionFilter),
        "bot_name",
        "started_time",
        ("started_time", DateRangeFilter),
        SessionHealthFilter,
    )
    date_hierarchy = "started_time"
    show_facets = admin.ShowFacets.ALWAYS
    readonly_fields = (
        "transcript",
        "related_records",
        "condition",
        "started_time",
        "selected_persona",
        "bot_config_readable",
        "survey_context_readable",
    )
    ordering = ("-started_time",)
    list_per_page = 100

    def get_queryset(self, request):
        # Annotated once here so the list, its sort and SessionHealthFilter
        # need no query per row. A subquery, not Count("utterances"): that is
        # a join + GROUP BY over every utterance, which Django cannot drop
        # from the page's other queries (row count, filter choices, facets,
        # date drill-down), so each of them paid for it. A subquery they drop,
        # and the page computes it for its 100 rows only.
        messages = (
            Utterance.objects.filter(conversation=OuterRef("pk"))
            .order_by()
            .values("conversation")
            .annotate(n=Count("pk"))
            .values("n")
        )
        return (
            super()
            .get_queryset(request)
            .annotate(message_count=Coalesce(Subquery(messages), 0))
        )

    def get_object(self, request, object_id, from_field=None):
        obj = super().get_object(request, object_id, from_field)
        if obj is not None:
            # Readonly-field methods receive only obj; related_records needs
            # the request to build a sort link that is right for this user.
            obj.admin_request = request
        return obj

    @admin.display(description="Condition", ordering="user_group")
    def condition(self, obj):
        return obj.user_group

    @admin.display(description="Messages", ordering="message_count")
    def message_count(self, obj):
        return obj.message_count

    @admin.display(description="Survey answers")
    def survey_answers(self, obj):
        """
        How many pre-conversation survey answers this conversation received.

        "none" is the one worth scanning for: the participant reached the bot
        but their answers never arrived, so they behaved like a control
        participant whatever condition they were assigned to.
        """
        answers = obj.survey_context or []
        if not answers:
            return format_html('<span class="st-off">none</span>')
        return format_html('<span class="st-ok">{} linked</span>', len(answers))

    @admin.display(description="Survey answers (as the bot received them)")
    def survey_context_readable(self, obj):
        """The snapshot as question/answer pairs rather than raw JSON."""
        answers = obj.survey_context or []
        if not answers:
            return format_html(
                '<span class="st-off">No survey answers were linked to this '
                "conversation. If this study feeds survey answers to the bot, this "
                "participant did not receive any — check that the survey tool sent "
                "a matching survey_id and participant_id.</span>",
            )

        rows = format_html_join(
            "",
            "<tr><th style='text-align:left; padding:.3em .8em .3em 0; "
            "vertical-align:top; white-space:nowrap;'>{}</th>"
            "<td style='padding:.3em 0;'>{}</td></tr>",
            (
                (entry.get("question", ""), entry.get("answer", ""))
                for entry in answers
                if isinstance(entry, dict)
            ),
        )
        return format_html("<table>{}</table>", rows)

    @admin.display(description="Transcript")
    def transcript(self, obj):
        """The whole conversation, oldest first, full text, escaped."""

        def turn(u):
            time = timezone.localtime(u.created_time)
            # Text chat stores "user", voice chat "participant"; bots "assistant".
            bot = u.speaker_id == "assistant"
            flag = u.moderation_category
            return (
                time.isoformat(),
                time.strftime("%H:%M:%S"),
                ("tr-bot" if bot else "tr-user") + (" tr-moderated" if flag else ""),
                "Bot" if bot else "Participant",
                format_html(' <span class="st-warn">{}</span>', flag) if flag else "",
                u.text,
            )

        rows = format_html_join(
            "",
            '<span class="tr-time" title="{}">{}</span>'
            '<div class="tr-turn {}"><strong>{}</strong>{}'
            '<div class="tr-text">{}</div></div>',
            map(turn, obj.utterances.order_by("created_time")),
        )
        if not rows:
            return format_html('<span class="st-off">{}</span>', "No messages.")
        return format_html('<div class="transcript">{}</div>', rows)

    @admin.display(description="Related records")
    def related_records(self, obj):
        """Links to this conversation's rows in the other participant tables."""
        keystrokes = Keystroke.objects.filter(
            conversation_id=obj.conversation_id
        ).aggregate(total=Sum("keystroke_count"))["total"]
        links = [
            (
                reverse("admin:chatbot_keystroke_changelist")
                + "?"
                + urlencode({"conversation_id": obj.conversation_id}),
                f"{keystrokes or 0} keystrokes",
            ),
            (
                reverse("admin:chatbot_surveyresponse_changelist")
                + "?"
                + urlencode({"participant_id": obj.participant_id}),
                f"Survey responses from participant {obj.participant_id}",
            ),
            (
                reverse("admin:chatbot_utterance_changelist")
                + "?"
                + urlencode(self._utterance_params(obj)),
                "Utterances, oldest first (prompts, moderation scores)",
            ),
        ]
        html = format_html_join("", '<li><a href="{}">{}</a></li>', links)

        avatar = Avatar.objects.filter(
            bot__name=obj.bot_name, bot_conversation=obj.conversation_id
        ).first()
        if avatar and avatar.participant_avatar:
            url = get_presigned_url("avatar", avatar.participant_avatar, 3600)
            if url:
                html += format_html(
                    '<li><a href="{}"><img src="{}" alt="Participant avatar" '
                    'class="avatar-preview"></a></li>',
                    reverse("admin:chatbot_avatar_change", args=[avatar.pk]),
                    url,
                )
        return format_html('<ul class="related-records">{}</ul>', html)

    def _utterance_params(self, obj):
        """Utterance changelist filtered to obj, sorted by created_time ascending.

        The admin sorts by column index (?o=N), and the changelist puts an
        action checkbox in column 0 only for users who have an action (delete),
        so the index depends on who is looking.
        """
        params = {"conversation__id__exact": obj.pk}
        request = getattr(obj, "admin_request", None)
        if request is not None:
            utterance_admin = self.admin_site.get_model_admin(Utterance)
            columns = list(utterance_admin.get_list_display(request))
            if utterance_admin.get_actions(request):
                columns.insert(0, "action_checkbox")
            if "created_time" in columns:
                params["o"] = columns.index("created_time")
        return params

    @admin.display(description="Bot configuration at start")
    def bot_config_readable(self, obj):
        """The bot as it was when this conversation started, without raw JSON."""
        try:
            config = json.loads(obj.bot_config or "")
        except ValueError:
            return obj.bot_config or "—"
        if not isinstance(config, dict):
            return obj.bot_config
        prompt = config.pop("prompt", "")
        items = format_html_join(
            "",
            "<dt>{}</dt><dd>{}</dd>",
            (
                (key, value if isinstance(value, str) else json.dumps(value))
                for key, value in sorted(config.items())
            ),
        )
        if prompt:
            prompt = format_html(
                '<dt>prompt</dt><dd><pre class="bot-config-prompt">{}</pre></dd>',
                prompt,
            )
        return format_html('<dl class="bot-config">{}{}</dl>', prompt, items)

    fieldsets = (
        ("Transcript", {"fields": ("transcript",)}),
        (
            "Conversation",
            {
                "fields": (
                    "conversation_id",
                    "participant_id",
                    "bot_name",
                    "started_time",
                    "study_name",
                    "condition",
                    "survey_id",
                    "related_records",
                ),
            },
        ),
        (
            "Persona",
            {
                "fields": ("selected_persona",),
                "description": "The persona randomly selected for this conversation",
                "classes": ("collapse",),
            },
        ),
        (
            "Bot configuration",
            {
                "fields": ("bot_config_readable",),
                "description": "A snapshot taken when the conversation started; "
                "later edits to the bot do not change it.",
                "classes": ("collapse",),
            },
        ),
        (
            "Metadata",
            {
                "fields": (
                    "survey_context_readable",
                    "survey_meta_data",
                    "survey_context",
                    "initial_utterance",
                ),
                "classes": ("collapse",),
            },
        ),
    )


class FlaggedFilter(admin.SimpleListFilter):
    """Any moderation category vs none, rather than one category at a time."""

    title = "flagged by moderation"
    parameter_name = "flagged"

    def lookups(self, request, model_admin):
        return (("yes", "Flagged"), ("no", "Not flagged"))

    def queryset(self, request, queryset):
        if self.value() in ("yes", "no"):
            return queryset.filter(moderation_category__isnull=self.value() == "no")
        return queryset


def choices_filter(field_name, title, choices):
    """A filter over a fixed set of values.

    Django's default filter for a plain CharField lists its values with a
    SELECT DISTINCT over the whole table on every page load; on Utterance that
    is a full scan of the largest table. The values here are known in advance.
    """

    class Filter(admin.SimpleListFilter):
        parameter_name = field_name

        def lookups(self, request, model_admin):
            return choices

        def queryset(self, request, queryset):
            if self.value():
                return queryset.filter(**{field_name: self.value()})
            return queryset

    Filter.title = title
    return Filter


def titled_filter(title):
    """The default filter for a field, under a researcher-facing title."""

    class Filter(admin.AllValuesFieldListFilter):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.title = title

    return Filter


@admin.register(Utterance)
class UtteranceAdmin(DataExportMixin, ReadOnlyDataAdmin):
    resource_class = UtteranceResource
    list_display = (
        "created_time",
        "speaker_id",
        "text_preview",
        "moderation_category",
        "conversation_link",
        "bot_name",
    )
    list_display_links = ("created_time",)
    search_fields = (
        "speaker_id",
        "bot_name",
        "participant_id",
        "text",
        "conversation__conversation_id",
    )
    # Study and condition live on the conversation; their choices are read from
    # the (much smaller) Conversation table.
    list_filter = (
        FlaggedFilter,
        ("created_time", DateRangeFilter),
        ("conversation__study_name", titled_filter("study")),
        ("conversation__user_group", titled_filter("condition")),
        choices_filter(
            "speaker_id", "speaker", (("user", "Participant"), ("assistant", "Bot"))
        ),
        choices_filter(
            "moderation_category",
            "moderation category",
            [(c, c) for c in MODERATION_CATEGORIES],
        ),
    )
    date_hierarchy = "created_time"
    # The moderation columns record what the moderation path actually did —
    # editing them by hand would corrupt that record.
    readonly_fields = (
        "created_time",
        "moderation_category",
        "moderation_scores",
        "survey_context_state",
        "tool_calls",
    )
    # Grouped by conversation, oldest first, so a filtered list reads as a set
    # of transcripts rather than an interleaved feed. The primary key is named
    # last, ascending: left out, the admin adds it descending, and an order
    # that runs both ways cannot be read from an index.
    ordering = ("conversation", "created_time", "pk")
    list_per_page = 100

    def get_queryset(self, request):
        # Prompts, history and bot config are KB-sized per row and never shown
        # in the list or exported; leave them in the database. Deferred fields
        # still load (one query each) on the single-row view page.
        return (
            super()
            .get_queryset(request)
            .select_related("conversation")
            .defer(
                "instruction_prompt",
                "chat_history_used",
                "compiled_prompt",
                "moderation_scores",
                "conversation__bot_config",
                "conversation__survey_meta_data",
                "conversation__survey_context",
                "conversation__initial_utterance",
            )
        )

    @admin.display(description="Conversation", ordering="conversation")
    def conversation_link(self, obj):
        if obj.conversation:
            url = reverse(
                "admin:chatbot_conversation_change",
                args=[obj.conversation.id],
            )
            return format_html(
                '<a href="{}" class="conversation-link">{}</a>',
                url,
                obj.conversation.conversation_id,
            )
        return format_html('<span class="no-conversation">{}</span>', "No conversation")

    @admin.display(description="Message")
    def text_preview(self, obj):
        # Truncated with no title= tooltip: a tooltip would put every
        # participant's full message into the list page's HTML.
        preview = obj.text[:120] + "…" if len(obj.text) > 120 else obj.text
        speaker_class = "user-message" if obj.speaker_id == "user" else "bot-message"
        return format_html(
            '<span class="message-preview {}">{}</span>', speaker_class, preview
        )

    @admin.display(description="Survey answers in this prompt")
    def survey_context_state(self, obj):
        """
        Whether this message's prompt actually carried the survey answers.

        Three outcomes, and telling them apart is the point:
          used             the answers are in the prompt behind this message
          linked, not used the answers reached the conversation but this bot
                           does not use them — a control condition, or a
                           missing preamble
          —                no answers were linked to the conversation at all

        Detected by looking for an answer's text in the prompt rather than by
        re-rendering it, so it stays honest even if the bot's preamble was
        edited after the message was sent.
        """
        answers = getattr(obj.conversation, "survey_context", None) or []
        if not answers:
            return "—"

        prompt = obj.instruction_prompt or ""
        used = any(
            isinstance(entry, dict)
            and entry.get("answer")
            and entry["answer"] in prompt
            for entry in answers
        )
        if used:
            return format_html('<span class="st-ok">used</span>')
        return format_html('<span class="st-warn">linked, not used</span>')

    fieldsets = (
        (
            "Message",
            {
                "fields": (
                    "conversation",
                    "speaker_id",
                    "text",
                    "created_time",
                ),
            },
        ),
        (
            "Tools the reply used",
            {
                "fields": ("tool_calls",),
                "classes": ("collapse",),
                "description": "What the model asked a tool for and exactly what came back, as it was at that moment. Empty when no tool was used.",
            },
        ),
        (
            "Prompt sent to the LLM",
            {
                "fields": (
                    "survey_context_state",
                    "instruction_prompt",
                    "chat_history_used",
                    "compiled_prompt",
                ),
                "classes": ("collapse",),
                "description": "Instruction prompt (bot prompt + persona) and chat history that were passed to the LLM. For followup messages, the followup instruction prompt is sent as an admin message, not included in the system prompt.",
            },
        ),
        (
            "Participant Information",
            {
                "fields": ("bot_name", "participant_id"),
                "classes": ("collapse",),
            },
        ),
        (
            "Voice Settings",
            {
                "fields": ("audio_file", "is_voice"),
                "classes": ("collapse",),
            },
        ),
        (
            "Moderation",
            {
                "fields": ("moderation_category", "moderation_scores"),
                "classes": ("collapse",),
                "description": "Set only when this exchange was blocked by moderation. The category appears on both the user message and the canned warning; the full score map is kept on the user message only.",
            },
        ),
    )


WEB_SEARCH_NOTE = (
    "Let the bot look things up before it answers. Every search is saved with "
    "the bot's reply (the query and the results as they were), and each query "
    "is checked by moderation before it is sent. Participants see only the "
    "bot's answer."
)
WEB_SEARCH_NOT_SET_UP = (
    "Web search is not set up on this server, so these settings have no effect "
    "yet. Ask a maintainer to set it up."
)


@admin.register(Bot)
class BotAdmin(FormulaSafeExportMixin, HistoryAdmin):
    resource_class = BotResource
    form = BotAdminForm

    # What differs between the bots of a study's cells; the rest is on the
    # bot's page and in the filters. The avatar thumbnail is on the bot's
    # page only: in the list it cost a query and a presigned URL per row.
    list_display = (
        "name",
        "model_name",
        "persona_count",
        "avatar_type",
        "survey_context",
        "updated",
    )
    list_display_links = ("name",)
    list_select_related = ("ai_model__provider",)
    # "Save as new" duplicates a bot for the next study cell (rename it first:
    # names are unique). The avatar image is not copied.
    save_as = True
    formfield_overrides = {
        models.TextField: {"widget": AdminTextareaWidget(attrs={"rows": 3})},
        models.ManyToManyField: {"widget": forms.CheckboxSelectMultiple},
    }
    search_fields = ("name", "ai_model__provider__name", "ai_model__display_name")
    list_filter = (
        "ai_model__provider",
        "avatar_type",
        "chunk_messages",
        "humanlike_delay",
        "follow_up_on_idle",
        "recurring_followup",
        "personas",
    )
    ordering = ("name",)

    def get_queryset(self, request):
        last_edit = (
            Bot.history.model.objects.filter(id=OuterRef("pk"))
            .order_by("-history_date")
            .values("history_date")[:1]
        )
        return (
            super()
            .get_queryset(request)
            .annotate(
                n_personas=Count("personas", distinct=True),
                last_edit=Subquery(last_edit),
            )
        )

    @admin.display(description="Survey ctx")
    def survey_context(self, obj):
        """
        Whether this bot is given the participant's pre-conversation survey
        answers, visible without opening the bot.

        A factorial study has a bot per cell, and the difference between a
        treatment and a control bot is this one setting — so it has to be
        auditable at a glance rather than by opening each one.
        """
        if not obj.survey_context_enabled:
            return format_html('<span class="st-off">off</span>')
        if not (obj.survey_context_preamble or "").strip():
            return format_html('<span class="st-warn">on (no preamble)</span>')
        return format_html('<span class="st-ok">on</span>')

    @admin.display(description="Model", ordering="ai_model__display_name")
    def model_name(self, obj):
        name = f"{obj.ai_model.provider.display_name} {obj.ai_model.display_name}"
        return f"{name} {NOT_OFFERED}" if obj.ai_model.retired else name

    @admin.display(description="Personas", ordering="n_personas")
    def persona_count(self, obj):
        return format_html('<span class="num">{}</span>', obj.n_personas)

    @admin.display(description="Updated", ordering="last_edit")
    def updated(self, obj):
        # The last edit-history entry: Bot has no updated_at column.
        stamp = (
            date_format(localtime(obj.last_edit), "Y-m-d H:i") if obj.last_edit else "-"
        )
        return format_html('<span class="num">{}</span>', stamp)

    fieldsets = (
        (
            "Basic Information",
            {
                "fields": ("name", "ai_model"),
            },
        ),
        (
            "Configuration",
            {
                "fields": ("prompt", "initial_utterance"),
            },
        ),
        (
            "Personas",
            {
                "classes": ("collapse",),
                "fields": ("personas",),
                "description": "Select the personas this bot should embody. You can select multiple personas.",
            },
        ),
        (
            "Avatar Settings",
            {
                "classes": ("collapse",),
                "fields": (
                    "avatar_type",
                    "avatar_prompt",
                    "avatar_image",
                    "remove_avatar",
                ),
                "description": "Configure avatar type, prompt, and upload avatar image",
            },
        ),
        (
            "Response Settings",
            {
                "classes": ("collapse",),
                "fields": (
                    "chunk_messages",
                    "humanlike_delay",
                    "max_transcript_length",
                ),
                "description": "Control how bot responses are formatted and displayed. Max transcript length controls how many previous messages to include in chat history. 0 = no chat history (only current message), 1+ = include that many most recent messages.",
            },
        ),
        (
            "Web Search",
            {
                "classes": ("collapse",),
                "fields": (
                    "web_search",
                    "web_search_sites",
                    "web_search_results",
                    "web_search_max_per_reply",
                    "web_search_max_per_conversation",
                ),
                "description": WEB_SEARCH_NOTE,
            },
        ),
        (
            "Survey Context",
            {
                "fields": (
                    "survey_context_enabled",
                    "survey_context_preamble",
                    "survey_context_in_followup",
                ),
                "classes": ("collapse",),
                "description": "Feed answers the participant gave in your survey tool (e.g. Qualtrics) to this bot as context. The checkbox is the switch — untick it for a control condition. The preamble is only the wording that introduces the answers, and leaving it blank does NOT turn the feature off. See docs/survey-integration/qualtrics.rst.",
            },
        ),
        (
            "Humanlike Delay Configuration",
            {
                "fields": (
                    "reading_words_per_minute",
                    "reading_jitter_min",
                    "reading_jitter_max",
                    "reading_thinking_min",
                    "reading_thinking_max",
                    "writing_words_per_minute",
                    "writing_jitter_min",
                    "writing_jitter_max",
                    "writing_thinking_min",
                    "writing_thinking_max",
                    "intra_message_delay_min",
                    "intra_message_delay_max",
                    "min_reading_delay",
                ),
                "description": "Fine-tune the humanlike delay parameters. All values are in seconds. Reading parameters control delay before typing starts, writing parameters control typing speed, intra-message delays control pauses between message parts.",
                "classes": ("collapse",),
            },
        ),
        (
            "Follow-up Settings",
            {
                "classes": ("collapse",),
                "fields": (
                    "follow_up_on_idle",
                    "idle_time_minutes",
                    "follow_up_instruction_prompt",
                    "recurring_followup",
                ),
                "description": "Configure automatic follow-up messages when users are idle. The follow-up instruction prompt is sent as an admin message to the LLM (not a user message) and cannot be empty when follow-up is enabled. Best practice: Write instructions that ask the bot to use available conversation context to write a natural follow-up message.",
            },
        ),
        (
            "Moderation Settings",
            {
                "fields": (
                    ("moderation_harassment", "moderation_harassment_threatening"),
                    ("moderation_hate", "moderation_hate_threatening"),
                    ("moderation_illicit", "moderation_illicit_violent"),
                    (
                        "moderation_self_harm",
                        "moderation_self_harm_instructions",
                        "moderation_self_harm_intent",
                    ),
                    ("moderation_sexual", "moderation_sexual_minors"),
                    ("moderation_violence", "moderation_violence_graphic"),
                ),
                "description": "Moderation thresholds for each category (0.0-1.0). Lower values = stricter moderation. Leave at defaults unless you need custom values.",
                "classes": ("collapse",),
            },
        ),
    )

    @staticmethod
    def _conversation_count(request, bot):
        """Bot.conversation_count(), asked once per request: a page needs it
        for its note and again for its Delete button, and the query reads the
        two largest tables."""
        counts = request.__dict__.setdefault("_bot_conversation_counts", {})
        if bot.pk not in counts:
            counts[bot.pk] = bot.conversation_count()
        return counts[bot.pk]

    def get_fieldsets(self, request, obj=None):
        """On a bot with conversations, say why it can't be deleted or renamed."""
        fieldsets = super().get_fieldsets(request, obj)
        if not web_search.is_set_up():
            fieldsets = tuple(
                (title, {**options, "description": WEB_SEARCH_NOT_SET_UP})
                if title == "Web Search"
                else (title, options)
                for title, options in fieldsets
            )
        n = self._conversation_count(request, obj) if obj else 0
        if not n:
            return fieldsets
        (title, options), *rest = fieldsets
        note = format_html("<strong>{}</strong>", Bot.in_use_message(n))
        return ((title, {**options, "description": note}), *rest)

    def save_model(self, request, obj, form, change):
        """Handle avatar image upload and processing"""
        # Save the bot first
        super().save_model(request, obj, form, change)

        # Handle avatar image upload
        avatar_image = form.cleaned_data.get("avatar_image")
        if avatar_image:
            # If avatar_type is 'none' but an image is uploaded, set it to 'default'
            if obj.avatar_type == "none":
                obj.avatar_type = "default"
                obj.save()

            if obj.avatar_type in ["default", "user"]:
                try:
                    # Check if we're in local development
                    from django.conf import settings

                    is_local = settings.BACKEND_ENVIRONMENT == "local"

                    if is_local:
                        # Local development: Process image directly without S3
                        raw_image = Image.open(avatar_image)

                        # Process through generate_avatar directly
                        image = generate_avatar(
                            raw_image,
                            obj,
                            obj.avatar_type,
                        )
                        image_key = (
                            image.name
                            if hasattr(image, "name")
                            else f"{obj.name}_{int(time.time())}.png"
                        )

                        if image and image_key:
                            # For local development, save to local media directory
                            from pathlib import Path

                            from django.conf import settings

                            # Create media directory if it doesn't exist
                            media_dir = Path(settings.MEDIA_ROOT) / "avatars"
                            media_dir.mkdir(parents=True, exist_ok=True)

                            # Save processed image locally
                            local_path = media_dir / image_key
                            with open(local_path, "wb") as f:
                                f.write(image.read())

                            # Create or update Avatar record
                            from .models import Avatar

                            avatar, created = Avatar.objects.get_or_create(
                                bot=obj,
                                bot_conversation__isnull=True,
                                defaults={"chatbot_avatar": image_key},
                            )

                            if not created:
                                # Delete old avatar file if exists
                                if (
                                    avatar.chatbot_avatar
                                ):  # Check if there's an existing avatar
                                    old_path = media_dir / avatar.chatbot_avatar
                                    if old_path.exists():
                                        old_path.unlink()
                                avatar.chatbot_avatar = image_key
                                avatar.save()

                            self.message_user(
                                request,
                                f"Avatar uploaded and processed successfully (local): {image_key}",
                                level="SUCCESS",
                            )
                        else:
                            self.message_user(
                                request,
                                "Failed to process avatar image. Please try again.",
                                level="ERROR",
                            )
                    else:
                        # Production: Use S3 flow
                        # Step 1: Upload raw image to S3 first (like frontend does)
                        raw_filename = (
                            f"admin_upload_{uuid.uuid4().hex}_{avatar_image.name}"
                        )
                        raw_image_key = f"uploads/{raw_filename}"

                        # Convert uploaded file to PIL Image and upload to S3
                        raw_image = Image.open(avatar_image)
                        raw_image_bytes = io.BytesIO()
                        raw_image.save(raw_image_bytes, format="PNG")
                        raw_image_bytes.seek(0)

                        # Upload raw image to S3 (use direct S3 upload to avoid avatar prefix)
                        import os

                        from .services.s3_helper import s3

                        try:
                            s3.upload_fileobj(
                                raw_image_bytes,
                                os.getenv("AWS_BUCKET_NAME"),
                                raw_image_key,
                                ExtraArgs={
                                    "ContentType": "image/png",
                                    "ACL": "private",
                                },
                            )
                            logger.debug(
                                f"Successfully uploaded raw image to S3: {raw_image_key}",
                            )
                        except Exception as e:
                            logger.error(f"Failed to upload raw image to S3: {e}")
                            raise RuntimeError(
                                f"Failed to upload raw image to S3: {e!s}",
                            )

                        # Step 2: Process through generate_avatar (like frontend does)
                        from .services.avatar import download

                        try:
                            processed_image = download("uploads", raw_filename)
                            if not processed_image:
                                raise RuntimeError(
                                    f"Failed to download image from S3: {raw_image_key}",
                                )
                            logger.debug(
                                f"Successfully downloaded image from S3: {raw_image_key}",
                            )
                        except Exception as e:
                            logger.error(f"Failed to download image from S3: {e}")
                            # Clean up raw image on failure
                            s3.delete_object(
                                Bucket=os.getenv("AWS_BUCKET_NAME"),
                                Key=raw_image_key,
                            )
                            raise RuntimeError(
                                f"Failed to download image from S3: {e!s}",
                            )

                        if processed_image:
                            image = generate_avatar(
                                processed_image,
                                obj,
                                obj.avatar_type,
                            )
                            image_key = (
                                image.name
                                if hasattr(image, "name")
                                else f"{obj.name}_{int(time.time())}.png"
                            )

                            if image and image_key:
                                try:
                                    # Upload processed image to S3
                                    upload_result = upload(image, image_key)
                                    if not upload_result:
                                        raise RuntimeError("S3 upload returned None")

                                    # Clean up raw image (use direct S3 delete to avoid avatar prefix)
                                    s3.delete_object(
                                        Bucket=os.getenv("AWS_BUCKET_NAME"),
                                        Key=raw_image_key,
                                    )

                                    # Create or update Avatar record
                                    from .models import Avatar

                                    avatar, created = Avatar.objects.get_or_create(
                                        bot=obj,
                                        bot_conversation__isnull=True,
                                        defaults={"chatbot_avatar": image_key},
                                    )

                                    if not created:
                                        # Delete old avatar from S3 if exists
                                        if avatar.chatbot_avatar:
                                            delete("avatar", avatar.chatbot_avatar)
                                        avatar.chatbot_avatar = image_key
                                        avatar.save()

                                    self.message_user(
                                        request,
                                        f"Avatar uploaded and processed successfully: {image_key}",
                                        level="SUCCESS",
                                    )
                                except Exception as e:
                                    # Clean up raw image on failure
                                    s3.delete_object(
                                        Bucket=os.getenv("AWS_BUCKET_NAME"),
                                        Key=raw_image_key,
                                    )
                                    self.message_user(
                                        request,
                                        f"Failed to upload avatar to S3: {e!s}",
                                        level="ERROR",
                                    )
                            else:
                                # Clean up raw image on failure
                                s3.delete_object(
                                    Bucket=os.getenv("AWS_BUCKET_NAME"),
                                    Key=raw_image_key,
                                )
                                self.message_user(
                                    request,
                                    "Failed to process avatar image. Please try again.",
                                    level="ERROR",
                                )
                        else:
                            # Clean up raw image on failure
                            s3.delete_object(
                                Bucket=os.getenv("AWS_BUCKET_NAME"),
                                Key=raw_image_key,
                            )
                            self.message_user(
                                request,
                                "Failed to download image for processing. Please try again.",
                                level="ERROR",
                            )

                except Exception as e:
                    self.message_user(
                        request,
                        f"Error uploading avatar: {e!s}",
                        level="ERROR",
                    )

        # Handle avatar removal
        remove_avatar = form.cleaned_data.get("remove_avatar")
        if remove_avatar:
            try:
                from .models import Avatar

                avatar = Avatar.objects.filter(
                    bot=obj,
                    bot_conversation__isnull=True,
                ).first()

                if avatar and avatar.chatbot_avatar:
                    # Store filename before clearing
                    removed_filename = avatar.chatbot_avatar

                    # Delete the avatar file
                    import os

                    is_local = os.getenv("BACKEND_ENVIRONMENT") == "local"

                    if is_local:
                        # Delete local file
                        from pathlib import Path

                        from django.conf import settings

                        local_path = (
                            Path(settings.MEDIA_ROOT)
                            / "avatars"
                            / avatar.chatbot_avatar
                        )
                        if local_path.exists():
                            local_path.unlink()
                    else:
                        # Delete from S3
                        delete("avatar", avatar.chatbot_avatar)

                    # Clear the avatar record
                    avatar.chatbot_avatar = None
                    avatar.save()

                    # Set bot avatar type to 'none'
                    obj.avatar_type = "none"
                    obj.save()

                    self.message_user(
                        request,
                        f"Avatar removed successfully: {removed_filename}",
                        level="SUCCESS",
                    )
                else:
                    self.message_user(
                        request,
                        "No avatar found to remove.",
                        level="WARNING",
                    )
            except Exception as e:
                self.message_user(
                    request,
                    f"Error removing avatar: {e!s}",
                    level="ERROR",
                )

    def has_delete_permission(self, request, obj=None):
        # Bots define study conditions: superusers only, and never a bot with
        # conversations (they name their bot, so they would be orphaned).
        if not request.user.is_superuser:
            return False
        return obj is None or not self._conversation_count(request, obj)

    def get_deleted_objects(self, objs, request):
        """Bulk delete: refuse the whole action if any bot has conversations,
        naming those bots, rather than Django's generic "no permission"."""
        deleted, counts, perms_needed, protected = super().get_deleted_objects(
            objs, request
        )
        in_use = [
            f"{bot.name}: {Bot.in_use_message(n)}"
            for bot in objs
            if (n := self._conversation_count(request, bot))
        ]
        if in_use:
            perms_needed.discard(self.opts.verbose_name)
            protected = [*protected, *in_use]
        return deleted, counts, perms_needed, protected

    def delete_model(self, request, obj):
        """Clean up avatar files when bot is deleted"""
        try:
            from .models import Avatar

            avatars = Avatar.objects.filter(bot=obj)
            for avatar in avatars:
                if avatar.chatbot_avatar:
                    delete("avatar", avatar.chatbot_avatar)
                if avatar.participant_avatar:
                    delete("avatar", avatar.participant_avatar)
        except Exception:
            pass  # Don't prevent deletion if cleanup fails

        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        """Clean up avatar files when bots are bulk deleted"""
        try:
            from .models import Avatar

            for obj in queryset:
                avatars = Avatar.objects.filter(bot=obj)
                for avatar in avatars:
                    if avatar.chatbot_avatar:
                        delete("avatar", avatar.chatbot_avatar)
                    if avatar.participant_avatar:
                        delete("avatar", avatar.participant_avatar)
        except Exception:
            pass  # Don't prevent deletion if cleanup fails

        super().delete_queryset(request, queryset)


@admin.register(Avatar)
class AvatarAdmin(BaseAdmin):
    list_display = (
        "bot_name",
        "bot_conversation",
        "condition",
        "avatar_preview",
        "has_participant_avatar",
        "has_chatbot_avatar",
    )
    list_display_links = ("bot_name",)
    list_select_related = ("bot",)
    search_fields = ("bot__name", "bot_conversation")
    list_filter = ("condition", "bot__avatar_type")
    ordering = ("bot__name", "bot_conversation")
    readonly_fields = (
        "bot_name",
        "bot_conversation",
        "condition",
        "avatar_preview_field",
    )

    def bot_name(self, obj):
        return obj.bot.name if obj.bot else "No Bot"

    bot_name.short_description = "Bot"

    def avatar_preview(self, obj):
        """Display avatar preview in list view"""
        if obj.chatbot_avatar:
            try:
                # Check if we're in local development
                from django.conf import settings

                is_local = settings.BACKEND_ENVIRONMENT == "local"

                if is_local:
                    # For local development, serve from media directory
                    from pathlib import Path

                    local_path = (
                        Path(settings.MEDIA_ROOT) / "avatars" / obj.chatbot_avatar
                    )
                    if local_path.exists():
                        image_url = f"/media/avatars/{obj.chatbot_avatar}"
                        return format_html(
                            '<img src="{}" alt="Chatbot Avatar" class="avatar-preview" title="{}" />',
                            image_url,
                            obj.chatbot_avatar,
                        )
                else:
                    # Production: Get presigned URL for display
                    image_url = get_presigned_url(
                        "avatar",
                        obj.chatbot_avatar,
                        expiration=3600,
                    )
                    if image_url:
                        return format_html(
                            '<img src="{}" alt="Chatbot Avatar" class="avatar-preview" title="{}" />',
                            image_url,
                            obj.chatbot_avatar,
                        )
            except Exception:
                pass
        return format_html('<span class="no-avatar">{}</span>', "No chatbot avatar")

    avatar_preview.short_description = "Chatbot Avatar"

    def avatar_preview_field(self, obj):
        """Display both avatars in detail view"""
        html_parts = []

        if obj.participant_avatar:
            try:
                participant_url = get_presigned_url(
                    "avatar",
                    obj.participant_avatar,
                    expiration=3600,
                )
                if participant_url:
                    html_parts.append(
                        f'<div class="avatar-detail-section"><strong>Participant Avatar:</strong><br>'
                        f'<img src="{participant_url}" alt="Participant Avatar" class="avatar-detail" /><br>'
                        f"<small>{obj.participant_avatar}</small></div>",
                    )
            except Exception:
                html_parts.append(
                    "<div class='avatar-detail-section'><strong>Participant Avatar:</strong> Error loading image</div>",
                )

        if obj.chatbot_avatar:
            try:
                # Check if we're in local development
                from django.conf import settings

                is_local = settings.BACKEND_ENVIRONMENT == "local"

                if is_local:
                    # For local development, serve from media directory
                    from pathlib import Path

                    local_path = (
                        Path(settings.MEDIA_ROOT) / "avatars" / obj.chatbot_avatar
                    )
                    if local_path.exists():
                        chatbot_url = f"/media/avatars/{obj.chatbot_avatar}"
                        html_parts.append(
                            f'<div class="avatar-detail-section"><strong>Chatbot Avatar:</strong><br>'
                            f'<img src="{chatbot_url}" alt="Chatbot Avatar" class="avatar-detail" /><br>'
                            f"<small>{obj.chatbot_avatar}</small></div>",
                        )
                    else:
                        html_parts.append(
                            "<div class='avatar-detail-section'><strong>Chatbot Avatar:</strong> File not found</div>",
                        )
                else:
                    # Production: Get presigned URL for display
                    chatbot_url = get_presigned_url(
                        "avatar",
                        obj.chatbot_avatar,
                        expiration=3600,
                    )
                    if chatbot_url:
                        html_parts.append(
                            f'<div class="avatar-detail-section"><strong>Chatbot Avatar:</strong><br>'
                            f'<img src="{chatbot_url}" alt="Chatbot Avatar" class="avatar-detail" /><br>'
                            f"<small>{obj.chatbot_avatar}</small></div>",
                        )
                    else:
                        html_parts.append(
                            "<div class='avatar-detail-section'><strong>Chatbot Avatar:</strong> Error loading image</div>",
                        )
            except Exception:
                html_parts.append(
                    "<div class='avatar-detail-section'><strong>Chatbot Avatar:</strong> Error loading image</div>",
                )

        if not html_parts:
            return format_html(
                '<span class="no-avatar">{}</span>',
                "No avatars available",
            )

        return format_html("{}", mark_safe("".join(html_parts)))

    avatar_preview_field.short_description = "Avatar Images"

    def has_participant_avatar(self, obj):
        return bool(obj.participant_avatar)

    has_participant_avatar.boolean = True
    has_participant_avatar.short_description = "Has Participant Avatar"

    def has_chatbot_avatar(self, obj):
        return bool(obj.chatbot_avatar)

    has_chatbot_avatar.boolean = True
    has_chatbot_avatar.short_description = "Has Chatbot Avatar"

    def has_add_permission(self, request):
        # Avatars are created automatically, don't allow manual creation
        return False

    def has_change_permission(self, request, obj=None):
        # Allow viewing but not editing
        return False

    fieldsets = (
        (
            "Bot Information",
            {
                "fields": ("bot_name", "bot_conversation", "condition"),
            },
        ),
        (
            "Avatar Images",
            {
                "fields": ("avatar_preview_field",),
                "description": "View avatar images stored in S3",
            },
        ),
    )

    actions = ["delete_avatars"]

    def delete_avatars(self, request, queryset):
        """Custom action to delete avatar files from S3"""
        deleted_count = 0
        errors = []

        # Collect all avatars to delete first
        avatars_to_delete = list(queryset)

        # Delete avatars and collect errors
        for avatar in avatars_to_delete:
            # Delete S3 files first
            if avatar.participant_avatar:
                try:
                    delete("avatar", avatar.participant_avatar)
                except Exception as e:
                    errors.append(f"Avatar {avatar.id} participant file: {e!s}")

            if avatar.chatbot_avatar:
                try:
                    delete("avatar", avatar.chatbot_avatar)
                except Exception as e:
                    errors.append(f"Avatar {avatar.id} chatbot file: {e!s}")

            # Delete the avatar record
            try:
                avatar.delete()
                deleted_count += 1
            except Exception as e:
                errors.append(f"Avatar {avatar.id} record: {e!s}")

        # Report any errors
        for error in errors:
            self.message_user(request, f"Error deleting {error}", level="ERROR")

        self.message_user(
            request,
            f"Successfully deleted {deleted_count} avatar(s) and their files from S3.",
            level="SUCCESS",
        )

    delete_avatars.short_description = "Delete selected avatars and their files"
    # Custom actions are offered to anyone who can see the changelist unless
    # they declare a permission; Data viewers can see it but must not delete.
    delete_avatars.allowed_permissions = ("delete",)


@admin.register(Keystroke)
class KeystrokeAdmin(DataExportMixin, ReadOnlyDataAdmin):
    resource_class = KeystrokeResource
    list_display = (
        "timestamp",
        "conversation_link",
        "keystroke_count",
        "total_time_on_page",
        "total_time_away_from_page",
        "total_session_time",
    )
    list_display_links = ("timestamp",)
    search_fields = ("=conversation_id",)
    date_hierarchy = "timestamp"
    ordering = ("-timestamp",)
    readonly_fields = ("timestamp",)
    list_per_page = 25

    def get_queryset(self, request):
        # Keystroke.conversation_id is a plain string, not a ForeignKey
        # (keystrokes can arrive before the conversation exists), so the
        # conversation's pk is looked up in the same query for the link.
        conversation_pk = Conversation.objects.filter(
            conversation_id=OuterRef("conversation_id")
        ).values("pk")[:1]
        return (
            super()
            .get_queryset(request)
            .annotate(conversation_pk=Subquery(conversation_pk))
        )

    @admin.display(description="Conversation", ordering="conversation_id")
    def conversation_link(self, obj):
        if obj.conversation_pk is None:
            return obj.conversation_id
        return format_html(
            '<a href="{}">{}</a>',
            reverse("admin:chatbot_conversation_change", args=[obj.conversation_pk]),
            obj.conversation_id,
        )

    def total_session_time(self, obj):
        total = obj.total_time_on_page + obj.total_time_away_from_page
        # format_html escapes its arguments to strings first, so a format spec
        # like {:.1f} raises; format the number before it goes in.
        return format_html('<span class="session-time">{}s</span>', f"{total:.1f}")

    total_session_time.short_description = "Total Session"

    fieldsets = (
        (
            "Session Information",
            {
                "fields": ("conversation_id", "timestamp"),
            },
        ),
        (
            "Timing Data",
            {
                "fields": (
                    "total_time_on_page",
                    "total_time_away_from_page",
                    "keystroke_count",
                ),
            },
        ),
    )


@admin.register(SurveyIngestToken)
class SurveyIngestTokenAdmin(HistoryAdmin):
    """
    Issue a token per study, so starting a study needs no redeploy.

    Add a token, write a note saying what it is for, save, and copy the
    generated value into your survey tool. The token itself is never typed by
    hand — it is generated with secrets.token_hex on first save.
    """

    list_display = ("note", "masked_token", "is_active", "created_at")
    list_display_links = ("note",)
    list_filter = ("is_active", "created_at")
    search_fields = ("note",)
    readonly_fields = ("token_for_copying", "created_at")
    list_per_page = 25

    fieldsets = (
        (
            None,
            {
                "fields": ("note", "is_active"),
                "description": (
                    "Give the token a note describing which study it belongs to, "
                    "then save. The token is generated for you."
                ),
            },
        ),
        (
            "Token",
            {
                "fields": ("token_for_copying", "created_at"),
                "description": (
                    "Copy this into your survey tool as the <code>X-Survey-Token</code> "
                    "request header, alongside a POST to <code>/api/survey_response/</code>. "
                    "Untick 'is active' above to revoke it immediately without losing the record."
                ),
            },
        ),
    )

    @admin.display(description="Token")
    def masked_token(self, obj):
        """Only the last 6 characters, so the list page is not a secret dump."""
        return format_html("<code>…{}</code>", obj.token[-6:])

    @admin.display(description="Token (copy this)")
    def token_for_copying(self, obj):
        if not obj.pk:
            return "Save to generate the token."
        return format_html(
            '<code class="mono" style="font-size:1.1em; user-select:all;">{}</code>'
            '<p class="st-off">'
            "Send as the <code>X-Survey-Token</code> header. Anyone holding this "
            "can submit survey answers for any participant, so treat it like a "
            "password and revoke it when the study ends.</p>",
            obj.token,
        )


@admin.register(SurveyResponse)
class SurveyResponseAdmin(DataExportMixin, ReadOnlyDataAdmin):
    """
    Answers delivered by the survey tool before the participant reaches a bot.

    Read-only on purpose: these rows are a record of what an external system
    sent us. Editing them here would not change any conversation that already
    snapshotted them (see Conversation.survey_context).
    """

    resource_class = SurveyResponseResource
    # The answers themselves (often clinical, e.g. PHQ-9) stay off the list;
    # they are on each row's view page and in the export.
    list_display = ("participant_id", "survey_id", "answer_count", "received_at")
    list_display_links = ("participant_id",)
    search_fields = ("^participant_id", "=survey_id")
    list_filter = ("survey_id",)
    date_hierarchy = "received_at"
    ordering = ("-received_at",)
    readonly_fields = ("survey_id", "participant_id", "answers", "received_at")
    list_per_page = 25

    def answer_count(self, obj):
        return len(obj.answers or [])

    answer_count.short_description = "Answers"


@admin.register(ModerationSettings)
class ModerationSettingsAdmin(HistoryAdmin):
    list_display = ("enabled", "updated_at")
    list_display_links = None
    list_editable = ("enabled",)

    def has_add_permission(self, request):
        return False  # Never allow manual creation

    def has_delete_permission(self, request, obj=None):
        return False  # Never allow deletion

    def changelist_view(self, request, extra_context=None):
        # Auto-create default record if none exists
        if not ModerationSettings.objects.exists():
            ModerationSettings.objects.create(enabled=True)
        return super().changelist_view(request, extra_context)


@admin.register(AccessLog)
class AccessLogAdmin(BaseAdmin):
    """
    Who viewed, changed, exported, or signed in to the admin (see
    chatbot/access_log.py). Superusers only, and read-only for everyone: an
    audit trail its subjects could edit would prove nothing.
    """

    list_display = (
        "timestamp",
        "username",
        "action",
        "method",
        "path",
        "status_code",
        "ip",
    )
    list_filter = ("action", "user", "timestamp")
    search_fields = ("username", "path")
    list_per_page = 50

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


ROLES = ("Config editor", "Data viewer")


class StaffUserCreationForm(forms.ModelForm):
    """One page: email, name and role. No password: the invite sets it."""

    email = forms.EmailField(required=True)
    groups = forms.ModelMultipleChoiceField(
        queryset=Group.objects.filter(name__in=ROLES),
        widget=forms.CheckboxSelectMultiple,
        label="Role",
    )

    class Meta:
        model = User
        fields = ("email", "first_name", "last_name", "groups")

    def clean_email(self):
        email = self.cleaned_data["email"].strip()
        if User.objects.filter(
            Q(email__iexact=email) | Q(username__iexact=email)
        ).exists():
            raise ValidationError("A user with this email already exists.")
        return email

    def save(self, commit=True):
        user = super().save(commit=False)
        user.username = user.email.lower()
        user.is_staff = True
        user.set_unusable_password()
        if commit:
            user.save()
            self.save_m2m()
        return user


admin.site.unregister(User)


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    """Superuser-only (no role has auth permissions). Adding sends an invite."""

    add_form = StaffUserCreationForm
    add_fieldsets = (
        (None, {"fields": ("email", "first_name", "last_name", "groups")}),
    )
    list_display = (*BaseUserAdmin.list_display, "is_active", "last_login")
    actions = ["send_set_password_email"]

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if not change:
            # After commit, so the groups are saved and listed in the email.
            transaction.on_commit(lambda: self._send(request, obj, invite=True))

    def _send(self, request, user, invite):
        try:
            send_set_password_email(user, request.user, invite=invite)
        except Exception as error:
            # The message carries the error only, never the token or link.
            logger.error(
                "set-password email to user %s failed: %s",
                user.pk,
                describe_error(error),
            )
            self.message_user(
                request,
                "User saved, but the invite email could not be sent: "
                f"{error}. Use 'Send set-password email' to retry.",
                messages.WARNING,
            )
            return False
        return True

    @admin.action(description="Send set-password email", permissions=["superuser"])
    def send_set_password_email(self, request, queryset):
        sent = 0
        for user in queryset:
            invite = not user.has_usable_password()
            if invite:
                # A fresh unusable password changes the token hash, so every
                # earlier invite link stops working.
                user.set_unusable_password()
                user.save()
            if self._send(request, user, invite):
                self.log_change(request, user, "Sent set-password email")
                sent += 1
        if sent:
            self.message_user(request, f"Sent set-password email to {sent} user(s).")

    def has_superuser_permission(self, request):
        return request.user.is_superuser


# django-sql-explorer's own admin pages are not used. Saved queries are managed
# on the SQL page (/api/admin/explorer/), and a connection added in the admin
# would be a database outside the read-only "explorer" alias.
for _model in (DatabaseConnection, ExplorerValue, Query):
    admin.site.unregister(_model)
