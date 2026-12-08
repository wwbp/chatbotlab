"""Shared setup for the journeys. Every URL and credential comes from the
environment (README.md lists them); nothing secret is printed."""

import email
import os
import re
import shlex
import subprocess
from urllib.parse import urlparse

import pytest
from playwright.sync_api import expect

pytest_plugins = ["pytester"]  # test_0_harness.py

BASE_URL = os.getenv("E2E_BASE_URL", "http://localhost:3000").rstrip("/")
# Only these may be written to. Any other host (production, a new stack) is
# read-only whatever E2E_READ_ONLY says.
WRITABLE_HOSTS = {"localhost", "127.0.0.1", "dev.bot.wwbp.org"}
# Read-only mode lets these non-GET requests through: signing in and out.
SIGN_IN = {"/api/admin/login/", "/api/admin/logout/"}

# --e2e-expect: the kinds of skip a run may have. Any other skip fails it.
ALLOWED_SKIPS = {
    "local": set(),
    "staging": {"mail"},
    "prod": {"read-only", "account", "mail"},
}

# role -> env var prefix. The local stack's seed.py creates all three.
ROLES = {
    "superuser": "E2E_SUPERUSER",
    "config_editor": "E2E_CONFIG_EDITOR",
    "data_viewer": "E2E_DATA_VIEWER",
}


class Secret(str):
    """A password: Playwright types it, tracebacks and -l show '***'."""

    def __repr__(self):
        return "'***'"


def skip(kind, reason):
    """Skip, tagged with a kind --e2e-expect can allow."""
    pytest.skip(f"[{kind}] {reason}")


# A scheme, a host and maybe a port; nothing a browser and urlparse could
# read differently (userinfo, a backslash) and no path, query or fragment.
PLAIN_URL = re.compile(r"https?://[A-Za-z0-9.-]+(:\d+)?/?")


def read_only():
    if not PLAIN_URL.fullmatch(BASE_URL):
        raise pytest.UsageError(
            f"E2E_BASE_URL must be scheme://host[:port], not {BASE_URL!r}"
        )
    flag = os.getenv("E2E_READ_ONLY", "")
    if flag not in ("", "0", "1"):
        raise pytest.UsageError(f"E2E_READ_ONLY must be unset, 0 or 1, not {flag!r}")
    return flag == "1" or urlparse(BASE_URL).hostname not in WRITABLE_HOSTS


def pytest_addoption(parser):
    parser.addoption(
        "--e2e-expect",
        choices=sorted(ALLOWED_SKIPS),
        default="local",
        help="where this run is, which decides the skips allowed (default: local)",
    )


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "writes: writes, sends email or downloads participant data; "
        "skipped on a read-only run",
    )
    config.e2e_read_only = read_only()


def pytest_collection_modifyitems(config, items):
    if not config.e2e_read_only:
        return
    skip_mark = pytest.mark.skip(reason=f"[read-only] {urlparse(BASE_URL).hostname}")
    for item in items:
        if "writes" in item.keywords:
            item.add_marker(skip_mark)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    report = (yield).get_result()
    if report.when == "call" and report.passed:
        item.config.e2e_passed = True
    if not (report.skipped and isinstance(report.longrepr, tuple)):
        return
    reason = report.longrepr[2]
    kind = re.search(r"\[([\w-]+)\]", reason)
    expect_ = item.config.getoption("e2e_expect")
    if not kind or kind.group(1) not in ALLOWED_SKIPS[expect_]:
        report.outcome = "failed"
        report.longrepr = f"unexpected skip for --e2e-expect={expect_}: {reason}"


def pytest_sessionfinish(session, exitstatus):
    """A run that tested nothing (e.g. every account missing) fails."""
    if exitstatus == 0 and not getattr(session.config, "e2e_passed", False):
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        reporter.write_line("no journey passed: this run tested nothing", red=True)
        session.exitstatus = 1


def guard(context):
    """Read-only: abort every request that could change something."""

    def handle(route):
        request = route.request
        if request.method in ("GET", "HEAD") or urlparse(request.url).path in SIGN_IN:
            route.continue_()
        else:
            route.abort("accessdenied")

    context.route("**/*", handle)


@pytest.fixture(scope="session")
def base_url():
    return BASE_URL


@pytest.fixture(scope="session")
def browser(browser, pytestconfig):
    """Read-only: every context and page made from the browser is guarded
    (pytest-playwright's own `context` and `page` are made this way too)."""
    if pytestconfig.e2e_read_only:
        new_context, new_page = browser.new_context, browser.new_page

        def guarded_context(*args, **kwargs):
            context = new_context(*args, **kwargs)
            guard(context)
            return context

        def guarded_page(*args, **kwargs):
            # new_page makes its own context; guard it before any navigation.
            page = new_page(*args, **kwargs)
            guard(page.context)
            return page

        browser.new_context, browser.new_page = guarded_context, guarded_page
    return browser


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args, base_url):
    return {**browser_context_args, "base_url": base_url, "accept_downloads": True}


def credentials(role):
    prefix = ROLES[role]
    username, password = os.getenv(prefix), os.getenv(f"{prefix}_PASSWORD")
    if not (username and password):
        skip("account", f"{prefix} / {prefix}_PASSWORD not set")
    return username, Secret(password)


def fill_secret(locator, secret):
    """locator.fill(secret), with the secret cut out of any error: Playwright's
    call log quotes the value ('- fill("...")')."""
    try:
        locator.fill(secret)
        return
    except Exception as error:  # noqa: BLE001 - any error may quote the value
        # Kept out of the raise below so no frame or chain holds `error`.
        message = f"{type(error).__name__}: {error}".replace(secret, "***")
    raise RuntimeError(message)


def log_in(page, username, password):
    """The admin login form, as a person uses it."""
    page.goto("/api/admin/login/")
    page.get_by_label("Username").fill(username)
    fill_secret(page.get_by_label("Password"), password)
    page.get_by_role("button", name="Log in").click()
    expect(page.get_by_role("button", name="Log out")).to_be_visible()


# The admin front page as {group: {model: "add change" | "change" | "view"}}.
# textContent, not innerText: innerText returns the text as the stylesheet
# shows it (group headings are uppercased by custom_admin.css), so the result
# would depend on whether the CSS loaded.
_INDEX_JS = """() => Object.fromEntries(
  [...document.querySelectorAll('#content-main .module')].map(module => [
    module.querySelector('caption').textContent.trim(),
    Object.fromEntries([...module.querySelectorAll('tr[class^="model-"]')].map(row => [
      row.querySelector('th').textContent.trim(),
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
        skip("mail", "E2E_MAIL_LOG_CMD not set: email content not readable here")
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
