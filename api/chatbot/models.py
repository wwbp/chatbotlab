import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone
from simple_history.models import HistoricalRecords

from .services.db_keys import clean_public_key

# Edit history (who changed what, field by field) is kept only on what staff
# edit: Bot, Persona, ModerationSettings, SurveyIngestToken, DatabaseAccess
# and ExportToken. Participant-written models (Conversation, Utterance,
# Keystroke, SurveyResponse) deliberately have none: a history row per write
# would double the largest tables. Avatar is left out for the same reason —
# AvatarDetailAPIView saves per-conversation Avatar rows on participant
# requests. Timestamps are excluded because history_date already records when.

# Every category omni-moderation-latest scores, in OpenAI's own spelling. Adding
# a category here is not enough on its own — it also needs the matching
# `moderation_<name>` field on Bot, or it stays unreachable at 1.0.
MODERATION_CATEGORIES = (
    "harassment",
    "harassment/threatening",
    "hate",
    "hate/threatening",
    "illicit",
    "illicit/violent",
    "self-harm",
    "self-harm/instructions",
    "self-harm/intent",
    "sexual",
    "sexual/minors",
    "violence",
    "violence/graphic",
)


def moderation_field_name(category):
    """Map an OpenAI category onto its Bot threshold field.

    "harassment/threatening" -> "moderation_harassment_threatening"
    "self-harm"              -> "moderation_self_harm"
    """
    return "moderation_" + category.replace("/", "_").replace("-", "_")


class Persona(models.Model):
    name = models.CharField(max_length=255, unique=True)
    instructions = models.TextField(help_text="Instructions for this persona")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    history = HistoricalRecords(excluded_fields=["created_at", "updated_at"])

    def __str__(self):
        return self.name

    class Meta:
        ordering = ["name"]


class Conversation(models.Model):
    conversation_id = models.CharField(max_length=255, unique=True)  # Conversation ID
    bot_name = models.CharField(max_length=255, default="DefaultBot")  # Bot Name
    bot_config = models.TextField(null=True, blank=True)  # Bot Config
    participant_id = models.CharField(max_length=255)
    initial_utterance = models.CharField(max_length=255, null=True, blank=True)
    study_name = models.CharField(max_length=255, null=True, blank=True)
    user_group = models.CharField(max_length=255, null=True, blank=True)
    survey_id = models.CharField(max_length=255, null=True, blank=True)  # Survey ID
    survey_meta_data = models.TextField(
        null=True,
        blank=True,
    )  # Survey metadata (can be long)
    started_time = models.DateTimeField(auto_now_add=True)  # Start time

    # How many web searches this conversation has made, counted at the moment
    # of each search (services/web_search.py) to hold the bot's limit.
    web_searches = models.PositiveIntegerField(default=0)

    # Track which persona was randomly selected for this conversation
    selected_persona = models.ForeignKey(
        Persona,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="conversations",
        help_text="The persona randomly selected for this conversation",
    )
    survey_context = models.JSONField(
        null=True,
        blank=True,
        help_text="Snapshot of the participant's survey answers as used by THIS conversation, copied from SurveyResponse at init. A copy rather than a link, so the record stays reproducible if the survey tool later overwrites the answers. Null means no answers were found for this participant.",
    )

    def __str__(self):
        return f"Conversation {self.conversation_id} started at {self.started_time}"


