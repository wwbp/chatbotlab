from django.db import migrations

# The GPT models reached through OpenAI's own API. Bedrock is the main provider
# now, and GPT-6 runs there with no OpenAI key, so these are no longer offered
# for new bots. Frozen here: a migration must not change meaning later.
DIRECT_GPT = ["gpt-4o-mini", "gpt-4.1", "gpt-5-mini"]


def stop_offering(apps, schema_editor):
    """Only is_active changes. No row is deleted and no bot is touched: a bot
    already on one of these keeps it and keeps working."""
    Model = apps.get_model("chatbot", "Model")
    Model.objects.filter(provider__name="OpenAI", model_id__in=DIRECT_GPT).update(
        is_active=False
    )


def reverse_stop_offering(apps, schema_editor):
    """A deliberate no-op: to offer one again, tick "is active" on its row."""


class Migration(migrations.Migration):
    dependencies = [
        ("chatbot", "0052_utterance_conv_speaker_index"),
    ]

    operations = [
        migrations.RunPython(stop_offering, reverse_stop_offering),
    ]
