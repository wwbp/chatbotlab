# End-to-end journeys

What "the UX did not regress" means for the migration: four journeys a real
person takes, run in a real browser (Playwright, Chromium) against a whole
stack. The same tests run against the local stack, staging, production
(read-only) and, later, the Terraform stacks: only the URL and accounts change.

| # | File | Journey |
|---|------|---------|
| 1 | `test_1_participant_chat.py` | A participant opens a bot link and sends a message. The reply arrives as people see it: the typing indicator, then each chunk as its own bubble, not before the reading delay. A reload of the same link shows the conversation, so it was stored. |
| 2 | `test_2_staff_roles.py` | The superuser, a Config editor and a Data viewer sign in. Each one's admin front page (groups, models, the add/change/view links) must equal `expected/roles.json`, and the pages listed there must return 403. A Config editor gets a Save button on a bot. A Data viewer gets only Close. |
| 3 | `test_3_studies_export.py` | A Data viewer opens Studies, filters by condition and by date, and downloads a study's zip. The zip holds the four CSVs and their row counts match the page. Locally they must also equal `expected/local_study.json`. |
| 4 | `test_4_invite_and_reset.py` | The superuser invites a person as a Data viewer, then resends the email with "Send set-password email". The email says the link expires in 3 days. A resend makes the older link stop working. The link works once. The person signs in and sees what a Data viewer sees. Later they reset the password from "Forgotten your login credentials?". The account is deleted at the end. |

A change in the UX fails as a diff against `expected/*.json`. When the
change is intended, update the JSON in the same pull request.

## Settings (environment only)

| Variable | Meaning | Default |
|---|---|---|
| `E2E_BASE_URL` | The site, e.g. `https://dev.bot.wwbp.org` | `http://localhost:3000` |
| `E2E_SUPERUSER`, `E2E_SUPERUSER_PASSWORD` | A superuser | |
| `E2E_CONFIG_EDITOR`, `E2E_CONFIG_EDITOR_PASSWORD` | A user in the Config editor group only | |
| `E2E_DATA_VIEWER`, `E2E_DATA_VIEWER_PASSWORD` | A user in the Data viewer group only | |
| `E2E_BOT_NAME` | The bot journey 1 chats with | `E2E Bot` (seeded locally) |
| `E2E_STUDY` | The study journey 3 opens | `e2e-study` (seeded locally) |
| `E2E_MAIL_LOG_CMD` | A command that prints the console email backend's output | unset: the email-content steps skip |
| `E2E_READ_ONLY` | `1` skips every test that writes, sends email or downloads participant data | unset |

A step that needs an account you did not give is skipped, not failed. The
journeys never print a password. Put them in your shell from a password
manager, not in a file in the repository.

## Run locally

You need Docker, Node 18 or newer and Python 3.12 or newer.

```sh
python -m venv .venv && .venv/bin/pip install -r e2e/requirements.txt
.venv/bin/playwright install chromium

# Throwaway passwords. seed.py creates the accounts with them.
for r in SUPERUSER CONFIG_EDITOR DATA_VIEWER; do export E2E_${r}_PASSWORD=$(openssl rand -hex 16); done
export E2E_SUPERUSER=e2e-admin E2E_CONFIG_EDITOR=e2e-config E2E_DATA_VIEWER=e2e-viewer
export E2E_MAIL_LOG_CMD="docker logs chatbotlab-e2e-backend-1"

docker compose -f e2e/compose.yml up -d --build --wait    # backend, MySQL, Redis
(cd web && npm ci && VITE_PROXY_TARGET=http://localhost:8000 npx vite --port 3000) &
cd e2e && ../.venv/bin/pytest
```

`e2e/compose.yml` keeps MySQL and Redis on tmpfs. Each start is a fresh,
seeded database. The backend runs with `MOCK_LLM=true`, so a chat costs
nothing. To stop the stack, run `docker compose -f e2e/compose.yml down` in the same
shell (compose needs the password variables set).
The stack has no volumes. If you already have an image built from the same
`api/Pipfile.lock` (for example the dev stack's), you can skip the build:
`E2E_BACKEND_IMAGE=<image> docker compose -f e2e/compose.yml up -d --no-build --wait`.
The code is mounted, so the image only provides the dependencies.

When a run fails, it saves a Playwright trace to `e2e/test-results/`. To open it, run
`playwright show-trace <file>`.

## Run against staging (dev.bot.wwbp.org)

```sh
export E2E_BASE_URL=https://dev.bot.wwbp.org
export E2E_SUPERUSER=... E2E_SUPERUSER_PASSWORD=...           # staging test accounts
export E2E_CONFIG_EDITOR=... E2E_CONFIG_EDITOR_PASSWORD=...
export E2E_DATA_VIEWER=... E2E_DATA_VIEWER_PASSWORD=...
export E2E_BOT_NAME="<a staging bot>" E2E_STUDY="<a staging study>"
cd e2e && pytest
```

Cost: journey 1 sends one real chat turn per run. That is one LLM call and
one moderation call, a few cents. Nothing else calls an LLM.

Writes on staging: journey 1 adds one conversation, in study `e2e-journeys`.
Journey 4 adds and then deletes one user. Staging sends email through SES.
The invited person is a new `success+e2e-…@simulator.amazonses.com` address,
so SES accepts the email and delivers it to nobody. On staging, the only
email check is the admin's message "Sent set-password email to 1 user(s).".
The admin shows this message only when the backend sent the email without
an error. Staging gives no access to the email text, so the steps that
follow the link skip.

## Run against production (bot.wwbp.org), read-only

```sh
export E2E_BASE_URL=https://bot.wwbp.org E2E_READ_ONLY=1
export E2E_DATA_VIEWER=... E2E_DATA_VIEWER_PASSWORD=...    # the one test account, e.g. a Data viewer
export E2E_STUDY="<a study>"
cd e2e && pytest
```

In read-only mode these steps run: sign-in, the role's front page and its
403 pages, the bot form (opened, never saved), and the Studies page with
its filters. These steps are skipped: the chat (it would add a
conversation), the zip download (it would copy participant data to your
machine), and the invite and reset (they write and send email). Signing in
and every page you view still add rows to the access log, as for any
person.

## CI

The "E2E journeys" job in `.github/workflows/ci.yml` runs every journey
against `e2e/compose.yml` on each pull request. It is not a required check.
It does not run when the staging and production deploys call CI, so it
cannot block a deploy. It never runs against a deployed stack: those runs
are by hand, with the commands above.
