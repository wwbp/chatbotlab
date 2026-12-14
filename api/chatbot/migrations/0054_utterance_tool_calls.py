from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("chatbot", "0053_stop_offering_direct_gpt"),
    ]

    operations = [
        migrations.AddField(
            model_name="utterance",
            name="tool_calls",
            field=models.JSONField(
                blank=True,
                help_text="Tools the model used for this reply, with what each returned; empty if none",
                null=True,
            ),
        ),
    ]
