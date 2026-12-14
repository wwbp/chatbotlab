from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("chatbot", "0055_web_search"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="utterance",
            index=models.Index(
                fields=["conversation", "created_time"], name="utterance_conv_created"
            ),
        ),
        migrations.AddIndex(
            model_name="utterance",
            index=models.Index(fields=["created_time"], name="utterance_created"),
        ),
    ]
