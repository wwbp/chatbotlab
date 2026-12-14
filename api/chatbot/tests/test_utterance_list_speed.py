"""
The Utterances list in the admin must not read the whole table.

Utterance rows are large (each bot reply holds the prompt it was sent), so any
query that scans or sorts the table reads hundreds of megabytes. On production
the list took 29 seconds, all of it in the database. The list page's first
screen has to come from indexes:

  - the rows are shown grouped by conversation, oldest first; that order is an
    index, and no part of it runs the other way (a mixed order cannot use one)
  - the date drill-down's first and last dates come from an index on the date

Coverage:
  - the two indexes exist on the table
  - the list's ORDER BY is ascending throughout and ends on the primary key
  - with a few thousand rows, MySQL reads the first page in index order
    (no filesort) and finds the first and last date without touching rows
"""

import re
import uuid

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from chatbot.models import Utterance

LIST = "/api/admin/chatbot/utterance/"
TABLE = "chatbot_utterance"


@pytest.fixture
def staff(db):
    client = Client()
    client.force_login(
        User.objects.create_superuser(
            f"root_{uuid.uuid4().hex[:8]}", "s@example.org", "x"
        )
    )
    return client


@pytest.fixture
def many_utterances(make_conversation):
    conversations = [make_conversation() for _ in range(30)]
    now = timezone.now()
    Utterance.objects.bulk_create(  # in batches: the rows are large
        Utterance(
            conversation=conversations[i % 30],
            speaker_id="user" if i % 2 else "assistant",
            text=f"message {i}",
            # As large as a real row: with small rows MySQL rightly prefers to
            # scan and sort, and the plan would say nothing about production.
            instruction_prompt="x" * 3000,
            created_time=now,
        )
        for i in range(3000)
    )
    with connection.cursor() as cursor:
        cursor.execute(f"ANALYZE TABLE {TABLE}")
        cursor.fetchall()


def _list_queries(staff):
    with CaptureQueriesContext(connection) as queries:
        assert staff.get(LIST).status_code == 200
    return [q["sql"] for q in queries.captured_queries]


def _first_page(staff):
    (page,) = [q for q in _list_queries(staff) if "ORDER BY" in q and "LIMIT" in q]
    return page


def _explain(sql):
    with connection.cursor() as cursor:
        cursor.execute("EXPLAIN " + sql)
        columns = [c[0].lower() for c in cursor.description]
        rows = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
    # Only what the tests read, so a failure prints the whole plan.
    return [
        {k: row[k] for k in ("table", "type", "key", "rows", "extra")} for row in rows
    ]


@pytest.mark.django_db
def test_the_table_has_the_two_indexes():
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(cursor, TABLE)
    indexes = [c["columns"] for c in constraints.values() if c["index"]]

    assert ["conversation_id", "created_time"] in indexes
    assert ["created_time"] in indexes


# ANALYZE TABLE ends the open transaction, so the tests that fill the table
# clean up by emptying it afterwards (transaction=True), not by rolling back.


@pytest.mark.django_db(transaction=True)
def test_the_list_order_is_ascending_throughout_and_ends_on_the_primary_key(
    staff, many_utterances
):
    order_by = re.search(r"ORDER BY (.*?) LIMIT", _first_page(staff)).group(1)

    assert "DESC" not in order_by
    columns = [re.findall(r"`(\w+)`", part)[-1] for part in order_by.split(",")]
    assert columns == ["conversation_id", "created_time", "id"]


@pytest.mark.django_db(transaction=True)
def test_mysql_reads_the_first_page_in_index_order(staff, many_utterances):
    plan = _explain(_first_page(staff))

    assert not any("filesort" in (row["extra"] or "") for row in plan), plan
    utterance = next(r for r in plan if r["table"] == TABLE)
    assert utterance["key"] == "utterance_conv_created"


@pytest.mark.django_db(transaction=True)
def test_the_first_and_last_date_come_from_the_index(staff, many_utterances):
    (dates,) = [q for q in _list_queries(staff) if "MIN(" in q and "MAX(" in q]

    plan = _explain(dates)

    # MySQL answers MIN/MAX from the ends of an index without opening the table.
    assert any("optimized away" in (row["extra"] or "") for row in plan), plan