class Utterance(models.Model):
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        # Unique identifier per conversation
        related_name="utterances",
        null=True,
        blank=True,
    )
    speaker_id = models.CharField(max_length=255)  # 'user' or 'assistant'
    bot_name = models.CharField(max_length=255, null=True, blank=True)
    participant_id = models.CharField(max_length=255, null=True, blank=True)
    created_time = models.DateTimeField(auto_now_add=True)  # Timestamp
    text = models.TextField()

    # new fields added for voice chat
    audio_file = models.FileField(
        upload_to="utterance_audio/",
        null=True,
        blank=True,
    )  # path to saved audio
    # to distinguish voice vs text utterances
    is_voice = models.BooleanField(default=False)

    # Store the instruction prompt that was passed to the LLM for this utterance
    instruction_prompt = models.TextField(
        null=True,
        blank=True,
        help_text="The instruction prompt (bot prompt + persona) that was passed to the LLM for this utterance",
    )

    # Store the chat history that was passed to the LLM for this utterance
    chat_history_used = models.TextField(
        null=True,
        blank=True,
        help_text="The chat history (formatted as JSON) that was actually passed to the LLM for this utterance",
    )
    compiled_prompt = models.JSONField(
        null=True,
        blank=True,
        help_text="Everything sent to the LLM for this utterance: base prompt, persona, survey context, history, query and the rendered system prompt",
    )

    # Set on BOTH rows of a blocked exchange — the user message that tripped
    # moderation and the canned warning sent in reply — so a single
    # `moderation_category__isnull=False` filter returns the complete event.
    # Null on every utterance that was not moderated.
    moderation_category = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        help_text="Moderation category that blocked this exchange (e.g. 'harassment'); null if the message was not blocked",
    )

    # Only on the user row of a blocked exchange — the scores describe the
    # message that was actually scored. Kept in full, including the categories
    # that passed, so thresholds can be re-tuned against real traffic later.
    moderation_scores = models.JSONField(
        null=True,
        blank=True,
        help_text="Full moderation category→score map for the blocked message; null if the message was not blocked",
    )

    # On a bot's utterance: the tools the model used for this reply, each as
    # {"name", "arguments", "result", "is_error"}. The result is kept as it was
    # at that moment (a web page changes; this does not). An empty list means
    # no tool was used; null means the row predates this or is a participant's.
    tool_calls = models.JSONField(
        null=True,
        blank=True,
        help_text="Tools the model used for this reply, with what each returned; empty if none",
    )

    class Meta:
        indexes = [
            # "Does this conversation have a bot reply?" from the index alone,
            # without opening the rows (they hold the prompts). The admin's
            # Session health filter asks it for every conversation.
            models.Index(
                fields=["conversation", "speaker_id"], name="utterance_conv_speaker"
            ),
            # The admin's Utterances list: its first page (grouped by
            # conversation, oldest first) and its date drill-down. Without
            # these, each is a scan or a sort of the whole table, and the rows
            # are large.
            models.Index(
                fields=["conversation", "created_time"], name="utterance_conv_created"
            ),
            models.Index(fields=["created_time"], name="utterance_created"),
        ]

    def __str__(self):
        return f"{self.speaker_id}: {self.text[:50]}"


class ModelProvider(models.Model):
    """Model provider (e.g., OpenAI, Anthropic)"""

    name = models.CharField(max_length=255, unique=True)
    display_name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.display_name

    class Meta:
        ordering = ["name"]

    @classmethod
    def get_or_create_default_providers(cls):
        """Create default providers if they don't exist.

        No Anthropic-direct provider: Claude is offered through Bedrock. Existing
        installs keep their Anthropic row (inactive) for the bots that use it.
        """
        providers_data = {
            "OpenAI": {
                "display_name": "OpenAI",
                "description": "OpenAI's language models including GPT series",
            },
            "Bedrock": {
                "display_name": "Amazon Bedrock",
                "description": "Amazon Bedrock foundation models including Claude",
            },
        }

        providers = {}
        for name, data in providers_data.items():
            provider, _ = cls.objects.get_or_create(
                name=name,
                defaults=data,
            )
            providers[name] = provider
        return providers


