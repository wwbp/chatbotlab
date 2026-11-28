# Naming

The project has one name: **ChatbotLab**, written `chatbotlab` wherever an
identifier needs lower case (the repository `wwbp/chatbotlab`, the Django
project package `api/chatbotlab/`, the web package `chatbotlab-web`, the
Terraform prefix `var.project_name`, the `Project` tag).

`api/chatbot/tests/test_naming.py` fails on any old name (`humanlike`,
`human-like`, `generic_chatbot`) in a tracked file, except where its
allowlist says why. What stays, on purpose:

- **The Django app label `chatbot`** (`api/chatbot/`). It names every table
  holding study data (`chatbot_bot`, `chatbot_conversation`, ...).
- **The humanlike-delay feature**: `humanlike_delay` and its relatives are a
  bot setting, a database column, an API field and an admin label.
- **The research topic**: human-like interaction, in
  `docs/humanlike-interaction/` and in prose about it.
- **Live hand-built AWS resources** (below). They are replaced at the cutover,
  not renamed.

## Tags and billing

Every resource Terraform creates gets, through the providers' `default_tags`
(`infra/terraform/locals.tf`, checked by `tests/iam_scope.tftest.hcl`):

| Tag | Value |
|---|---|
| `Project` | `chatbotlab` (from `var.project_name`, the `TF_PROJECT_PREFIX` secret) |
| `Environment` | `production` or `test` |
| `ManagedBy` | `terraform` |

To see ChatbotLab's costs, an account administrator activates the tag once:
Billing and Cost Management, **Cost allocation tags**, select `Project` (and
`Environment`) under user-defined tags, **Activate**. A tag key is listed only
after a tagged resource exists, and costs are grouped only from activation
on (it can take 24 hours to show). Then, in **Cost Explorer**, group by
*Tag: Project* or filter on `Project = chatbotlab`; group by
*Tag: Environment* to split production from test.

The hand-built live resources carry no `Project` tag, so their costs show
as "No tag key" until they are retired.

## Old to new

The live deployment was built by hand before the Terraform. Its names stay
until the resource is retired; none of them is renamed. "Retired" is the
teardown after the cutover's bake period (milestone M7, see
[Data migration](deployment/data-migration.rst)).

Production (`bot.wwbp.org`) moves to the Terraform stack `chatbotlab-production-*`.
Staging (`dev.bot.wwbp.org`) has no permanent replacement: the test stack
`chatbotlab-test-*` is applied for a rehearsal and destroyed afterwards.

| Old (live) | What it is | Replaced by | Retired |
|---|---|---|---|
| EB application `humanlikebot` | backend application, both envs | EB application `chatbotlab-production` | M7 |
| EB env `humanlikebot-env` | production backend | EB env `chatbotlab-production-env` | M7 (scaled down at the cutover, not terminated before its database is safe) |
| EB env `humanlike-bot-development-env` | staging backend | `chatbotlab-test` stack, on demand | M7 |
| RDS `awseb-e-*` (production `...zyoehnxqhaxk`, plus the empty coupled `...lo9ffmjpviok`; staging `...o675ffvpjwoa`) | MySQL 8.0, **study data** | RDS `chatbotlab-production-database` (MySQL 8.4), data copied at the cutover | M7, after final snapshots |
| ElastiCache `humanlikebotcache-*` | production Redis | `chatbotlab-production-redis` | M7 |
| ElastiCache `humanlike-chatbot-dev-redis` | staging Redis | `chatbotlab-test-redis`, on demand | M7 |
| S3 `bot.wwbp.org` | production frontend build | `chatbotlab-production-frontend` | M7 |
| S3 `dev.bot.wwbp.org` | staging frontend build | `chatbotlab-test-frontend`, on demand | M7 |
| S3 `bot-avatar.wwbp.org` | production avatars and uploads | `chatbotlab-production-data` (objects copied, same keys) | M7 |
| S3 `dev.bot-avatar.wwbp.org` | staging avatars and uploads | `chatbotlab-test-data`, on demand | M7 |
| CloudFront `E2Q6P4TGU4GOC` | `bot.wwbp.org` distribution | the `chatbotlab-production` distribution; DNS switches at the cutover | M7 |
| CloudFront `E2XKRGQ6R0OG6W` | `dev.bot.wwbp.org` distribution | the `chatbotlab-test` distribution, on demand | M7 |
| IAM user `humanlike-chatbot-bedrock-svc` | static keys both envs use for Bedrock, S3, SES | the stack's instance role (no keys) | M7, after the envs are terminated |
| IAM user `chatbot-bedrock-service` | unused second Bedrock user | nothing | M7 |
| June 2026 leftover stack `humanlike-chatbot-production*` (EB application with no env, roles, parameter group, empty buckets) | partial unused Terraform stack | nothing | M7 (its empty buckets' names do not clash with `chatbotlab-*`) |
| Terraform state bucket `humanlike-chatbot-tfstate-ef0f21a8` | the June stack's state | `chatbotlab-tfstate-<account id>` | M7, with the June stack |
| GitHub secret `TF_PROJECT_PREFIX` | Terraform prefix | value `chatbotlab` | when the owner sets it |

The Terraform apply roles are explicitly denied the live application,
environments, databases, buckets and distributions
(`infra/terraform/bootstrap/iam/*-guardrails.json` and the boundaries), and
are allowed only `chatbotlab-<environment>-*` names, so a `chatbotlab` stack
cannot touch them before they are retired.

In the code, `generic_chatbot` (Django project package) became `chatbotlab`,
the web package became `chatbotlab-web`, and the workflow display names say
ChatbotLab. The required CI checks (Backend lint, Backend test, Frontend
lint, Frontend test, Terraform test) kept their names.
