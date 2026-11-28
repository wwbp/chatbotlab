"""The harness's own safety rules, checked by running pytest on small inner
test files with this directory's conftest.py (pytester). No site is
contacted: the inner tests either skip, use a fake page, or fetch from a
reserved .invalid host."""

import os
import sys
from pathlib import Path

import pytest

CONFTEST = (Path(__file__).parent / "conftest.py").read_text()
SENTINEL = "sentinel-pw-0451"
# pytester moves HOME, where Playwright looks for its browsers by default.
BROWSERS = os.getenv("PLAYWRIGHT_BROWSERS_PATH") or str(
    Path.home()
    / ("Library/Caches" if sys.platform == "darwin" else ".cache")
    / "ms-playwright"
)

INNER = """
import pytest

@pytest.mark.writes
def test_writes():
    pass

def test_reads():
    pass
"""


@pytest.fixture
def inner(pytester, monkeypatch):
    pytester.makeconftest(CONFTEST)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", BROWSERS)
    for name in ("E2E_BASE_URL", "E2E_READ_ONLY", "E2E_MAIL_LOG_CMD"):
        monkeypatch.delenv(name, raising=False)
    return pytester


@pytest.mark.parametrize("flag", [None, "0"])
def test_production_is_read_only_whatever_the_flag(inner, monkeypatch, flag):
    monkeypatch.setenv("E2E_BASE_URL", "https://bot.wwbp.org")
    if flag is not None:
        monkeypatch.setenv("E2E_READ_ONLY", flag)
    inner.makepyfile(INNER)
    result = inner.runpytest_subprocess(
        "--e2e-expect=prod", "-rs", "-p", "no:cacheprovider"
    )
    result.assert_outcomes(passed=1, skipped=1)
    result.stdout.fnmatch_lines(["*SKIPPED*read-only*"])


@pytest.mark.parametrize("flag", ["true", "yes", "2"])
def test_an_unknown_read_only_value_is_an_error(inner, monkeypatch, flag):
    monkeypatch.setenv("E2E_READ_ONLY", flag)
    inner.makepyfile(INNER)
    result = inner.runpytest_subprocess("-p", "no:cacheprovider")
    assert result.ret != 0
    output = result.stderr.str() + result.stdout.str()
    assert "E2E_READ_ONLY" in output
    assert "passed" not in output


def test_localhost_writes(inner):
    inner.makepyfile(INNER)
    inner.runpytest_subprocess("-p", "no:cacheprovider").assert_outcomes(passed=2)


def test_read_only_blocks_any_non_get_request(inner, monkeypatch):
    """Even from a test someone forgot to mark `writes`."""
    monkeypatch.setenv("E2E_BASE_URL", "https://e2e-site.invalid")
    inner.makepyfile(
        """
        def test_unmarked(page):
            failures = []
            page.on("requestfailed", lambda r: failures.append(r.failure))
            page.goto("about:blank")
            page.evaluate("fetch('https://e2e-site.invalid/x', {method: 'POST'}).catch(() => 0)")
            page.wait_for_timeout(500)
            assert failures == ["net::ERR_ACCESS_DENIED"], failures
        """
    )
    inner.runpytest_subprocess(
        "--e2e-expect=prod", "-p", "no:cacheprovider"
    ).assert_outcomes(passed=1)


@pytest.mark.parametrize("locals_flag", [[], ["-l"]])
def test_a_failed_sign_in_never_shows_the_password(inner, monkeypatch, locals_flag):
    monkeypatch.setenv("E2E_SUPERUSER", "someone")
    monkeypatch.setenv("E2E_SUPERUSER_PASSWORD", SENTINEL)
    inner.makepyfile(
        """
        from conftest import credentials, log_in

        class Field:
            def fill(self, value):
                raise RuntimeError("the form went away")

        class Page:
            def goto(self, url):
                pass
            def get_by_label(self, label):
                return Field()

        def test_sign_in():
            username, password = credentials("superuser")
            log_in(Page(), username, password)
        """
    )
    result = inner.runpytest_subprocess(
        "--tb=long", *locals_flag, "-p", "no:cacheprovider"
    )
    result.assert_outcomes(failed=1)
    assert SENTINEL not in result.stdout.str() + result.stderr.str()


def test_an_unexpected_skip_fails_the_run(inner):
    inner.makepyfile(
        """
        import pytest
        def test_quietly_skipped():
            pytest.skip("no bot to open")
        """
    )
    inner.runpytest_subprocess("-p", "no:cacheprovider").assert_outcomes(failed=1)


def test_an_expected_skip_is_allowed(inner):
    inner.makepyfile(
        """
        from conftest import sent_emails
        def test_needs_mail():
            sent_emails("a@example.com")
        """
    )
    inner.runpytest_subprocess(
        "--e2e-expect=staging", "-p", "no:cacheprovider"
    ).assert_outcomes(skipped=1)