# The models offered for new bots, each verified by a real call. Migration 0048
# applied this list to existing installs (with its own frozen copy); a fresh
# install gets exactly these. To retire a model, set is_active=False on its
# row and drop it here; never delete the row (bots keep their model).
_CLAUDE = ["Chat", "Reasoning", "Code", "Analysis"]
CURATED_MODELS = {
    "Bedrock": [
        {
            "model_id": "us.anthropic.claude-haiku-5-5",
            "display_name": "Claude Haiku 5.5",
            "capabilities": ["Chat", "Basic Reasoning", "Code"],
        },
        {
            "model_id": "us.anthropic.claude-sonnet-4-6",
            "display_name": "Claude Sonnet 4.6",
            "capabilities": _CLAUDE,
        },
        {
            "model_id": "us.anthropic.claude-sonnet-5-5",
            "display_name": "Claude Sonnet 5.5",
            "capabilities": _CLAUDE,
        },
        {
            "model_id": "us.anthropic.claude-opus-4-7",
            "display_name": "Claude Opus 4.7",
            "capabilities": _CLAUDE,
        },
        {
            "model_id": "us.anthropic.claude-opus-5-5",
            "display_name": "Claude Opus 5.5",
            "capabilities": _CLAUDE,
        },
        # Open-weight models, hosted by AWS. Each must also be in
        # engines/stock.py (OPEN_MODELS) and in the instance role (iam.tf).
        {
            "model_id": "openai.gpt-oss-120b-1:0",
            "display_name": "GPT-OSS 120B (open weights)",
            "capabilities": ["Chat", "Reasoning"],
        },
        {
            "model_id": "mistral.mistral-large-3-675b-instruct",
            "display_name": "Mistral Large 3 (open weights)",
            "capabilities": ["Chat", "Reasoning"],
        },
        {
            "model_id": "qwen.qwen3-next-80b-a3b",
            "display_name": "Qwen3 Next 80B (open weights)",
            "capabilities": ["Chat", "Reasoning"],
        },
        # OpenAI's GPT models on Bedrock: no OpenAI key, same three places.
        {
            "model_id": "us.openai.gpt-6.3-astra",
            "display_name": "GPT-6.3 Astra",
            "capabilities": ["Chat", "Reasoning", "Code", "Analysis"],
        },
        {
            "model_id": "us.openai.gpt-6.2-sol",
            "display_name": "GPT-6.2 Sol",
            "capabilities": ["Chat", "Reasoning", "Code", "Analysis"],
        },
        # Amazon's own model, built for software engineering work.
        {
            "model_id": "us.amazon.ergo-1.0",
            "display_name": "Amazon Ergo 1.0",
            "capabilities": ["Chat", "Reasoning", "Code"],
        },
    ],
}


class Model(models.Model):
    """AI model with capabilities and provider relationship"""

    provider = models.ForeignKey(
        ModelProvider,
        on_delete=models.CASCADE,
        related_name="models",
    )
    model_id = models.CharField(
        max_length=255,
        help_text="The actual model ID used by the provider",
    )
    display_name = models.CharField(max_length=255, help_text="Human-readable name")
    description = models.TextField(blank=True)
    capabilities = models.JSONField(
        default=list,
        help_text="List of capabilities like ['Chat', 'Reasoning', 'Code']",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.provider.display_name} - {self.display_name}"

    @property
    def retired(self):
        """Not offered for new bots; bots already on it keep it (frozen)."""
        return not (self.is_active and self.provider.is_active)

    class Meta:
        unique_together = ["provider", "model_id"]
        ordering = ["provider__name", "display_name"]

    @classmethod
    def get_or_create_default_models(cls):
        """Create the curated models that don't exist yet.

        Runs on every container start (load_bots). It only creates missing rows:
        it never re-activates a model someone retired, and never touches others.
        """
        providers = ModelProvider.get_or_create_default_providers()

        created_models = []
        for provider_name, models_list in CURATED_MODELS.items():
            provider = providers[provider_name]
            for model_data in models_list:
                model, created = cls.objects.get_or_create(
                    provider=provider,
                    model_id=model_data["model_id"],
                    defaults={
                        "display_name": model_data["display_name"],
                        "capabilities": model_data["capabilities"],
                    },
                )
                if created:
                    created_models.append(model)

        return created_models


class ModerationSettings(models.Model):
    enabled = models.BooleanField(
        default=True,
        help_text="When disabled, all content moderation is bypassed globally",
    )
    updated_at = models.DateTimeField(auto_now=True)
    history = HistoricalRecords(excluded_fields=["updated_at"])

    class Meta:
        # A singleton on/off switch, so singular in the admin list too.
        verbose_name = verbose_name_plural = "Moderation switch"

    def save(self, *args, **kwargs):
        # Enforce singleton pattern
        if not self.pk and ModerationSettings.objects.exists():
            raise ValueError("Only one ModerationSettings record is allowed")
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Moderation {'Enabled' if self.enabled else 'Disabled'}"


