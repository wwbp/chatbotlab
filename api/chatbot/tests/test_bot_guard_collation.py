"""
Production's tables do not all have the same collation. On 2026-12-08 every
bot page in the admin answered 500 there:

    (1267) Illegal mix of collations (utf8mb4_unicode_ci,IMPLICIT) and
    (utf8mb4_0900_ai_ci,IMPLICIT) for operation '='

The bot guard compared Bot.name with Conversation.bot_name inside the
database (a subquery), and MySQL refuses to compare two columns whose
collations differ. A database built by the migrations in one go has one
collation everywhere, so no other test saw it.
"""

import pytest
from django.db import connection
from django.db.models import ProtectedError

from chatbot.models import Bot


def _collation(table):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT TABLE_COLLATION FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
            [table],
        )
        return cursor.fetchone()[0]


def _convert(table, collation):
    with connection.cursor() as cursor:
        cursor.execute(
            f"ALTER TABLE {table} CONVERT TO CHARACTER SET utf8mb4 COLLATE {collation}"
        )


@pytest.mark.django_db(transaction=True)
def test_bot_guard_works_when_tables_differ_in_collation(make_bot, make_conversation):
    bot = make_bot()
    make_conversation(bot=bot)

    before = _collation("chatbot_conversation")
    other = (
        "utf8mb4_general_ci" if before == "utf8mb4_unicode_ci" else "utf8mb4_unicode_ci"
    )
    _convert("chatbot_conversation", other)
    try:
        assert _collation("chatbot_bot") != _collation("chatbot_conversation")
        assert bot.conversation_count() == 1
        with pytest.raises(ProtectedError):
            Bot.objects.filter(pk=bot.pk).delete()
    finally:
        _convert("chatbot_conversation", before)
