"""Journey 2: each staff role signs in and sees, and may change, exactly what
expected/roles.json records. Read-only: nothing is saved.

A difference fails with a diff of the role's admin front page (group ->
model -> links offered: add, change or view) against the recording.
"""

import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from conftest import admin_index

EXPECTED = json.loads((Path(__file__).parent / "expected/roles.json").read_text())


@pytest.mark.parametrize("role", EXPECTED)
def test_role_sees_what_it_should(staff_page, role):
    page = staff_page(role)
    assert admin_index(page) == EXPECTED[role]["index"]
    for path in EXPECTED[role]["forbidden"]:
        assert page.request.get(path).status == 403, path


@pytest.mark.parametrize(
    "role, editable", [("config_editor", True), ("data_viewer", False)]
)
def test_bot_form_is_editable_only_for_config_editors(staff_page, role, editable):
    page = staff_page(role)
    page.goto("/api/admin/chatbot/bot/")
    first = page.locator("#result_list tbody th a").first
    if not first.count():
        pytest.skip("no bot to open")
    first.click()
    save = page.get_by_role("button", name="Save", exact=True)
    if editable:
        expect(save).to_be_visible()
    else:
        expect(save).to_have_count(0)
        expect(page.get_by_role("link", name="Close")).to_be_visible()