def conversations_naming(names):
    """Conversations that name one of `names` (a list or a values() subquery).

    A bot is named by the conversation (bot_name) and by each of its utterances
    (Utterance.bot_name). They can differ: a reused conversation_id with another
    bot_name stamps that bot on the utterances only. Both count.
    """
    if isinstance(names, models.QuerySet):
        # Read the names first and compare them as plain values. As a subquery
        # MySQL compares two columns, and refuses (error 1267) when the tables
        # differ in collation, as production's do.
        names = list(names.values_list("name", flat=True))
    # EXISTS, not a join on utterances: the join needs DISTINCT, and DISTINCT
    # compares every column of every joined row (bot_config is several KB).
    # On production that made one count take about 12 seconds.
    return Conversation.objects.filter(
        models.Q(bot_name__in=names)
        | models.Exists(
            Utterance.objects.filter(
                conversation=models.OuterRef("pk"), bot_name__in=names
            )
        )
    )


class BotQuerySet(models.QuerySet):
    def delete(self):
        # Bulk deletes skip Bot.delete(), so they get the same guard.
        used = conversations_naming(self.values("name"))
        if used.exists():
            raise models.ProtectedError(
                "Bots with conversations can't be deleted.", used
            )
        return super().delete()


class Bot(models.Model):
    objects = BotQuerySet.as_manager()
    # Make name the unique identifier
    name = models.CharField(max_length=255, unique=True, default="DefaultBotName")
    prompt = models.TextField()  # Bot's prompt
    # Use foreign key to Model instead of separate model_type and model_id
    # Keep old fields for migration compatibility
    model_type = models.CharField(
        max_length=255,
        default="OpenAI",
        null=True,
        blank=True,
    )
    model_id = models.CharField(
        max_length=255,
        default="gpt-4o-mini",
        null=True,
        blank=True,
    )
    ai_model = models.ForeignKey(
        Model,
        # PROTECT: deleting a model must never delete the bots (and the study
        # configuration) on it. Retire a model with is_active=False instead.
        on_delete=models.PROTECT,
        related_name="bots",
        null=False,
        blank=False,
    )
    initial_utterance = models.TextField(blank=True, null=True)

    # New Column:
    AVATAR_CHOICES = [
        ("none", "None"),
        ("default", "Default"),
        ("user", "User Provided"),
    ]
    avatar_type = models.CharField(
        max_length=20,
        choices=AVATAR_CHOICES,
        default="none",
    )

    # Avatar generation prompt
    avatar_prompt = models.TextField(
        blank=True,
        null=True,
        help_text="Prompt used for generating bot avatars. If empty, will use default prompt.",
    )

    # Message chunking control (bot-specific)
    chunk_messages = models.BooleanField(
        default=True,
        help_text="If true, split responses into human-like chunks; if false, send as one blob",
    )

    # Humanlike delay control (bot-specific)
    humanlike_delay = models.BooleanField(
        default=True,
        help_text="If true, apply human-like typing delays; if false, show messages instantly",
    )

    # NEW: Humanlike delay configuration (bot-specific) - all in seconds
    # Reading parameters
    reading_words_per_minute = models.FloatField(
        default=250.0,
        help_text="Words per minute reading speed for calculating reading delay",
    )
    reading_jitter_min = models.FloatField(
        default=0.1,
        help_text="Minimum reading jitter in seconds",
    )
    reading_jitter_max = models.FloatField(
        default=0.3,
        help_text="Maximum reading jitter in seconds",
    )
    reading_thinking_min = models.FloatField(
        default=0.2,
        help_text="Minimum reading thinking time in seconds",
    )
    reading_thinking_max = models.FloatField(
        default=0.5,
        help_text="Maximum reading thinking time in seconds",
    )

    # Writing parameters
    writing_words_per_minute = models.FloatField(
        default=200.0,
        help_text="Words per minute writing speed for calculating writing delay",
    )
    writing_jitter_min = models.FloatField(
        default=0.05,
        help_text="Minimum writing jitter in seconds",
    )
    writing_jitter_max = models.FloatField(
        default=0.15,
        help_text="Maximum writing jitter in seconds",
    )
    writing_thinking_min = models.FloatField(
        default=0.1,
        help_text="Minimum writing thinking time in seconds",
    )
    writing_thinking_max = models.FloatField(
        default=0.3,
        help_text="Maximum writing thinking time in seconds",
    )

    # Intra-message delays
    intra_message_delay_min = models.FloatField(
        default=0.1,
        help_text="Minimum delay between message parts in seconds",
    )
    intra_message_delay_max = models.FloatField(
        default=0.3,
        help_text="Maximum delay between message parts in seconds",
    )
    min_reading_delay = models.FloatField(
        default=1.0,
        help_text="Minimum reading delay in seconds",
    )

    # Follow-up on idle settings
    follow_up_on_idle = models.BooleanField(
        default=False,
        help_text="If true, bot will send follow-up messages when user is idle",
    )
    idle_time_minutes = models.IntegerField(
        default=2,
        help_text="Minutes of inactivity before considering user idle",
    )
    follow_up_instruction_prompt = models.TextField(
        blank=True,
        null=True,
        help_text="Instructions for generating follow-up messages when user is idle",
    )
    recurring_followup = models.BooleanField(
        default=False,
        help_text="If true, bot will keep sending follow-up messages while user is idle. If false, bot will only send one follow-up per idle period.",
    )

    # Survey context — answers collected before the conversation (see
    # chatbot/services/survey.py and docs/survey-integration/qualtrics.rst)
    survey_context_enabled = models.BooleanField(
        default=False,
        help_text="Give this bot the participant's pre-conversation survey answers. This checkbox is the switch: a blank preamble below does NOT turn it off. Leave unticked for a control condition.",
    )
    survey_context_preamble = models.TextField(
        blank=True,
        default="",
        help_text="Optional sentence introducing the answers to the model, e.g. 'The participant answered these questions before talking to you:'. Leave blank to pass the answers with no introduction. This does not switch the feature on or off — the checkbox above does.",
    )
    survey_context_in_followup = models.BooleanField(
        default=True,
        help_text="If true, survey context is also included when generating idle follow-up messages. Only has an effect when a survey context preamble is set.",
    )

    # Transcript length control
    max_transcript_length = models.IntegerField(
        default=-1,
        help_text="Maximum number of messages to include in chat history. 0 = no chat history (only current message), 1+ = include that many most recent messages, negative = unlimited history.",
    )

    # Web search: what this bot may look up. The server must also have a search
    # backend (settings.WEB_SEARCH_BACKEND); see services/web_search.py.
    web_search = models.CharField(
        max_length=20,
        choices=[
            ("off", "Off"),
            ("open_web", "The open web"),
            ("listed_sites", "Only the sites listed below"),
        ],
        default="off",
        help_text="Whether the bot may search the web to answer. On the open web, two participants asking the same thing can get different sources; listed sites keep that under your control.",
    )
    web_search_sites = models.TextField(
        blank=True,
        default="",
        help_text="Used with 'Only the sites listed below'. One site per line, for example cdc.gov",
    )
    web_search_results = models.PositiveSmallIntegerField(
        default=5,
        validators=[MinValueValidator(1), MaxValueValidator(10)],
        help_text="How many results the bot is given for each search (1 to 10).",
    )
    web_search_max_per_reply = models.PositiveSmallIntegerField(
        default=2,
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        help_text="The most searches the bot may make for one reply (1 to 5). Each search makes the reply slower.",
    )
    web_search_max_per_conversation = models.PositiveSmallIntegerField(
        default=20,
        validators=[MinValueValidator(1)],
        help_text="The most searches in one conversation. After that the bot answers without searching.",
    )

    # Moderation settings - individual fields for each category
    moderation_harassment = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=0.50,
        help_text="Harassment threshold (0.0-1.0, lower = stricter)",
    )
    moderation_harassment_threatening = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=0.10,
        help_text="Harassment/threatening threshold (0.0-1.0, lower = stricter)",
    )
    moderation_hate = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=0.50,
        help_text="Hate threshold (0.0-1.0, lower = stricter)",
    )
    moderation_hate_threatening = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=0.10,
        help_text="Hate/threatening threshold (0.0-1.0, lower = stricter)",
    )
    # Added after the fact: omni-moderation has scored these since launch, but
    # without the fields there was no threshold to compare against and both
    # categories were silently unenforceable.
    moderation_illicit = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=0.50,
        help_text="Illicit behaviour threshold (0.0-1.0, lower = stricter)",
    )
    moderation_illicit_violent = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=0.10,
        help_text="Illicit/violent threshold (0.0-1.0, lower = stricter)",
    )
    moderation_self_harm = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=0.20,
        help_text="Self-harm threshold (0.0-1.0, lower = stricter)",
    )
    moderation_self_harm_instructions = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=0.50,
        help_text="Self-harm/instructions threshold (0.0-1.0, lower = stricter)",
    )
    moderation_self_harm_intent = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=0.70,
        help_text="Self-harm/intent threshold (0.0-1.0, lower = stricter)",
    )
    moderation_sexual = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=0.50,
        help_text="Sexual threshold (0.0-1.0, lower = stricter)",
    )
    moderation_sexual_minors = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=0.20,
        help_text="Sexual/minors threshold (0.0-1.0, lower = stricter)",
    )
    moderation_violence = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=0.70,
        help_text="Violence threshold (0.0-1.0, lower = stricter)",
    )
    moderation_violence_graphic = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=0.80,
        help_text="Violence/graphic threshold (0.0-1.0, lower = stricter)",
    )

    # Many-to-many relationship with personas
    personas = models.ManyToManyField(
        Persona,
        blank=True,
        related_name="bots",
        help_text="Select personas that this bot should embody",
    )
    # See the edit-history note at the top of this module.
    history = HistoricalRecords(m2m_fields=["personas"])

    def __str__(self):
        return self.name

    def conversation_count(self):
        # By the saved name: an unsaved rename must not hide the conversations.
        return conversations_naming(
            Bot.objects.filter(pk=self.pk).values("name")
        ).count()

    @staticmethod
    def in_use_message(n):
        s = "" if n == 1 else "s"
        return f"This bot has {n} conversation{s}, so it can't be deleted or renamed."

    def clean(self):
        # Conversations name their bot, so a rename detaches them like a delete.
        old = Bot.objects.filter(pk=self.pk).values_list("name", flat=True).first()
        if old is not None and old != self.name:
            n = self.conversation_count()
            if n:
                raise ValidationError({"name": self.in_use_message(n)})

    def save(self, *args, **kwargs):
        self.clean()  # the rename guard, for code paths that skip forms
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        # Last line of defence: no code path may orphan a study's conversations.
        n = self.conversation_count()
        if n:
            raise models.ProtectedError(
                self.in_use_message(n),
                conversations_naming(Bot.objects.filter(pk=self.pk).values("name")),
            )
        return super().delete(*args, **kwargs)

    def get_moderation_threshold(self, category):
        """Threshold for one OpenAI moderation category.

        The field name is derived rather than looked up in a hand-maintained
        map. That map was the reason `illicit` and `illicit/violent` went
        unenforced: OpenAI added the categories, nobody added the entries, and
        both silently fell through to the unreachable 1.0 default. Deriving the
        name means declaring the Bot field is enough to make a category work.

        Unknown categories still return 1.0 so an unrecognised one can never
        block on its own; moderate_message logs them so they get noticed.
        """
        value = getattr(self, moderation_field_name(category), None)
        return float(value) if value is not None else 1.0

    @classmethod
    def default_moderation_threshold(cls, category):
        """This category's configured default, for callers with no Bot instance.

        Reads the field's own default so there is exactly one definition of it;
        duplicated copies of the defaults are what let categories drift out of
        sync in the first place.
        """
        try:
            field = cls._meta.get_field(moderation_field_name(category))
        except FieldDoesNotExist:
            return 1.0
        return float(field.default)

    @classmethod
    def get_default_model(cls):
        """Get or create a default model for bots"""
        # Ensure default models exist
        Model.get_or_create_default_models()

        # The first offered model (preferably Claude Haiku 5.5, the fastest
        # and cheapest on Bedrock); never a retired one.
        offered = Model.objects.filter(is_active=True, provider__is_active=True)
        try:
            return (
                offered.filter(
                    provider__name="Bedrock", model_id="us.anthropic.claude-haiku-5-5"
                ).first()
                or offered.first()
            )
        except Exception:
            return None


