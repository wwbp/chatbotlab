"""
The project has one name: ChatbotLab (chatbotlab in identifiers). The old
names, humanlike / human-like / generic_chatbot, may appear only where the
ALLOWLIST below says why. See docs/naming.md.

Scans every tracked text file (git ls-files); skipped when there is no git
checkout, e.g. inside the dev container, which mounts api/ only.
"""

import fnmatch
import re
import subprocess
from pathlib import Path

import pytest

OLD_NAME = re.compile(r"humanlike|human-like|generic_chatbot", re.IGNORECASE)

# Lock files only repeat package names; their own names are checked elsewhere.
SKIP = ["*.lock", "*package-lock.json"]

# (path glob, pattern, why). A match of the pattern on a line of a matching
# file is cut out before the line is checked for an old name.
ALLOWLIST = [
    # The humanlike-delay feature keeps its name: it is a bot setting, a
    # database column (chatbot_bot.humanlike_delay), an API field and an admin
    # label. Covers humanlike_delay, use_humanlike_delay, useHumanlikeDelay,
    # humanlike_delay_config, migration names and "humanlike delay(s)" prose.
    ("*", r"\w*humanlike[_ ]?delays?\w*", "feature identifier"),
    # Model help_text (also frozen in migrations): rewording it would add a migration.
    ("*", r"human-like (chunks|typing delays)", "help_text in models and migrations"),
    # The research docs on human-like interaction, and links to them.
    ("docs/humanlike-interaction/*", r".*", "research docs"),
    ("*", r"humanlike-interaction/", "link to the research docs"),
    # This test, and the old -> new map, name the old names on purpose.
    ("api/chatbot/tests/test_naming.py", r".*", "this test"),
    ("docs/naming.md", r".*", "old -> new map"),
    # Research prose about the feature, and the paper's title.
    (
        "README.md",
        r"Human-like touches|Human-Like Chatbot Interaction",
        "research prose, paper title",
    ),
    ("docs/index.rst", r"Human-like interaction", "research prose"),
    # Names of LIVE hand-built AWS resources. They are replaced at the cutover,
    # not renamed, so they appear only where they are inventoried, torn down,
    # or denied to the Terraform roles.
    *(
        (
            path,
            r"humanlikebot[\w*/-]*|humanlike-bot-development-env|humanlike-chatbot-[\w*-]+",
            "live resource",
        )
        for path in (
            "docs/deployment/data-migration.rst",  # cutover and teardown runbook
            "infra/terraform/README.md",  # what Terraform does not manage
            ".github/workflows/deploy-infrastructure.yml",  # same, in the header
            "infra/terraform/bootstrap/iam/*.json",  # guardrail Deny lists
            "infra/terraform/tests/check_workflows.py",  # tests those Denies
        )
    ),
]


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
        ["git", "grep", "-n", "-I", "-i", "-E", OLD_NAME.pattern, "--", "."]
        + [f":(exclude,glob)**/{glob}" for glob in SKIP],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert grep.returncode in (0, 1), grep.stderr
    for line in grep.stdout.splitlines():
        path, lineno, text = line.split(":", 2)
        yield path, lineno, text


def offenders():
    found = []
    for path, lineno, text in tracked_lines():
        for glob, pattern, _ in ALLOWLIST:
            if fnmatch.fnmatch(path, glob):
                text = re.sub(pattern, "", text, flags=re.IGNORECASE)
        if OLD_NAME.search(text):
            found.append(f"{path}:{lineno}: {text.strip()[:120]}")
    return found


def test_only_allowlisted_old_names_remain():
    found = offenders()
    assert not found, (
        f"{len(found)} old-name occurrences outside the allowlist:\n" + "\n".join(found)
    )
