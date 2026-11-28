"""Shared setup for the journeys. Every URL and credential comes from the
environment (README.md lists them); nothing secret is printed."""

import email
import os
import shlex
import subprocess

import pytest
from playwright.sync_api import expect

pytest_plugins = ["pytester"]

READ_ONLY = os.getenv("E2E_READ_ONLY") == "1"

# role -> env var prefix. The local stack's seed.py creates all three.
ROLES = {
    "superuser": "E2E_SUPERUSER",
    "config_editor": "E2E_CONFIG_EDITOR",
    "data_viewer": "E2E_DATA_VIEWER",
}


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "not_read_only: writes, sends email or downloads participant data; "
        "skipped with E2E_READ_ONLY=1",
    )


def pytest_collection_modifyitems(config, items):
    if not READ_ONLY:
        return
    skip = pytest.mark.skip(reason="E2E_READ_ONLY=1")
    for item in items:
        if "not_read_only" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def base_url():
    return os.getenv("E2E_BASE_URL", "http://localhost:3000").rstrip("/")


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args, base_url):
    return {**browser_context_args, "base_url": base_url, "accept_downloads": True}


def credentials(role):
    prefix = ROLES[role]
    username, password = os.getenv(prefix), os.getenv(f"{prefix}_PASSWORD")
    if not (username and password):
        pytest.skip(f"{prefix} / {prefix}_PASSWORD not set")
    return username, password


def log_in(page, username, password):
    """The admin login form, as a person uses it."""
    page.goto("/api/admin/login/")
    page.get_by_label("Username").fill(username)
    page.get_by_label("Password").fill(password)
    page.get_by_role("button", name="Log in").click()
    expect(page.get_by_role("button", name="Log out")).to_be_visible()


# The admin front page as {group: {model: "add change" | "change" | "view"}}.
_INDEX_JS = """() => Object.fromEntries(
  [...document.querySelectorAll('#content-main .module')].map(module => [
    module.querySelector('caption').innerText.trim(),
    Object.fromEntries([...module.querySelectorAll('tr[class^="model-"]')].map(row => [
      row.querySelector('th').innerText.trim(),
      [...row.querySelectorAll('td a')].map(a => a.className.replace('link', '')).join(' '),
    ])),
  ]))"""


def admin_index(page):
    """The admin front page as {group: {model: "add change" | "change" | "view"}}."""
    page.goto("/api/admin/")
    return page.evaluate(_INDEX_JS)


@pytest.fixture(scope="session")
def _sessions():
    return {}


@pytest.fixture
def staff_page(browser, browser_context_args, _sessions):
    """staff_page(role) -> a page signed in as that role.

    Each role signs in through the form once per run and the session is
    reused: the login page allows 10 attempts per username per 15 minutes.
    """
    contexts = []

    def open_as(role):
        username, password = credentials(role)
        context = browser.new_context(
            **browser_context_args, storage_state=_sessions.get(role)
        )
        contexts.append(context)
        page = context.new_page()
        if role not in _sessions:
            log_in(page, username, password)
            _sessions[role] = context.storage_state()
        return page

    yield open_as
    for context in contexts:
        context.close()


def sent_emails(to):
    """Emails to `to` in the app's email log, oldest first, or skip.

    E2E_MAIL_LOG_CMD prints what the console email backend wrote (locally:
    the backend container's log). Where there is none (a deployed stack
    sending through SES) the steps that need the email's content skip.
    """
    cmd = os.getenv("E2E_MAIL_LOG_CMD")
    if not cmd:
        pytest.skip("E2E_MAIL_LOG_CMD not set: email content not readable here")
    out = subprocess.run(
        shlex.split(cmd), capture_output=True, text=True, check=True
    ).stdout
    # The console backend writes headers from Content-Type on, then the body,
    # then a line of 79 dashes; server log lines can come in between.
    messages = [
        email.message_from_string(chunk[start:])
        for chunk in out.split("-" * 79)
        if (start := chunk.find("Content-Type:")) >= 0
    ]
    return [m for m in messages if m["To"] == to]