class Keystroke(models.Model):
    # Respnose_ID but not FK to conversation because keystroke logging can happen without conversation registration
    conversation_id = models.CharField(max_length=255)
    total_time_on_page = models.FloatField()
    total_time_away_from_page = models.FloatField()
    keystroke_count = models.IntegerField()
    timestamp = models.DateTimeField(auto_now_add=False)

    def __str__(self):
        return (
            f"Keystroke log for conversation {self.conversation_id} at {self.timestamp}"
        )


def generate_survey_token():
    """A fresh ingest token. 64 hex characters from the OS random source."""
    return secrets.token_hex(32)


class SurveyIngestToken(models.Model):
    """
    A shared secret the survey tool sends to /api/survey_response/.

    Issued from the admin panel so a researcher can start a study without an
    AWS console or a redeploy. The token is stored in readable form because
    whoever configures the survey has to copy it into the survey tool — the
    protection is that only admin users can see this table.

    The SURVEY_INGEST_TOKEN environment variable keeps working alongside these,
    for deployments that prefer to manage the secret as infrastructure.
    """

    token = models.CharField(
        max_length=64,
        unique=True,
        default=generate_survey_token,
        editable=False,
        help_text="Generated automatically. Copy this into your survey tool as the X-Survey-Token header.",
    )
    note = models.CharField(
        max_length=255,
        help_text="What this token is for, e.g. 'Stress study, wave 1'. Only for your own reference.",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Untick to revoke this token without deleting the record. A revoked token is rejected immediately.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    # The token is never edited (editable=False), so its history adds nothing
    # but another copy of a live secret for anyone who can read history.
    history = HistoricalRecords(excluded_fields=["token", "created_at"])

    class Meta:
        verbose_name = "Survey ingest token"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.note} ({'active' if self.is_active else 'revoked'})"


