"""Journey 3: a Data viewer opens the Studies page, filters it, and downloads a
study's zip; the zip holds the four CSVs and their row counts match the
page. Locally the numbers must also equal expected/local_study.json (the
study seed.py creates). Elsewhere set E2E_STUDY to a study that exists.

The page is read-only. The download is skipped with E2E_READ_ONLY=1: it
copies participant data to the machine running the journey.
"""

import csv
import datetime as dt
import io
import json
import os
import re
import zipfile
from pathlib import Path

import pytest

LOCAL = json.loads((Path(__file__).parent / "expected/local_study.json").read_text())
STUDY = os.getenv("E2E_STUDY", LOCAL["study"])
EXPECTED = LOCAL if STUDY == LOCAL["study"] else None
FILES = {
    "conversations.csv",
    "utterances.csv",
    "keystrokes.csv",
    "survey_responses.csv",
}


def study_row(page):
    return page.locator("#studies tbody tr").filter(
        has=page.get_by_role("rowheader", name=STUDY, exact=True)
    )


def read_row(page):
    cells = study_row(page).locator("td")
    conditions = {}
    for item in cells.nth(1).locator("li").all_inner_texts():
        name, _, count = item.rpartition(": ")
        conditions[name] = int(count)
    return {
        "conversations": int(cells.nth(0).inner_text()),
        "utterances": int(cells.nth(2).inner_text()),
        "conditions": conditions,
    }


def a_condition(row):
    if EXPECTED:
        return next(iter(EXPECTED["filtered_by_condition"]))
    named = [c for c in row["conditions"] if c not in ("(none)", "(empty)")]
    if not named:
        pytest.skip(f"study {STUDY!r} has no named condition to filter by")
    return named[0]


def open_studies(staff_page, query=""):
    page = staff_page("data_viewer")
    page.goto("/api/admin/studies/" + query)
    if not study_row(page).count():
        pytest.skip(f"no study {STUDY!r} on the Studies page")
    return page


def test_studies_page_and_filters(staff_page):
    page = open_studies(staff_page)
    row = read_row(page)
    assert sum(row["conditions"].values()) == row["conversations"]
    if EXPECTED:
        assert row == EXPECTED["row"]

    condition = a_condition(row)
    page.get_by_label("Condition").select_option(condition)
    page.get_by_role("button", name="Filter").click()
    filtered = read_row(page)
    assert filtered["conditions"] == {condition: row["conditions"][condition]}
    assert filtered["conversations"] == row["conditions"][condition]
    if EXPECTED:
        assert filtered == EXPECTED["filtered_by_condition"][condition]["row"]

    # A date range around all of the study's conversations keeps the row.
    cells = study_row(page).locator("td")
    first, last = cells.nth(3).inner_text(), cells.nth(4).inner_text()
    page.goto("/api/admin/studies/")
    page.get_by_label("Started from").fill(first)
    page.get_by_label("Started to").fill(last)
    page.get_by_role("button", name="Filter").click()
    assert study_row(page).count() == 1, f"{STUDY!r} gone for {first}..{last}"
    assert read_row(page) == row

    # Started after the last conversation: the study drops out.
    after = (dt.date.fromisoformat(last) + dt.timedelta(days=1)).isoformat()
    page.goto("/api/admin/studies/")
    page.get_by_label("Started from").fill(after)
    page.get_by_role("button", name="Filter").click()
    assert study_row(page).count() == 0, f"{STUDY!r} still shown from {after}"

    # A date range before any data: the study drops out.
    page.goto("/api/admin/studies/")
    page.get_by_label("Started to").fill("2000-01-01")
    page.get_by_role("button", name="Filter").click()
    assert study_row(page).count() == 0
    assert page.get_by_text("No conversations match these filters.").is_visible()


def download_counts(page):
    with page.expect_download() as download:
        study_row(page).get_by_role("button", name=re.compile("Download zip")).click()
    counts = {}
    with zipfile.ZipFile(download.value.path()) as archive:
        for name in archive.namelist():
            text = archive.read(name).decode("utf-8-sig")
            counts[name] = len(list(csv.reader(io.StringIO(text)))) - 1
    return counts


@pytest.mark.writes
def test_study_zip_matches_the_page(staff_page):
    page = open_studies(staff_page)
    row = read_row(page)
    counts = download_counts(page)
    assert set(counts) == FILES
    assert counts["conversations.csv"] == row["conversations"]
    assert counts["utterances.csv"] == row["utterances"]
    if EXPECTED:
        assert counts == EXPECTED["zip"]

    condition = a_condition(row)
    page.goto("/api/admin/studies/?" + f"user_group={condition}")
    filtered = read_row(page)
    counts = download_counts(page)
    assert counts["conversations.csv"] == filtered["conversations"]
    assert counts["utterances.csv"] == filtered["utterances"]
    if EXPECTED:
        assert counts == EXPECTED["filtered_by_condition"][condition]["zip"]
