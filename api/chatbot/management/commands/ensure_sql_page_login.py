from django.conf import settings
from django.core.management.base import BaseCommand

from chatbot.admin_studies import EXPORT_FILES
from chatbot.models import Bot, Persona
from chatbot.services import db_logins

# The participant data, and the bots and personas it refers to. No column of
# these holds a key, token or password.
MODELS = (*(model for _filename, model in EXPORT_FILES), Bot, Persona)


class Command(BaseCommand):
    help = (
        "Make the SQL page's database login (settings.SQL_PAGE_LOGIN): set its "
        "password and let it SELECT from the study-data tables only. Safe to "
        "run again at any time; every app server runs it at start."
    )

    def handle(self, *args, **options):
        login = settings.SQL_PAGE_LOGIN
        tables = [model._meta.db_table for model in MODELS]  # noqa: SLF001
        db_logins.ensure_login(login["USER"], login["PASSWORD"], tables)
        self.stdout.write(f"Login {login['USER']} can read: {', '.join(tables)}")
