"""
The project has one name: ChatbotLab (chatbotlab in identifiers). The old
names, humanlike / human-like / generic_chatbot (and variants), may appear only where the
ALLOWLIST below says why. See docs/naming.md.

Scans every tracked text file (git ls-files); skipped when there is no git
checkout, e.g. inside the dev container, which mounts api/ only.
"""

import fnmatch
import re
import subprocess
from pathlib import Path

import pytest

OLD_NAME = re.compile(r"humanlike|human[- ]like|generic[-_ ]?chatbot", re.IGNORECASE)

# The humanlike-delay feature keeps its name: it is a bot setting, a database
# column (chatbot_bot.humanlike_delay), an API field and an admin label.
FEATURE = [
    r"humanlike_delay(?:_config)?",
    r"use_humanlike_delay",
    r"useHumanlikeDelay",
    r"humanlike[ -]delays?",  # prose and the admin label
    r"0013_bot_humanlike_delay_control_humanlike_delay",  # migration names
    r"0015_add_humanlike_delay_config",
]
# Names of LIVE hand-built AWS resources (docs/naming.md). They are replaced
# at the cutover, not renamed.
LIVE_EB = [r"humanlikebot", r"humanlikebot-env", r"humanlike-bot-development-env"]
LIVE = [
    *LIVE_EB,
    r"humanlikebotcache-(?:\*|\w+)",
    r"humanlike-chatbot-dev-redis",
    r"humanlike-chatbot-bedrock-svc",
    r"humanlike-chatbot-production\*?",
    r"humanlike-chatbot-tfstate-ef0f21a8",
]

# (path glob, exact old-name tokens allowed there, why). Each token must stand
# alone: not inside a longer word or hyphenated name.
ALLOWLIST = [
    ("*", FEATURE, "feature identifier"),
    # Model help_text, frozen in migrations: rewording it would add a migration.
    ("*", [r"human-like (?:chunks|typing delays)"], "help_text"),
    ("*", [r"(?:docs/)?humanlike-interaction/(?:index)?"], "link to the research docs"),
    (
        "docs/humanlike-interaction/*",
        [
            r"Human-Like Interaction",
            r"human-like conversational",
            r"human-likeness",
            r"humanlike timing",
        ],
        "research docs",
    ),
    (
        "README.md",
        [r"Human-like touches", r"Human-Like Chatbot Interaction"],
        "research prose, paper title",
    ),
    ("docs/index.rst", [r"Human-like interaction"], "research prose"),
    (
        "docs/naming.md",
        [
            *LIVE,
            r"`humanlike`",
            r"`human-like`",
            r"`generic_chatbot`",
            r"human-like interaction",
        ],
        "old -> new map",
    ),
    ("docs/deployment/data-migration.rst", LIVE, "cutover and teardown runbook"),
    ("infra/terraform/README.md", LIVE_EB, "what Terraform does not manage"),
    (".github/workflows/deploy-infrastructure.yml", LIVE_EB, "same, in the header"),
    ("infra/terraform/bootstrap/iam/*.json", LIVE_EB, "guardrail Deny lists"),
    (
        "infra/terraform/tests/boundary-baseline/*.json",
        LIVE_EB,
        "the same Deny lists, as live on 2026-12-10",
    ),
    ("infra/terraform/tests/check_workflows.py", LIVE_EB, "tests those Denies"),
    ("api/chatbot/tests/test_naming.py", [r".*"], "this test names them on purpose"),
]
# A display name never keeps an old name, whatever the file.
DISPLAY_NAME = re.compile(r"\s*-?\s*name:")


def tracked_lines():
    try:
        root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=Path(__file__).parent,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    # -I skips binary files; exit status 1 means no match.
    grep = subprocess.run(
        ["git", "grep", "-n", "-I", "-i", "-E", OLD_NAME.pattern],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert grep.returncode in (0, 1), grep.stderr
    for line in grep.stdout.splitlines():
        path, lineno, text = line.split(":", 2)
        yield path, lineno, text


def offends(path, text):
    """The line with its allowed old names cut out, if an old name remains."""
    if not (path.startswith(".github/workflows/") and DISPLAY_NAME.match(text)):
        for glob, tokens, _ in ALLOWLIST:
            if fnmatch.fnmatch(path, glob):
                token = "|".join(tokens)
                text = re.sub(
                    rf"(?<![\w-])(?:{token})(?![\w-])", "", text, flags=re.IGNORECASE
                )
    return text if OLD_NAME.search(text) else None


def offenders():
    found = []
    for path, lineno, text in tracked_lines():
        rest = offends(path, text)
        if rest is not None:
            found.append(f"{path}:{lineno}: {rest.strip()[:120]}")
    return found


def test_only_allowlisted_old_names_remain():
    found = offenders()
    assert not found, (
        f"{len(found)} old-name occurrences outside the allowlist:\n" + "\n".join(found)
    )


@pytest.mark.parametrize(
    ("path", "line"),
    [
        # Feature tokens only as whole tokens, not inside a longer name.
        ("api/chatbot/models.py", "humanlike_delay_generic_chatbot = True"),
        ("api/chatbot/models.py", "HUMANLIKEBOT_HUMANLIKE_DELAY = 1"),
        ("api/chatbot/models.py", "class HumanlikeDelayBot:"),
        # Live names only as the exact names, and only where they are listed.
        ("infra/terraform/README.md", "The prefix is `humanlike-chatbot-production`."),
        ("docs/deployment/data-migration.rst", "--application-name humanlikebot-v2"),
        # Never on a workflow's or job's display name.
        (".github/workflows/deploy-infrastructure.yml", "name: Deploy humanlikebot"),
        (".github/workflows/ci.yml", '    name: "Generic Chatbot"'),
        # Variants, and lock files.
        ("README.md", "Run the generic-chatbot server."),
        ("README.md", "A human like chatbot."),
        ("web/package-lock.json", '  "name": "humanlike-chatbot-web",'),
        # The map and the research docs are not blanket exceptions.
        ("docs/naming.md", "Set DJANGO_SETTINGS_MODULE=generic_chatbot.settings."),
        ("docs/humanlike-interaction/index.rst", "Run generic_chatbot.asgi."),
    ],
)
def test_flags(path, line):
    assert offends(path, line) is not None


@pytest.mark.parametrize(
    ("path", "line"),
    [
        ("web/src/components/Conversation.js", "const delay = bot.useHumanlikeDelay;"),
        ("api/chatbot/models.py", "    humanlike_delay_config = models.JSONField("),
        ("api/chatbot/services/bots.py", "if self.bot_config.use_humanlike_delay:"),
        ("api/chatbot/admin.py", '"Humanlike Delay Configuration",'),
        ("docs/deployment/data-migration.rst", "--environment-name humanlikebot-env"),
        (
            "infra/terraform/bootstrap/iam/boundary-test.json",
            '"arn:aws:s3:::elasticbeanstalk-*/humanlikebot/*",',
        ),
        ("docs/index.rst", "   humanlike-interaction/index"),
    ],
)
def test_allows(path, line):
    assert offends(path, line) is None