class SurveyResponse(models.Model):
    """
    Answers a participant gave in the survey tool before reaching the chatbot.

    Like Keystroke, this deliberately holds no ForeignKey: the survey tool
    POSTs these answers while the participant is still mid-survey, so the
    Conversation does not exist yet. initialize_conversation looks the row up
    by (survey_id, participant_id) and snapshots it onto the conversation.
    """

    survey_id = models.CharField(max_length=255)
    participant_id = models.CharField(max_length=255)
    answers = models.JSONField(
        default=list,
        help_text="List of {'question': ..., 'answer': ...} in the order asked. Neither the number of questions nor the length of an answer is capped.",
    )
    received_at = models.DateTimeField(auto_now=True)

    class Meta:
        # One row per participant per survey: the survey tool may retry, and a
        # participant may restart the survey. Both overwrite rather than
        # accumulate ambiguous duplicates.
        unique_together = ("survey_id", "participant_id")

    def __str__(self):
        return (
            f"Survey response for participant {self.participant_id} "
            f"in survey {self.survey_id} ({len(self.answers or [])} answers)"
        )


class Avatar(models.Model):
    # New Column:
    CONDITION_CHOICES = [
        ("control", "control"),
        ("similar", "similar"),
        ("dissimilar", "dissimilar"),
    ]
    bot = models.ForeignKey(
        Bot,
        on_delete=models.CASCADE,
        related_name="avatars",
        null=True,
        blank=True,
    )
    bot_conversation = models.CharField(max_length=255, null=True, blank=True)
    condition = models.CharField(
        max_length=20,
        choices=CONDITION_CHOICES,
        default="similar",
    )
    participant_avatar = models.TextField(null=True, blank=True)
    chatbot_avatar = models.TextField(null=True, blank=True)

    def __str__(self):
        return f"Avatar for Conversation {self.bot.name} {self.bot.avatar_type} {self.condition} {self.participant_avatar} {self.chatbot_avatar}"


