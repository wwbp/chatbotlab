from django.conf import settings
from django.core.management.base import BaseCommand

from chatbot.services import db_logins


class Command(BaseCommand):
    help = (
        "Make the SQL page's database login (settings.SQL_PAGE_LOGIN): set its "
        "password and let it SELECT from settings.SQL_PAGE_TABLES only. Safe to "
        "run again at any time; every app server runs it at start."
    )

    def handle(self, *args, **options):
        login, tables = settings.SQL_PAGE_LOGIN, list(settings.SQL_PAGE_TABLES)
        db_logins.ensure_login(login["USER"], login["PASSWORD"], tables)
        self.stdout.write(f"Login {login['USER']} can read: {', '.join(tables)}")
