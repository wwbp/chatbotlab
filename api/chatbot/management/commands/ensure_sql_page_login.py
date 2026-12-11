from django.conf import settings
from django.core.management.base import BaseCommand
from explorer.models import DatabaseConnection
from explorer.schema import clear_schema_cache

from chatbot.services import db_logins


class Command(BaseCommand):
    help = (
        "What the SQL page needs at start: a row for each of its connections, "
        "an empty table-list cache, and its database login "
        "(settings.SQL_PAGE_LOGIN) with its password and SELECT on "
        "settings.SQL_PAGE_TABLES only. Safe to run again at any time; every "
        "app server runs it at start."
    )

    def handle(self, *args, **options):
        for alias in settings.EXPLORER_CONNECTIONS.values():
            row, _created = DatabaseConnection.objects.get_or_create(
                alias=alias,
                defaults={
                    "name": alias,
                    "engine": DatabaseConnection.DJANGO,
                    "default": alias == settings.EXPLORER_DEFAULT_CONNECTION,
                },
            )
            # A list cached by older code may name tables it should not.
            clear_schema_cache(row)

        login, tables = settings.SQL_PAGE_LOGIN, list(settings.SQL_PAGE_TABLES)
        db_logins.ensure_login(login["USER"], login["PASSWORD"], tables)
        self.stdout.write(f"Login {login['USER']} can read: {', '.join(tables)}")