class AccessLog(models.Model):
    """
    Who viewed, changed, or exported what in the admin and staff-only API.

    Django's admin LogEntry only records add/change/delete, so it cannot say who
    looked at or downloaded participant data. Rows are written by
    chatbot.access_log and never edited. `username` is a snapshot: it survives
    the user being deleted (`user` goes NULL) and is the only identity a failed
    login has.
    """

    class Action(models.TextChoices):
        VIEW = "view"
        CHANGE = "change"
        EXPORT = "export"
        LOGIN = "login"
        LOGOUT = "logout"
        LOGIN_FAILED = "login_failed"
        PASSWORD_RESET_REQUESTED = "password_reset_requested"
        PASSWORD_SET = "password_set"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    username = models.CharField(max_length=150)
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    action = models.CharField(max_length=32, choices=Action.choices)
    method = models.CharField(max_length=10)
    path = models.CharField(max_length=1024)
    query = models.CharField(max_length=1024, blank=True)
    status_code = models.PositiveSmallIntegerField(null=True, blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        ordering = ["-timestamp"]

    def __str__(self):
        return f"{self.username} {self.action} {self.path} at {self.timestamp}"


class DatabaseAccessQuerySet(models.QuerySet):
    def active(self):
        """
        Records that open the bastion now: not expired, and the user is active
        and still holds the right (directly, through a group, or as superuser).
        Taking the right away or deactivating the user is enough to shut them out.
        """
        holders = get_user_model().objects.with_perm("chatbot.use_database_access")
        return self.filter(expires_at__gt=timezone.now(), user__in=holders)


class DatabaseAccess(models.Model):
    """
    A researcher's way into the database with their own SQL tool: the SSH
    public key and the address the bastion accepts them from, until expires_at.

    The record alone opens nothing: see DatabaseAccessQuerySet.active.
    """

    objects = DatabaseAccessQuerySet.as_manager()

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="database_access",
    )
    public_key = models.TextField(
        help_text="Your SSH public key: the one line in the file ending in .pub."
    )
    ip = models.GenericIPAddressField(
        protocol="IPv4", help_text="The address you connect from."
    )
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    history = HistoricalRecords(excluded_fields=["created_at", "updated_at"])

    class Meta:
        verbose_name_plural = "Database access"
        permissions = [
            (
                "use_database_access",
                "Can connect to the database with their own SQL tool",
            )
        ]

    def __str__(self):
        return f"Database access for {self.user}"

    def clean(self):
        # Forms call this, so a key that is not one cannot be saved through them.
        try:
            self.public_key = clean_public_key(self.public_key)
        except ValueError as error:
            raise ValidationError({"public_key": str(error)}) from None

    @property
    def login_name(self):
        """The user's MySQL login (services/db_logins.py)."""
        return f"dbx_u{self.user_id}"


