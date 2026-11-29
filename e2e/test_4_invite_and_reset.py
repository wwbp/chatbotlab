"""Journey 4: a superuser invites a person; the person sets a password from
the emailed link (3 days, one use) and signs in with their role; later they
reset it from "Forgotten your login credentials?".

The person is a fresh address at the Amazon SES mailbox simulator, so a
stack that really sends (SES) delivers to nobody; the account is deleted at
the end. The admin's "Sent set-password email" message is the assertion
that works everywhere. Reading the email itself needs E2E_MAIL_LOG_CMD
(locally: the console backend's log); without it those steps skip.

The tests share the invited account and run in file order.
"""

import json
import re
import uuid
from pathlib import Path
from urllib.parse import urlparse

import pytest
from playwright.sync_api import expect

from conftest import Secret, admin_index, fill_secret, log_in, sent_emails

pytestmark = pytest.mark.writes

DATA_VIEWER = json.loads((Path(__file__).parent / "expected/roles.json").read_text())[
    "data_viewer"
]["index"]
INVITE_SUBJECT = "Your ChatbotLab account (Penn WWBP lab)"
RESET_SUBJECT = "Reset your ChatbotLab password"
LINK = re.compile(r"https?://\S+/api/auth/reset/\S+/")


@pytest.fixture(scope="module")
def person(browser, browser_context_args, _sessions):
    """The invited person's address; their account is deleted afterwards."""
    person = {
        "email": f"success+e2e-{uuid.uuid4().hex[:10]}@simulator.amazonses.com",
        "password": Secret(uuid.uuid4().hex + "Aa1!"),
    }
    yield person
    if "user_url" in person and "superuser" in _sessions:
        context = browser.new_context(
            **browser_context_args, storage_state=_sessions["superuser"]
        )
        page = context.new_page()
        page.goto(person["user_url"] + "delete/")
        page.get_by_role("button", name=re.compile("Yes")).click()
        expect(page.locator(".messagelist .success")).to_contain_text("deleted")
        context.close()


def invited(person):
    if "user_url" not in person:
        pytest.skip("no one was invited (see the invite test)")


def one_link(message, base_url):
    """The set-password link, checked to point at this site; returns its path."""
    links = LINK.findall(message.get_payload())
    assert len(links) == 1, message.get_payload()
    assert urlparse(links[0]).netloc == urlparse(base_url).netloc
    return urlparse(links[0]).path


def set_password(page, path, password):
    page.goto(path)
    fill_secret(page.locator("#id_new_password1"), password)
    fill_secret(page.locator("#id_new_password2"), password)
    page.get_by_role("button", name="Change my password").click()
    expect(page.get_by_role("link", name="Log in")).to_be_visible()


def test_superuser_invites_a_person(staff_page, person):
    page = staff_page("superuser")
    page.goto("/api/admin/auth/user/add/")
    page.get_by_label("Email").fill(person["email"])
    page.get_by_label("First name").fill("E2E")
    page.get_by_label("Data viewer").check()
    page.get_by_role("button", name="Save", exact=True).click()
    expect(page.locator(".messagelist .success")).to_contain_text("added successfully")
    expect(page.locator(".messagelist")).not_to_contain_text("could not be sent")
    person["user_url"] = re.sub(r"change/$", "", urlparse(page.url).path)

    # Resend from the list: the message appears only if the backend sent it.
    page.goto("/api/admin/auth/user/?q=" + person["email"])
    page.locator("#result_list tbody input[type=checkbox]").check()
    page.locator("select[name=action]").select_option(label="Send set-password email")
    page.get_by_role("button", name="Go").click()
    expect(page.locator(".messagelist")).to_have_text(
        "Sent set-password email to 1 user(s)."
    )


def test_invite_link_sets_the_password_once(
    browser, browser_context_args, person, base_url
):
    invited(person)
    invites = [
        m for m in sent_emails(person["email"]) if m["Subject"] == INVITE_SUBJECT
    ]
    assert len(invites) == 2  # the invite, then the resend
    body = invites[-1].get_payload()
    assert "expires in 3 days" in body
    assert "Your access: Data viewer" in body
    assert f"Your username: {person['email'].lower()}" in body
    first, last = (one_link(m, base_url) for m in invites)

    page = browser.new_context(**browser_context_args).new_page()
    # The resend made the first link stop working.
    page.goto(first)
    expect(page.get_by_text("The password reset link was invalid")).to_be_visible()

    set_password(page, last, person["password"])
    log_in(page, person["email"].lower(), person["password"])
    assert admin_index(page) == DATA_VIEWER

    # One use only.
    page.goto(last)
    expect(page.get_by_text("The password reset link was invalid")).to_be_visible()
    page.context.close()


def test_person_resets_a_forgotten_password(
    browser, browser_context_args, person, base_url
):
    invited(person)
    page = browser.new_context(**browser_context_args).new_page()
    page.goto("/api/admin/login/")
    page.get_by_role("link", name="Forgotten your login credentials?").click()
    page.get_by_label("Email address").fill(person["email"])
    page.get_by_role("button", name="Reset my password").click()
    expect(page.get_by_role("heading", name="Password reset sent")).to_be_visible()

    resets = [m for m in sent_emails(person["email"]) if m["Subject"] == RESET_SUBJECT]
    assert len(resets) == 1
    assert "expires in 3 days" in resets[0].get_payload()
    new_password = Secret(uuid.uuid4().hex + "Bb2!")
    set_password(page, one_link(resets[0], base_url), new_password)
    log_in(page, person["email"].lower(), new_password)
    page.context.close()