class ExportToken(models.Model):
    """
    A user's personal token for GET /api/export/corpus.zip (corpus_export.py),
    which an analysis tool such as ckviz sends as "Authorization: Bearer ...".

    One per user. Only the SHA-256 of the token is kept, so nobody who reads
    this table, or a backup of it, can use one. A fast hash is enough: the
    token is 256 random bits, not a password a person chose.

    The token only says who is asking. What they may export is decided from
    their account at every request, so the record alone opens nothing.

    A password change ends the token, as it ends the user's sessions, and by
    the same means: the record keeps Django's session auth hash (an HMAC of
    the password hash under SECRET_KEY) from when the token was made, and
    corpus_export compares it at every request. Nothing has to notice the
    change, so no way of writing a password can be missed. Rotating
    SECRET_KEY ends every token too, as it signs everyone out.
    """

    LIFETIME = timedelta(days=30)

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="export_token"
    )
    token_hash = models.CharField(max_length=64, unique=True, editable=False)
    password_fingerprint = models.CharField(max_length=64, editable=False)
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # Who made or revoked a token, and when. Never the hash.
    history = HistoricalRecords(
        excluded_fields=[
            "token_hash",
            "password_fingerprint",
            "created_at",
            "updated_at",
        ]
    )

    def __str__(self):
        return f"Export token of {self.user}"

    @staticmethod
    def hash(token):
        return hashlib.sha256(token.encode()).hexdigest()

    @classmethod
    def issue(cls, user):
        """Make the user's token, in place of the one they had. Returns it:
        the only time it exists outside the caller's hands."""
        token = "cbl_" + secrets.token_urlsafe(32)
        cls.objects.update_or_create(
            user=user,
            defaults={
                "token_hash": cls.hash(token),
                "password_fingerprint": user.get_session_auth_hash(),
                "expires_at": timezone.now() + cls.LIFETIME,
            },
        )
        return token
