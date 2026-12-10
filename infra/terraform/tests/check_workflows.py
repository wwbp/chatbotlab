#!/usr/bin/env python3
"""Guard checks on the infrastructure workflows, as plain text.

Run by the "Terraform test" CI job: python3 infra/terraform/tests/check_workflows.py
Standard library only. Each check exists because the hazard it names was once
in the workflow; a later edit must not bring it back.
"""

import json
import re
import sys
from fnmatch import fnmatchcase
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"
failures = []


def check(ok, message):
    if not ok:
        failures.append(message)


# A terraform subcommand, allowing global options in between
# (`terraform -chdir=infra/terraform apply`), but not a name such as
# `<prefix>-terraform-apply-production`.
TF = r"(?<![\w-])terraform\s[^\n|;&]*?\b"


def uncommented(path):
    """File text without comment-only lines, so prose may name a hazard."""
    lines = path.read_text().splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def block(text, header):
    """The line matching `header` plus every following line indented deeper
    (blank lines included): a YAML step or job, or a shell if/case body."""
    match = re.search(rf"^( *)(?:- )?{header}.*$", text, re.M)
    if not match:
        return ""
    indent = len(match.group(1))
    lines = [match.group(0)]
    for line in text[match.end() + 1 :].splitlines():
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        lines.append(line)
    return "\n".join(lines) + "\n"


deploy = uncommented(WORKFLOWS / "deploy-infrastructure.yml")

# A failed or repeated apply must leave every resource in place. The workflow
# used to run `terraform destroy` on any failure, and to delete the database
# with no snapshot when it judged the state "orphaned".
for pattern in (
    TF + r"destroy\b",
    TF + r"state\s+rm\b",
    TF + r"import\b",
    TF + r"apply\b[^\n]*-destroy",
    r"\baws\s+\S+\s+(delete|terminate|remove)-",
    r"\baws\s+s3\s+(rm|rb)\b",
):
    found = re.search(pattern, deploy)
    check(
        not found,
        f"deploy-infrastructure.yml must never destroy or delete: found "
        f"'{found.group(0) if found else ''}'",
    )

# --- State: one per environment, locked, in one predictably named bucket ----

TERRAFORM = ROOT / "infra" / "terraform"
destroy = uncommented(WORKFLOWS / "destroy-infrastructure.yml")
infra_workflows = {"deploy-infrastructure.yml": deploy, "destroy-infrastructure.yml": destroy}
all_workflows = {p.name: uncommented(p) for p in sorted(WORKFLOWS.glob("*.yml"))}

for name, text in infra_workflows.items():
    # The environment comes from the person who started the run. A literal
    # here once made every run build "production", whatever was intended.
    values = re.findall(r"TF_VAR_environment:\s*(.+)", text)
    check(values, f"{name}: TF_VAR_environment is not set")
    for value in values:
        check(
            value.strip() == "${{ inputs.environment }}",
            f"{name}: TF_VAR_environment must come from inputs.environment, got '{value.strip()}'",
        )
    check(
        re.search(r"\n      environment:\n(?:        .*\n)*?        required: true", text),
        f"{name}: needs a required 'environment' input",
    )
    check(
        not re.search(r"\n      environment:\n(?:        .*\n)*?        default:", text),
        f"{name}: the 'environment' input must have no default",
    )
    # Two environments in one state file would make each apply delete the other.
    keys = re.findall(r'backend-config="key=([^"]*)"', text)
    check(keys, f"{name}: no state key passed to terraform init")
    for key in keys:
        check(
            "ENVIRONMENT" in key.upper(),
            f"{name}: state key '{key}' does not contain the environment",
        )
    # One naming scheme for the state bucket, so every tool finds the same one.
    for bucket in re.findall(r'BUCKET="([^"]*tfstate[^"]*)"', text):
        check(
            bucket == "${TF_PROJECT_PREFIX}-tfstate-${ACCOUNT_ID}",
            f"{name}: state bucket must be <prefix>-tfstate-<account>, got '{bucket}'",
        )

# Emptying buckets by project prefix alone would empty the other environment's.
check(
    "starts_with(Name, '${PREFIX}-${ENVIRONMENT}-')" in destroy,
    "destroy-infrastructure.yml: bucket emptying must be limited to <prefix>-<environment>-",
)
check(
    not re.search(r"-(production|staging|test)-", destroy),
    "destroy-infrastructure.yml: resource names must not hardcode an environment",
)

main_tf = uncommented(TERRAFORM / "main.tf")
bootstrap_tf = uncommented(TERRAFORM / "bootstrap" / "main.tf")
setup_sh = uncommented(TERRAFORM / "setup.sh")

# Locking lives in the backend block, so every `terraform init` gets it and no
# caller can forget the flag.
check(
    re.search(r'backend "s3" \{[^}]*use_lockfile\s*=\s*true', main_tf),
    "main.tf: the s3 backend must set use_lockfile = true",
)
for name, text in {**all_workflows, "setup.sh": setup_sh}.items():
    check("use_lockfile=false" not in text, f"{name}: must not switch the state lock off")
    check("-lock=false" not in text, f"{name}: must not run terraform without the state lock")

# use_lockfile needs Terraform 1.11. Every place that pins a version must agree.
pins = {
    name: re.findall(r"terraform_version:\s*'([^']+)'", text)
    for name, text in all_workflows.items()
}
flat = {pin for found in pins.values() for pin in found}
check(len(flat) == 1, f"workflows pin different Terraform versions: {sorted(flat)}")
for pin in flat:
    minor = tuple(int(n) for n in re.findall(r"\d+", pin)[:2])
    check(minor >= (1, 11), f"Terraform pin '{pin}' is older than 1.11 (no S3 state lock)")
for name, text in {"main.tf": main_tf, "bootstrap/main.tf": bootstrap_tf}.items():
    check(
        re.search(r'required_version\s*=\s*">= 1\.1[1-9]', text),
        f"{name}: required_version must be at least 1.11",
    )

check(
    "random_id" not in bootstrap_tf and "account_id}" in bootstrap_tf,
    "bootstrap/main.tf: state bucket must be <prefix>-tfstate-<account>, not a random suffix",
)
check(
    re.search(r'backend-config="key=[^"]*ENVIRONMENT[^"]*"', setup_sh),
    "setup.sh: state key must contain the environment",
)
for path in (TERRAFORM / "setup.sh", TERRAFORM / "README.md", TERRAFORM / "bootstrap" / "main.tf", TERRAFORM / "main.tf"):
    check(
        "dynamodb" not in path.read_text().lower() and "lock table" not in path.read_text().lower(),
        f"{path.name}: mentions a DynamoDB lock table that nothing creates",
    )


# --- No application secret value passes through Terraform -------------------
# They live in Secrets Manager (secrets.tf, rds.tf). An undeclared TF_VAR_ is
# silently ignored, so a stale one would go unnoticed while still handing the
# value to every step of the job.
for name, text in all_workflows.items():
    for var in ("db_password", "django_secret_key", "openai_api_key", "anthropic_api_key", "survey_ingest_token"):
        check(f"TF_VAR_{var}" not in text, f"{name}: TF_VAR_{var} passes a secret value to Terraform; it lives in Secrets Manager")
    for secret in ("DB_PASSWORD", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "SURVEY_INGEST_TOKEN"):
        check(f"secrets.{secret}" not in text, f"{name}: reads secrets.{secret}; the value lives in Secrets Manager")


# --- Deploy secrets: only the chosen environment's, only when asked ----------

staging_yml = all_workflows["staging.yml"]
production_yml = all_workflows["production.yml"]


def aws_secrets(text):
    return set(re.findall(r"secrets\.(AWS_\w+)", text))


# The staging and production deploy workflows must not read one secret in
# common, or writing it for one environment repoints the other. production.yml
# may fall back to a shared name (`secrets.AWS_PROD_X || secrets.AWS_X`) only
# after its own name, so deployments set up before the split keep working.
check(
    not any("PROD" in name for name in aws_secrets(staging_yml)),
    "staging.yml reads a production secret",
)
# Only these three may fall back, each to its own old shared name. Any other
# fallback (e.g. the production EB environment or bucket to staging's) would
# deploy production onto the staging stack whenever the PROD secret is unset.
ALLOWED_FALLBACKS = {
    (f"AWS_PROD_{x}", f"AWS_{x}") for x in ("ACCOUNT_ID", "ROLE_NAME", "BACKEND_APPLICATION_NAME")
}
fallbacks = set()
for name, text in all_workflows.items():
    for m in re.finditer(r"\|\|\s*secrets\.(\w+)", text):
        before = re.search(r"secrets\.(\w+)\s*$", text[: m.start()])
        pair = (before.group(1) if before else "<not a secret>", m.group(1))
        check(
            name == "production.yml" and pair in ALLOWED_FALLBACKS,
            f"{name}: secret fallback '{pair[0]} || {pair[1]}' is not allowed; only "
            f"production.yml may use secrets.AWS_PROD_X || secrets.AWS_X for "
            f"X in ACCOUNT_ID, ROLE_NAME, BACKEND_APPLICATION_NAME",
        )
        fallbacks.add(pair)
without_fallbacks = production_yml
for prod, old in ALLOWED_FALLBACKS:
    without_fallbacks = re.sub(rf"(secrets\.{prod})\s*\|\|\s*secrets\.{old}\b", r"\1", without_fallbacks)
shared = {name for name in aws_secrets(without_fallbacks) if "PROD" not in name}
check(not shared, f"production.yml reads secrets that staging.yml owns: {sorted(shared)}")
# The EB CLI calls elasticbeanstalk:CreateStorageLocation (resource "*"), which
# the stack's permissions boundary does not allow: the first workflow deploy to
# the Terraform-built stack failed on it (run 48345918835). production.yml
# deploys with plain AWS CLI calls on the stack's own application instead.
check(
    "awsebcli" not in production_yml and "eb deploy" not in production_yml,
    "production.yml must not use the EB CLI (it needs elasticbeanstalk:CreateStorageLocation)",
)
check(
    all(
        call in production_yml
        for call in (
            "aws elasticbeanstalk create-application-version",
            "aws elasticbeanstalk update-environment",
            "aws elasticbeanstalk wait environment-updated",
        )
    ),
    "production.yml must create the application version, update the environment and wait for it",
)

# The job that writes the secrets must belong to the chosen GitHub Environment,
# so that environment's protection rules (reviewers, branches) apply to it,
# and must take ENVIRONMENT from the input and nowhere else.
secrets_job = next(
    (j for j in re.split(r"\n(?=  [\w-]+:\n)", "\n" + deploy.split("\njobs:\n", 1)[-1])
     if "name: Write deployment secrets" in j),
    "",
)
check(
    re.search(r"\n    environment: \$\{\{ inputs\.environment \}\}\n", secrets_job),
    "deploy-infrastructure.yml: the job that writes deploy secrets needs 'environment: ${{ inputs.environment }}'",
)
env_values = re.findall(r"\n\s+ENVIRONMENT:\s*(.+)", secrets_job)
check(
    env_values and all(v.strip() == "${{ inputs.environment }}" for v in env_values),
    f"deploy-infrastructure.yml: ENVIRONMENT must come from inputs.environment, got {env_values}",
)

# A missing secret must stop the run before it touches AWS.
check(
    re.search(r"\n {10}(if \[\[ \$fail -eq 1 \]\]; then exit 1; fi|\[\[ \$fail -eq 1 \]\] && exit 1)\n",
              block(deploy, r"name: Check required secrets")),
    "deploy-infrastructure.yml: 'Check required secrets' must exit 1 when a required secret is missing",
)

# ADMIN_PANEL_PASSWORD makes the boot-created admin, which only the test
# stack has: production gets its real superusers with the copied database,
# and Terraform ignores the value there. Required for test only.
secrets_step = block(deploy, r"name: Check required secrets")
check(
    '[[ "$ENVIRONMENT" == "test" && -z "$ADMIN_PANEL_PASSWORD" ]] && missing "ADMIN_PANEL_PASSWORD"' in secrets_step
    and not re.search(r'^\s*\[\[ -z "\$ADMIN_PANEL_PASSWORD" \]\]', secrets_step, re.M),
    "deploy-infrastructure.yml: 'Check required secrets' must require ADMIN_PANEL_PASSWORD for test only",
)
for doc in (ROOT / "docs" / "deployment" / "for-researchers.rst",):
    text = doc.read_text()
    check("createsuperuser" in text and "Log in with username ``admin`` and your ``ADMIN_PANEL_PASSWORD``" not in text,
          f"{doc.name}: production has no boot-created admin; say to use the copied superusers or createsuperuser")

# Production may be built only from main: the workflow refuses before it
# touches AWS (the GitHub Environment's branch rule and the role's trust
# policy refuse it again).
MAIN_ONLY = '"$ENVIRONMENT" == "production" && "$GITHUB_REF" != "refs/heads/main"'
check(
    "fail=1" in block(block(deploy, r"name: Check required secrets"), re.escape(f"if [[ {MAIN_ONLY} ]]; then")),
    f"deploy-infrastructure.yml: 'Check required secrets' must set fail=1 when [[ {MAIN_ONLY} ]]",
)
# write_deploy_secrets for test is refused before anything touches AWS.
check(
    "fail=1" in block(block(deploy, r"name: Check required secrets"),
                      re.escape('if [[ "$WRITE_DEPLOY_SECRETS" == "true" && "$ENVIRONMENT" != "production" ]]; then')),
    "deploy-infrastructure.yml: 'Check required secrets' must set fail=1 for write_deploy_secrets outside production",
)
# The old project-wide state key describes a production stack: stop until it
# has been moved, or an empty per-environment state would build a second copy.
bootstrap_step = block(deploy, r"- name: Bootstrap Terraform state backend")
check(
    'legacy=$(aws s3api list-objects-v2 --bucket "$BUCKET" --prefix "${TF_PROJECT_PREFIX}/terraform.tfstate"' in bootstrap_step
    and "exit 1" in block(bootstrap_step, re.escape('if [[ "$legacy" != "0" ]]; then')),
    "deploy-infrastructure.yml: the bootstrap step must exit 1 while the old <prefix>/terraform.tfstate exists",
)
# With no object under the prefix, `--query KeyCount --output text` prints
# "None", not "0", so the guard stopped production with no old state there
# (run 48104405752). The count must come from a query that prints 0 for none.
check(
    "--query 'length(not_null(Contents, `[]`))' --output text" in bootstrap_step
    and "--query 'KeyCount'" not in bootstrap_step,
    "deploy-infrastructure.yml: the old-state check must count with length(not_null(Contents, `[]`)), not KeyCount",
)
choices = re.search(r"\n      environment:\n(?:        .*\n)*?        options:\n((?:          - .*\n)+)", deploy)
check(
    choices and sorted(re.findall(r"- (\w+)", choices.group(1))) == ["production", "test"],
    "deploy-infrastructure.yml: the environment choices must be exactly test and production",
)

check(
    re.search(r"\n      write_deploy_secrets:\n(?:        .*\n)*?        default: false", deploy),
    "deploy-infrastructure.yml: needs a 'write_deploy_secrets' input that defaults to false",
)
check(
    len(re.findall(r"gh secret set (?!__PREFLIGHT_TEST__)", deploy)) == 1 and "set_secret()" in deploy,
    "deploy-infrastructure.yml: 'gh secret set' may appear once, inside set_secret() "
    "(plus the token preflight)",
)
step = re.search(r"- name: Write deployment secrets\n(?:        .*\n|\n)+", deploy)
check(step, "deploy-infrastructure.yml: 'Write deployment secrets' step not found")
step = step.group(0) if step else ""
check(
    re.search(
        r"\n        if: (\$\{\{ *)?(inputs\.action == 'apply' && )?inputs\.write_deploy_secrets( *\}\})? *\n",
        step,
    ),
    "deploy-infrastructure.yml: the secrets step's if: must be exactly "
    "[inputs.action == 'apply' && ]inputs.write_deploy_secrets",
)
check(
    len(re.findall(r"\bset_secret\s+AWS_", deploy)) == len(re.findall(r"\bset_secret\s+AWS_", step)),
    "deploy-infrastructure.yml: set_secret is called outside the 'Write deployment secrets' step",
)
# Only production has an app deploy workflow reading deploy secrets. The test
# stack writes none, and nothing here writes the names staging.yml (the
# hand-built dev site) reads.
written = {}
for env_name in ("production",):
    branch = re.search(rf"\n\s+{env_name}\)\n(.*?)\n\s+;;", step, re.S)
    check(branch, f"deploy-infrastructure.yml: no '{env_name})' branch in the secrets step")
    written[env_name] = set(re.findall(r"set_secret\s+(\w+)", branch.group(1))) if branch else set()
check(
    len(re.findall(r"\bset_secret\s+AWS_", step)) == sum(len(names) for names in written.values()),
    "deploy-infrastructure.yml: a secret is written outside the production branch",
)
check(
    not re.search(r"\n\s+(staging|test)\)\n", step),
    "deploy-infrastructure.yml: only production writes deploy secrets",
)
production_reads = {name for name in aws_secrets(production_yml) if "PROD" in name}
check(
    written["production"] == production_reads,
    f"building production must write exactly the AWS_*PROD* secrets production.yml reads; "
    f"difference: {sorted(written['production'] ^ production_reads)}",
)

# setup.sh tells a person which secret to set to which output. It must give the
# same (secret, output) pairs as the workflow, and only the built environment's:
# one list for both once led to staging's bucket secret naming production's.
def pairs(text, call):
    found = {}
    for env_name in ("production",):
        body = block(text, rf"{env_name}\)")
        found[env_name] = set(re.findall(rf'\b{call}\s+(\w+)\s+"?\$?\(?(?:out\s+)?(\w+)', body))
    return found


setup_pairs = pairs(setup_sh, "show")
workflow_pairs = pairs(step, "set_secret")
for env_name in ("production",):
    check(
        setup_pairs[env_name] and setup_pairs[env_name] == workflow_pairs[env_name],
        f"setup.sh must print the same {env_name} (secret, output) pairs as the workflow writes; "
        f"difference: {sorted(setup_pairs[env_name] ^ workflow_pairs[env_name])}",
    )
check(
    len(re.findall(r"\bshow\s+AWS_", setup_sh)) == sum(len(p) for p in setup_pairs.values()),
    "setup.sh: a secret is printed outside the production branch",
)
check(
    re.search(r'case "\$ENVIRONMENT" in', setup_sh),
    "setup.sh: must choose the secret names by $ENVIRONMENT",
)
# staging.yml deploys the hand-built dev site. An output description that
# names one of its secrets invites pointing that site's deploys at a Terraform
# stack (they empty the frontend bucket first).
outputs_tf = (TERRAFORM / "outputs.tf").read_text()
for description in re.findall(r'description\s*=\s*"([^"]*)"', outputs_tf):
    named = [x for x in aws_secrets(staging_yml) if re.search(rf"\b{x}\b", description)]
    check(not named, f"outputs.tf: description names staging.yml's {named}: '{description}'")

# Building infrastructure must not also start an application deploy.
check(
    "gh workflow run" not in deploy,
    "deploy-infrastructure.yml: must not trigger another workflow",
)

# --- Pull requests: offline checks only; apply only by hand ------------------


def jobs_of(text):
    """Job name -> job text, from a workflow's `jobs:` section."""
    body = text.split("\njobs:\n", 1)[1]
    parts = re.split(r"\n  ([\w-]+):\n", "\n" + body)
    return dict(zip(parts[1::2], parts[2::2]))


def steps_of(job):
    return re.split(r"\n      - ", job)[1:]


def triggers_of(text):
    """The workflow's `on:` section (or one-line `on: ...`)."""
    m = re.search(r"^on:(.*?)(?=^\S|\Z)", text, re.M | re.S)
    return m.group(1) if m else ""


# Code from a pull request must never get AWS credentials, a GitHub
# Environment (and its secrets) or any secret: the pull-request path runs only
# offline checks (ci.yml, "Terraform test"). A reusable workflow a
# pull-request workflow calls is held to the same rule.
#
# One exception, held to its own rules below: ci.yml's "IAM policy check"
# job assumes <PREFIX>-iam-policy-check, whose only permission is
# access-analyzer:ValidatePolicy (it sends policy text, reads nothing), and
# runs only bootstrap/validate.sh, whose only AWS call is validate-policy.
POLICY_CHECK_JOB = "iam-policy-check"
POLICY_CHECK_ROLE = 'role=arn:aws:iam::${TF_AWS_ACCOUNT_ID}:role/${TF_PROJECT_PREFIX}-iam-policy-check'
SKIP_IF = "if: steps.role.outputs.skip != 'true'"


def policy_check_job_problems(job):
    problems = []
    if not job:
        return ["missing"]
    if "\n    name: IAM policy check\n" not in "\n" + job:
        problems.append("name must be 'IAM policy check'")
    perms = re.search(r"\n    permissions:\n((?:      .*\n)+)", "\n" + job + "\n")
    if not perms or sorted(l.strip() for l in perms.group(1).splitlines()) != ["contents: read", "id-token: write"]:
        problems.append("permissions must be exactly contents: read and id-token: write")
    if set(re.findall(r"secrets\.(\w+)", job)) != {"TF_AWS_ACCOUNT_ID", "TF_PROJECT_PREFIX"}:
        problems.append("must read exactly the secrets TF_AWS_ACCOUNT_ID and TF_PROJECT_PREFIX")
    if re.search(r"^\s+environment:\s*\S", job, re.M) or "secrets: inherit" in job:
        problems.append("no GitHub Environment, no inherited secrets")
    if re.findall(r"\brole=[^\s\"']+", job) != [POLICY_CHECK_ROLE] or "role-to-assume: ${{ steps.role.outputs.role }}" not in job:
        problems.append(f"must assume exactly {POLICY_CHECK_ROLE.split('=', 1)[1]}")
    uses = {u.split("@")[0] for u in re.findall(r"uses:\s*(\S+)", job)}
    if uses != {"actions/checkout", "aws-actions/configure-aws-credentials"}:
        problems.append(f"may use only actions/checkout and configure-aws-credentials, uses {sorted(uses)}")
    if re.search(r"(?<![\w$/:-])aws\s+[a-z]", job) or "bash infra/terraform/bootstrap/validate.sh" not in job:
        problems.append("may call AWS only through bash infra/terraform/bootstrap/validate.sh")
    if "::warning title=IAM policy check skipped::" not in job or "GITHUB_STEP_SUMMARY" not in job:
        problems.append("a skip (fork pull request, no secrets) must show a warning and a step summary")
    if not all(SKIP_IF in st for st in steps_of(job)[1:]):
        problems.append(f"every step after the first needs '{SKIP_IF}'")
    return problems


def pr_access_problems(name, seen=(), text=None):
    text = all_workflows.get(name, "") if text is None else text
    if name == "ci.yml" and POLICY_CHECK_JOB in jobs_of(text):
        text = text.replace(jobs_of(text)[POLICY_CHECK_JOB], "\n")  # judged by policy_check_job_problems
    problems = []
    if re.search(r"\bid-token:\s*write\b|\bwrite-all\b", text):
        problems.append("id-token: write")
    if "configure-aws-credentials" in text:
        problems.append("configure-aws-credentials")
    if re.search(r"^\s+environment:\s*\S", text, re.M):
        problems.append("a GitHub Environment")
    other_secrets = set(re.findall(r"secrets\.(\w+)", text)) - {"GITHUB_TOKEN"}
    if other_secrets or "secrets: inherit" in text:
        problems.append(f"secrets {sorted(other_secrets) or ['inherit']}")
    for called in re.findall(r"uses:\s*\./\.github/workflows/([\w.-]+)", text):
        if called not in seen:
            problems += [f"{called}: {p}" for p in pr_access_problems(called, (*seen, name))]
    return problems


# workflow_run and issue_comment count too: both can be set off by a pull
# request and are tempted to check out its code with the base's secrets.
pr_workflows = [n for n, t in all_workflows.items()
                if re.search(r"\b(pull_request(_target)?|workflow_run|issue_comment)\b", triggers_of(t))]
check("ci.yml" in pr_workflows, "ci.yml must run on pull requests (the offline checks)")
for name in pr_workflows:
    problems = pr_access_problems(name)
    check(not problems, f"{name}: runs on pull requests, so it must not use {problems}")
_ci = all_workflows["ci.yml"]
_policy_check = jobs_of(_ci).get(POLICY_CHECK_JOB, "")
check(not policy_check_job_problems(_policy_check),
      f"ci.yml job '{POLICY_CHECK_JOB}': {policy_check_job_problems(_policy_check)}")
# The rule itself: another job asking for a token, or this job doing more, is refused.
if _policy_check:
    _other = "\n  sneaky:\n    runs-on: ubuntu-latest\n    permissions:\n      id-token: write\n    steps:\n      - run: true\n"
    check(pr_access_problems("ci.yml", text=_ci + _other),
          "pr_access_problems: a second ci.yml job with id-token: write must be refused")
    check(pr_access_problems("ci.yml", text=_ci.replace("\n  " + POLICY_CHECK_JOB + ":\n", "\n  renamed:\n")),
          "pr_access_problems: the policy check under another job name must be refused")
    for label, mutated in (
        ("another AWS call", _policy_check + "\n      - " + SKIP_IF + "\n        run: aws s3 ls\n"),
        ("another secret", _policy_check.replace("secrets.TF_PROJECT_PREFIX", "secrets.GH_PAT", 1)),
        ("another role", _policy_check.replace("-iam-policy-check", "-terraform-apply-test")),
        ("a step without the skip guard", _policy_check.replace(SKIP_IF, "if: true", 1)),
    ):
        check(policy_check_job_problems(mutated), f"policy_check_job_problems: must refuse {label}")
for job_name, title in (("backend-lint", "Backend lint"), ("backend-test", "Backend test"), ("frontend-lint", "Frontend lint"),
                        ("frontend-test", "Frontend test"), ("terraform-test", "Terraform test")):
    check(f"\n    name: {title}\n" in "\n" + jobs_of(_ci).get(job_name, ""),
          f"ci.yml: keep the job '{job_name}' named '{title}' (a required check)")

# The pull-request checks of the Terraform code, all offline.
terraform_test = jobs_of(all_workflows["ci.yml"]).get("terraform-test", "")
for needle in ("terraform fmt -check -recursive", "terraform init -backend=false", "terraform validate",
               "terraform test", "python3 infra/terraform/tests/check_workflows.py"):
    check(needle in terraform_test, f"ci.yml 'Terraform test' job: must run '{needle}'")
check("name: Terraform test\n" in terraform_test, "ci.yml: keep the job name 'Terraform test' (a required check)")

triggers = deploy.split("\njobs:\n", 1)[0]
check(
    re.findall(r"\n  (\w+):", "\n" + triggers_of(deploy)) == ["workflow_dispatch"],
    "deploy-infrastructure.yml: may be started only by workflow_dispatch",
)
check(
    "\npermissions: {}\n" in triggers,
    "deploy-infrastructure.yml: top-level permissions must be empty; each job asks for its own",
)
for name, text in infra_workflows.items():
    grants = set(re.findall(r"([\w-]+):\s*write\b", text)) | set(re.findall(r"\bwrite-all\b", text))
    check(
        grants <= {"id-token"},
        f"{name}: the only write permission allowed is id-token (OIDC), found {sorted(grants)}",
    )
# Short-lived credentials from GitHub OIDC only; no stored AWS keys.
for name, text in all_workflows.items():
    check(
        not re.search(r"aws-access-key-id|aws-secret-access-key|AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY", text),
        f"{name}: must not use long-lived AWS access keys",
    )
    check("TF_PLAN_ROLE_ARN" not in text, f"{name}: the pull-request plan role is gone; TF_PLAN_ROLE_ARN must not be read")

deploy_jobs = jobs_of(deploy)
check(set(deploy_jobs) == {"apply"}, f"deploy-infrastructure.yml: expected the single job apply, found {sorted(deploy_jobs)}")
apply_job = deploy_jobs.get("apply", "")

# Applying is a deliberate act by a person, approved through the GitHub
# Environment of the same name as the stack.
for name, text in infra_workflows.items():
    for job_name, job in jobs_of(text).items():
        if not re.search(TF + r"(apply|destroy)\b", job):
            continue
        check(
            "\n    environment: ${{ inputs.environment }}\n" in "\n" + job,
            f"{name}: job '{job_name}' changes infrastructure and must declare "
            f"'environment: ${{{{ inputs.environment }}}}'",
        )
check(
    re.search(r"\n    if: github\.event_name == 'workflow_dispatch'\n", "\n" + apply_job),
    "apply job: must run only on workflow_dispatch",
)
check(
    re.search(r"\n    concurrency:", "\n" + apply_job),
    "apply job: needs a concurrency group so two runs cannot overlap",
)
check(
    re.search(r"\n      action:\n(?:        .*\n)*?        default: plan\n", triggers),
    "deploy-infrastructure.yml: needs an 'action' input that defaults to plan",
)
# `inputs.action == 'apply'`, optionally narrowed with `&& …`; never widened.
APPLY_IF = (
    r"\n        if: (\$\{\{ *)?inputs\.action == 'apply'"
    r"( && (?:(?!\|\||always\(\)|cancelled\(\)|failure\(\))[^\n])+?)?( *\}\})? *\n"
)
for step in steps_of(apply_job):
    if re.search(TF + r"apply\b|gh secret set (?!__PREFLIGHT_TEST__)|set_secret ", step):
        title = step.splitlines()[0]
        check(
            re.search(APPLY_IF, step),
            f"apply job, step '{title}': changes something, so its if: must be inputs.action == 'apply' "
            f"(optionally '&& …', never '||', always() or !cancelled())",
        )
# The full apply runs the plan that was just printed, nothing else.
full_applies = [
    line.strip() for line in apply_job.splitlines()
    if re.search(TF + r"apply\b", line) and "-target" not in line
]
check(
    full_applies == ["terraform apply -input=false tfplan"],
    f"apply job: the full apply must be exactly 'terraform apply -input=false tfplan', found {full_applies}",
)

# Per-environment settings live in git, where a pull request reviews them.
check(
    sorted(p.stem for p in (TERRAFORM / "environments").glob("*.tfvars")) == ["production", "test"],
    "environments/: exactly production.tfvars and test.tfvars",
)


def tfvars(env_name):
    path = TERRAFORM / "environments" / f"{env_name}.tfvars"
    text = uncommented(path) if path.exists() else ""
    return {k: v.split("#", 1)[0].strip() for k, v in re.findall(r"^\s*(\w+)\s*=\s*(.*)$", text, re.M)}


# Production holds study data: its settings say so explicitly, and only the
# test stack may relax them. variables.tf refuses the same relaxations for
# production (tests/environments.tftest.hcl).
prod = tfvars("production")
check(prod.get("deletion_protection") == "true", "production.tfvars: deletion_protection must be true")
check(prod.get("force_destroy_buckets") == "false", "production.tfvars: force_destroy_buckets must be false")
check(
    prod.get("backup_retention_period", "").isdigit() and int(prod["backup_retention_period"]) >= 7,
    f"production.tfvars: backup_retention_period must be at least 7, got {prod.get('backup_retention_period')}",
)
# Invite and password-reset links, and the CORS/CSRF origin (env_parity.tftest.hcl).
check(prod.get("site_url") == '"https://bot.wwbp.org"', "production.tfvars: site_url must be \"https://bot.wwbp.org\"")
check(prod.get("eb_max_instances") == "3", "production.tfvars: eb_max_instances must be 3 (production scales from 1 to 3)")
test_vars = tfvars("test")
check(test_vars.get("deletion_protection") == "false" and test_vars.get("force_destroy_buckets") == "true",
      "test.tfvars: the on-demand test stack turns deletion protection off and lets buckets be force-destroyed")
for env_name in ("test", "production"):
    path = TERRAFORM / "environments" / f"{env_name}.tfvars"
    check(path.exists(), f"environments/{env_name}.tfvars is missing")
    text = uncommented(path) if path.exists() else ""
    names = set(re.findall(r"^\s*(\w+)\s*=", text, re.M))
    check(
        not names & {"environment", "project_name"},
        f"environments/{env_name}.tfvars: must not set environment or project_name; "
        f"the workflow sets them, together with the state key",
    )
    secret_like = {n for n in names if re.search(r"password|secret|key|token", n)}
    check(not secret_like, f"environments/{env_name}.tfvars: secrets do not belong in git: {sorted(secret_like)}")
# The test stack shares the AWS account (and its SES identities) with
# production: its email goes to the application log, never through SES. The
# test boundary denies ses:Send* as well.
check(test_vars.get("email_backend", '""').strip('"') != "chatbot.email_backend.SESBackend",
      "test.tfvars: the test stack must not send email through SES (it shares the account with production)")

# Every resource carries the Environment and Project tags the roles' ABAC and
# cross-environment Denies key on: both AWS providers set
# default_tags = local.common_tags, and no resource overrides those keys.
providers = re.findall(r'provider "aws" \{(.*?)\n\}', main_tf, re.S)
check(len(providers) == 2 and all(re.search(r"default_tags \{\s*tags\s*=\s*local\.common_tags\s*\}", p) for p in providers),
      "main.tf: both aws providers must set default_tags { tags = local.common_tags }")
for path in sorted(TERRAFORM.glob("*.tf")):
    for key in re.findall(r"^\s*\"?(Environment|Project)\"?\s*=", uncommented(path), re.M):
        check(path.name == "locals.tf", f"{path.name}: sets the {key} tag itself; it comes from default_tags only")

for line in deploy.splitlines():
    if re.search(r"terraform\s+plan", line):
        check(
            '-var-file="environments/${ENVIRONMENT}.tfvars"' in line,
            f"deploy-infrastructure.yml: every plan must read the environment's settings file: '{line.strip()}'",
        )

# --- Apply only what was planned, and only what was meant ---------------------

apply_steps = steps_of(apply_job)
titles = [st.splitlines()[0] for st in apply_steps]


def step_index(prefix):
    return next((i for i, t in enumerate(titles) if t.startswith(f"name: {prefix}")), -1)


# A plan that deletes or replaces anything stops the run unless the person
# starting it ticked allow_destroy.
check(
    re.search(r"\n      allow_destroy:\n(?:        .*\n)*?        default: false\n(?:        .*\n)*?        type: boolean", triggers),
    "deploy-infrastructure.yml: needs a boolean 'allow_destroy' input that defaults to false",
)
i_plan, i_gate, i_apply = step_index("Plan"), step_index("Check the plan for deletions"), step_index("Apply infrastructure")
check(
    -1 not in (i_plan, i_gate, i_apply) and i_plan < i_gate < i_apply,
    f"apply job: 'Check the plan for deletions' must sit between 'Plan' and 'Apply infrastructure'; order {titles}",
)
gate = apply_steps[i_gate] if i_gate >= 0 else ""
check(
    "terraform show -json tfplan" in gate
    and 'index("delete")' in gate
    and re.search(r'if \[\[ "\$ALLOW_DESTROY" != "true" \]\]; then\n(?:.*\n)*?\s+exit 1\n', gate)
    and "ALLOW_DESTROY: ${{ inputs.allow_destroy }}" in gate,
    "apply job: the deletion check must read 'terraform show -json tfplan', find actions containing "
    "\"delete\", and exit 1 unless ALLOW_DESTROY (from inputs.allow_destroy) is true",
)
check(
    re.search(APPLY_IF, "\n" + gate) or "\n        if:" not in "\n" + gate,
    "apply job: the deletion check must run whenever the apply runs",
)
check(
    "continue-on-error" not in apply_job,
    "deploy-infrastructure.yml: no step may continue on error",
)

for name, text in infra_workflows.items():
    for line in text.splitlines():
        if "head-object" in line:
            check(
                not re.search(r"2>&1|2>/dev/null", line) or "2>&1 >/dev/null" in line,
                f"{name}: head-object must not discard its error (403 would read as 'absent'): '{line.strip()}'",
            )

# The account's one GitHub OIDC provider is shared with the live deploys. The
# workflows' roles may not change it, so Terraform must only refer to it: a
# guessed "true" would let a stack own it, and destroying that stack would
# delete every GitHub sign-in in the account.
for name, text in all_workflows.items():
    check("CREATE_GITHUB_OIDC_PROVIDER" not in text, f"{name}: must not read CREATE_GITHUB_OIDC_PROVIDER")
    for value in re.findall(r"TF_VAR_create_github_oidc_provider:\s*(.+)", text):
        check(
            value.strip().strip("'\"") == "false",
            f"{name}: TF_VAR_create_github_oidc_provider must be literally false, got '{value.strip()}'",
        )
check(
    "CREATE_GITHUB_OIDC_PROVIDER" not in (TERRAFORM / "README.md").read_text(),
    "README.md: the CREATE_GITHUB_OIDC_PROVIDER secret is gone; the workflows always use the existing provider",
)
check(
    re.search(r"TF_VAR_create_github_oidc_provider:\s*'?false", deploy)
    and re.search(r"TF_VAR_create_github_oidc_provider:\s*'?false", destroy),
    "deploy and destroy workflows must set TF_VAR_create_github_oidc_provider to false",
)

# Production and test live in ONE AWS account (the owner's decision,
# 2026-11-27), next to the hand-built live deployment and other lab projects.
# One secret names it (two names that must be equal would only add a way to
# get it wrong). What keeps the environments apart is the role: each job maps
# its environment to its own apply role in one place, the production) branch
# naming only the production role and the test) branch only the test role,
# and configure-aws-credentials refuses credentials from any other account.
# The roles' policies then deny each other's names, tags and state key.
ROLE_OF = {"production": "-terraform-apply-production", "test": "-terraform-apply-test"}


def account_problems(job):
    steps = steps_of(job)
    choose = [i for i, st in enumerate(steps) if st.startswith("name: Choose the AWS account")]
    creds = [i for i, st in enumerate(steps) if "aws-actions/configure-aws-credentials" in st]
    if len(choose) != 1 or len(creds) != 1 or choose[0] > creds[0]:
        return ["needs one 'Choose the AWS account' step, then one configure-aws-credentials step"]
    step, cred = steps[choose[0]], steps[creds[0]]
    problems = []
    if not re.search(r"\n        id: aws\n", step):
        problems.append("'Choose the AWS account' needs id: aws")
    for env_name, role in ROLE_OF.items():
        branch = block(step, rf"{env_name}\)")
        roles = set(re.findall(r"-terraform-apply-\w+", branch))
        if roles != {role} or f'ROLE="${{TF_PROJECT_PREFIX}}{role}"' not in branch:
            problems.append(f'the {env_name}) branch must set exactly ROLE="${{TF_PROJECT_PREFIX}}{role}", names {sorted(roles)}')
    read = set(re.findall(r"secrets\.(\w+)", step))
    if read != {"TF_AWS_ACCOUNT_ID", "TF_PROJECT_PREFIX"}:
        problems.append(f"must read exactly the secrets TF_AWS_ACCOUNT_ID and TF_PROJECT_PREFIX, reads {sorted(read)}")
    for var, secret in re.findall(r"\n\s+(\w+):\s*\$\{\{\s*secrets\.(\w+)\s*\}\}", step):
        if var != secret:
            problems.append(f"env {var} is set from secrets.{secret}")
    if "exit 1" not in block(step, re.escape('if [[ ! "$TF_AWS_ACCOUNT_ID" =~ ^[0-9]{12}$ ]]; then')):
        problems.append("must exit 1 unless TF_AWS_ACCOUNT_ID is 12 digits")
    if not re.search(r"\n\s+\*\)[^\n]*exit 1", step):
        problems.append("an unknown environment must exit 1")
    if 'echo "account=$TF_AWS_ACCOUNT_ID"' not in step \
            or 'echo "role=arn:aws:iam::${TF_AWS_ACCOUNT_ID}:role/${ROLE}"' not in step:
        problems.append("the outputs must be account=$TF_AWS_ACCOUNT_ID and role=arn:aws:iam::${TF_AWS_ACCOUNT_ID}:role/${ROLE}")
    if "\n        if:" in cred or "role-to-assume: ${{ steps.aws.outputs.role }}\n" not in cred \
            or "allowed-account-ids: ${{ steps.aws.outputs.account }}\n" not in cred:
        problems.append("configure-aws-credentials must be unconditional, assume steps.aws.outputs.role "
                        "and set allowed-account-ids: steps.aws.outputs.account")
    return problems


# The role and the state key both follow ENVIRONMENT, so ENVIRONMENT must come
# from the input everywhere: a literal or a second source would let a test run
# pick the production role, or production's state key, or the reverse.
for name, text in infra_workflows.items():
    for value in re.findall(r"\n\s+ENVIRONMENT:\s*(.+)", text):
        check(value.strip() == "${{ inputs.environment }}",
              f"{name}: ENVIRONMENT must be ${{{{ inputs.environment }}}}, got '{value.strip()}'")
for name, text in all_workflows.items():
    for old in ("TF_PROD_ACCOUNT_ID", "TF_TEST_ACCOUNT_ID"):
        check(old not in text, f"{name}: {old} is gone; both environments use TF_AWS_ACCOUNT_ID")


for name, text in infra_workflows.items():
    for job_name, job in jobs_of(text).items():
        if "configure-aws-credentials" in job or "role-to-assume" in job:
            for problem in account_problems(job):
                check(False, f"{name}, job {job_name}: {problem}")
for name, text in all_workflows.items():
    check("TF_APPLY_ROLE_ARN" not in text, f"{name}: TF_APPLY_ROLE_ARN is gone; the role comes from the account of the environment")

# Prose must not promise more than the workflow does.
reference = (ROOT / "docs" / "deployment" / "technical-reference.rst").read_text()
check(
    "stops with a lock error" not in reference.split("``production.yml``")[0]
    or "waits" in reference.split("``production.yml``")[0],
    "technical-reference.rst: a second run on the same environment now waits (concurrency), say so",
)
check(
    "nothing else" not in reference.split("``production.yml``")[0],
    "technical-reference.rst: the targeted ACM apply runs before the plan; do not say the apply does nothing else",
)

# --- IAM roles for Terraform: committed, and checked here ---------------------
# Both roles live in ONE AWS account, with the hand-built live deployment and
# other lab projects. They have the same shape (the test role's policies are
# production's with `test` in place of `production`, so a rehearsal also tests
# them). Each role trusts one GitHub Environment (production: on main only),
# reaches only its own environment's state and resources, cannot change IAM
# beyond its own names (and only under a permissions boundary), cannot change
# the shared GitHub OIDC provider, and is explicitly denied the live
# resources and the other environment's names, tags and state key. Other
# projects' resources are excluded by positive scoping: every Allow names
# <PREFIX>-<env>-* or requires the Environment=<env> / Project=<PREFIX> tags.

IAM = TERRAFORM / "bootstrap" / "iam"
REPO_SUBJECTS = ("repo:wwbp/chatbotlab", "repo:wwbp@42522115/chatbotlab@882137210")
OIDC = "token.actions.githubusercontent.com"
OIDC_ARN = f"arn:aws:iam::<ACCOUNT_ID>:oidc-provider/{OIDC}"
STATE_BUCKET = "arn:aws:s3:::<PREFIX>-tfstate-<ACCOUNT_ID>"
EB_BUCKET = "arn:aws:s3:::elasticbeanstalk-us-east-1-<ACCOUNT_ID>"
LIVE_EB_ENVIRONMENTS = {"humanlikebot-env", "humanlike-bot-development-env"}
# Their folders in the shared bucket (resources/environments/<environment id>/).
LIVE_EB_ENVIRONMENT_IDS = ("e-hi2xupzzmm", "e-mfxtjckzpm")
# The other projects' Elastic Beanstalk environments in this account
# (twilio-texet bot-prod and twilio-staging, xetex production; listed
# 2026-12-04). Their folders sit next to ours in the shared bucket, and a
# write there would change the code those sites run.
OTHER_EB_ENVIRONMENT_IDS = ("e-nc3yrdpgpm", "e-4ccbtecffr", "e-dphttajwbr")
# The stack's own Elastic Beanstalk environment, where a boundary names it.
# Only production's does: only production has a deploy workflow
# (production.yml). A rebuilt environment gets a new id: change it here and
# in boundary-production.json, then apply bootstrap/ again.
OWN_EB_ENVIRONMENT_ID = {"production": "e-zkzmvdcb3g"}
# A grant only Elastic Beanstalk can use, acting for the role (aws:CalledVia).
via_eb = lambda st: (st.get("Condition", {}).get("ForAnyValue:StringEquals", {}).get("aws:CalledVia")
                     == "elasticbeanstalk.amazonaws.com")
# One ARN of each live resource, as AWS would see it in a request.
LIVE_SAMPLES = [
    "arn:aws:elasticbeanstalk:us-east-1:<ACCOUNT_ID>:application/humanlikebot",
    "arn:aws:elasticbeanstalk:us-east-1:<ACCOUNT_ID>:environment/humanlikebot/humanlikebot-env",
    "arn:aws:elasticbeanstalk:us-east-1:<ACCOUNT_ID>:environment/humanlikebot/humanlike-bot-development-env",
    "arn:aws:elasticbeanstalk:us-east-1:<ACCOUNT_ID>:applicationversion/humanlikebot/app-1",
    "arn:aws:rds:us-east-1:<ACCOUNT_ID>:db:awseb-e-abc123-stack-awsebrdsdatabase-xyz",
    "arn:aws:rds:us-east-1:<ACCOUNT_ID>:snapshot:awseb-e-abc123-snapshot",
    "arn:aws:cloudfront::<ACCOUNT_ID>:distribution/E2Q6P4TGU4GOC",
    "arn:aws:cloudfront::<ACCOUNT_ID>:distribution/E2XKRGQ6R0OG6W",
    f"{EB_BUCKET}/humanlikebot/app-1.zip",
    *(f"arn:aws:s3:::{b}{suffix}" for b in ("bot.wwbp.org", "dev.bot.wwbp.org", "bot-avatar.wwbp.org",
                                            "dev.bot-avatar.wwbp.org") for suffix in ("", "/index.html")),
]
# The live distributions' certificates. They carry no Project/Environment
# tags, so TagOnCreateAcm could claim them and ManageOwnByTag then delete or
# change them: the apply roles deny them by ID, in their own statement (the
# boundaries, at the size limit, allow no ACM action at all).
LIVE_CERTIFICATES = [
    "arn:aws:acm:us-east-1:<ACCOUNT_ID>:certificate/96218d86-7ab6-41ac-ab19-ad31ec9c44c5",  # bot.wwbp.org, E2Q6P4TGU4GOC
    "arn:aws:acm:us-east-1:<ACCOUNT_ID>:certificate/f466eac3-6c91-4c5e-bb03-cc6f9a95b37b",  # dev.bot.wwbp.org, E2XKRGQ6R0OG6W
]
OIDC_WRITES = [
    "iam:CreateOpenIDConnectProvider", "iam:DeleteOpenIDConnectProvider",
    "iam:UpdateOpenIDConnectProviderThumbprint", "iam:AddClientIDToOpenIDConnectProvider",
    "iam:RemoveClientIDFromOpenIDConnectProvider", "iam:TagOpenIDConnectProvider",
    "iam:UntagOpenIDConnectProvider",
]
EB_MANAGED_POLICIES = {
    "arn:aws:iam::aws:policy/AWSElasticBeanstalkWebTier",
    "arn:aws:iam::aws:policy/service-role/AWSElasticBeanstalkEnhancedHealth",
    "arn:aws:iam::aws:policy/AWSElasticBeanstalkManagedUpdatesCustomerRolePolicy",
    "arn:aws:iam::aws:policy/AdministratorAccess-AWSElasticBeanstalk",
}
ENVIRONMENTS = ("test", "production")
# Services whose resources Elastic Beanstalk names itself, so the Terraform
# roles reach them by tag (Environment / Project), not by name.
TAG_SCOPED_SERVICES = {"ec2", "autoscaling", "elasticloadbalancing", "cloudformation", "cloudfront", "acm", "cloudwatch"}
# Calls with no resource to tag: nothing narrower than "*" exists.
# CloudFront's CreateFunction and CreateOriginAccessControl take no resource
# (Service Authorization Reference), and carry no tags to condition on (origin
# access controls cannot be tagged; aws_cloudfront_function sends none).
# Creating one is harmless; updating and deleting stay name-scoped.
UNTAGGABLE_ACTIONS = {"cloudwatch:PutMetricData", "cloudfront:CreateFunction", "cloudfront:CreateOriginAccessControl"}
# Actions an aws:ResourceTag condition does not apply to (no resource type),
# found in a tag-conditioned statement once (Access Analyzer).
# DescribeLaunchConfigurations returns user data too, and also has no resource.
NO_RESOURCE_TAG = {"ec2:DescribeLaunchTemplateVersions", "autoscaling:DescribeLaunchConfigurations"}
# The name sets each role must be denied: the other environment, and the
# retired staging names (a stack built under them may still exist in the
# account until someone destroys it).
OTHER = {"test": ("production", "staging"), "production": ("test", "staging")}
# Other lab projects in the same account: positive scoping must leave them out.
OTHER_PROJECT_SAMPLES = [
    ("rds:DeleteDBInstance", "arn:aws:rds:us-east-1:<ACCOUNT_ID>:db:meetlab-v2-db"),
    ("s3:DeleteObject", "arn:aws:s3:::meetlab-v2-uploads/x"),
    ("s3:GetObject", "arn:aws:s3:::ckviz-data/x"),
    ("elasticbeanstalk:TerminateEnvironment",
     "arn:aws:elasticbeanstalk:us-east-1:<ACCOUNT_ID>:environment/meetlab-v2/meetlab-v2-env"),
    ("iam:PutRolePolicy", "arn:aws:iam::<ACCOUNT_ID>:role/meetlab-v2-role"),
    ("logs:DeleteLogGroup", "arn:aws:logs:us-east-1:<ACCOUNT_ID>:log-group:/aws/elasticbeanstalk/meetlab-v2-env"),
    # Reads that return secrets: EB environment variables (database
    # passwords, API keys) and CloudFormation templates of EB stacks.
    ("elasticbeanstalk:DescribeConfigurationSettings",
     "arn:aws:elasticbeanstalk:us-east-1:<ACCOUNT_ID>:environment/meetlab-v2/meetlab-v2-env"),
    ("elasticbeanstalk:DescribeConfigurationSettings",
     "arn:aws:elasticbeanstalk:us-east-1:<ACCOUNT_ID>:configurationtemplate/meetlab-v2/default"),
    ("cloudformation:GetTemplate", "arn:aws:cloudformation:us-east-1:<ACCOUNT_ID>:stack/awseb-e-meet123-stack/abc"),
    ("cloudformation:GetTemplateSummary", "arn:aws:cloudformation:us-east-1:<ACCOUNT_ID>:stack/awseb-e-meet123-stack/abc"),
]
# Another project's resources whose names happen to contain this
# environment's name or prefix, and reads that return secrets.
def other_project_samples(env):
    a = "<ACCOUNT_ID>"
    return [
        # EB matches a name pattern against configurationtemplate/<app>/<name>
        # and environment/<app>/<name> too: a template named <PREFIX>-<env> in
        # someone else's application would expose that application's settings.
        ("elasticbeanstalk:CreateConfigurationTemplate",
         f"arn:aws:elasticbeanstalk:us-east-1:{a}:configurationtemplate/meetlab-v2/<PREFIX>-{env}"),
        ("elasticbeanstalk:DescribeConfigurationSettings",
         f"arn:aws:elasticbeanstalk:us-east-1:{a}:environment/meetlab-v2/<PREFIX>-{env}"),
        # The AWSEBBeanstalkMetadata resource of an EB stack holds its option
        # settings, environment variables included.
        ("cloudformation:DescribeStackResource", f"arn:aws:cloudformation:us-east-1:{a}:stack/awseb-e-meet123-stack/abc"),
        ("rds:DeleteDBInstance", f"arn:aws:rds:us-east-1:{a}:db:meetlab-{env}-db"),
        ("s3:GetObject", f"arn:aws:s3:::meetlab-{env}-uploads/x"),
        ("cloudfront:UpdateFunction", f"arn:aws:cloudfront::{a}:function/meetlab-router"),
        ("cloudfront:GetFunction", f"arn:aws:cloudfront::{a}:function/meetlab-router"),
        # Origin access controls cannot be tagged: an update could break any
        # distribution in the account (an outage); a delete fails while in use.
        ("cloudfront:UpdateOriginAccessControl", f"arn:aws:cloudfront::{a}:origin-access-control/EOTHER"),
        # A volume from another project's snapshot, attached to an own
        # instance, would expose its data; so would a private AMI.
        ("ec2:CreateVolume", f"arn:aws:ec2:us-east-1:{a}:snapshot/snap-other"),
        ("ec2:CreateVolume", "*"),
        # An own instance placed in another project's subnet or security group
        # would reach that project's database port.
        ("ec2:RunInstances", f"arn:aws:ec2:us-east-1:{a}:security-group/sg-meetlab-db"),
        ("ec2:RunInstances", f"arn:aws:ec2:us-east-1:{a}:subnet/subnet-meetlab"),
    ]


# Unconditioned Allows on Resource "*": only these. Metadata reads of the
# services the stacks use (no secret-bearing reads: no Get* of secrets,
# parameters, templates, function code, EB settings), plus calls that name no
# resource. Anything new needs a decision here.
STAR_ALLOWLIST = {
    "acm:Describe*", "acm:List*", "autoscaling:Describe*", "cloudfront:List*", "ec2:Describe*",
    "elasticache:Describe*", "elasticache:ListTagsForResource", "elasticbeanstalk:DescribeA*",
    "elasticbeanstalk:DescribeE*", "elasticbeanstalk:DescribeI*", "elasticbeanstalk:DescribeP*",
    "elasticbeanstalk:List*", "elasticloadbalancing:Describe*", "iam:Get*", "iam:List*", "logs:Describe*",
    "rds:Describe*", "rds:ListTagsForResource", "route53:Get*", "route53:List*", "s3:ListAllMyBuckets", "sts:GetCallerIdentity",
    "bedrock:InvokeModel*", "cloudwatch:DescribeAlarms", "cloudwatch:PutMetricData", "cloudfront:CreateFunction", "cloudfront:CreateOriginAccessControl",
}
# Statements that may only appear tag-scoped (own aws:ResourceTag or
# aws:RequestTag): writes to CloudFront distributions, which serve the live
# sites and other projects too.
DISTRIBUTION_WRITE = re.compile(r"cloudfront:(Create|Update|Delete)\w*Distribution", re.I)
SES_SENDS = ("ses:SendEmail", "ses:SendRawEmail")
SES_IDENTITY = "arn:aws:ses:us-east-1:<ACCOUNT_ID>:identity/<SES_FROM_DOMAIN>"
# role -> (environment it serves, GitHub Environment it trusts, ref condition)
ROLES = {
    # Production: only from main.
    "apply-production": ("production", "production", ("StringEquals", ["refs/heads/main"])),
    # Test: main, or a test/* branch to try a risky change before it merges.
    # Not any branch: during a rehearsal the TEST account holds a copy of
    # production data. The `test` Environment's reviewers approve every run.
    "apply-test": ("test", "test", ("StringLike", ["refs/heads/main", "refs/heads/test/*"])),
}


# The managed policies each apply role carries, one file each (bootstrap/iam/
# apply-<env>-<part>.json): one policy would exceed IAM's 6144 characters.
# Every check below runs on the union of all of them.
ROLE_PARTS = {"apply": ("permissions", "abac", "guardrails", "secrets", "edge")}


def boundary_arn(env_name):
    return f"arn:aws:iam::<ACCOUNT_ID>:policy/<PREFIX>-terraform-boundary-{env_name}"


def load_policy(name):
    path = IAM / f"{name}.json"
    check(path.exists(), f"bootstrap/iam/{name}.json is missing")
    if not path.exists():
        return {"Statement": []}
    text = path.read_text()
    check("ReadOnlyAccess" not in text, f"bootstrap/iam/{name}.json: must not use ReadOnlyAccess")
    policy = json.loads(text)
    statements = policy["Statement"]
    return {**policy, "Statement": statements if isinstance(statements, list) else [statements]}


def as_list(value):
    return value if isinstance(value, list) else [value]


def matching(policy, effect, action, resource):
    """Statements of `effect` whose Action and Resource patterns match (IAM
    wildcards; conditions not evaluated)."""
    return [
        st for st in policy["Statement"]
        if st.get("Effect") == effect
        and any(fnmatchcase(action.lower(), a.lower()) for a in as_list(st.get("Action", [])))
        and any(fnmatchcase(resource, r) for r in as_list(st.get("Resource", [])))
    ]


def allows(policy, action, resource):
    """True when an Allow statement grants `action` on `resource` and no
    unconditional Deny refuses it."""
    denied = any("Condition" not in st for st in matching(policy, "Deny", action, resource))
    return bool(matching(policy, "Allow", action, resource)) and not denied


def allows_untagged(policy, action, resource, environment):
    """allows(), for a resource that carries none of this stack's tags (another
    project's): an Allow conditioned on aws:ResourceTag Environment/Project =
    its own cannot match it."""
    untagged = [st for st in policy["Statement"]
                if not own_tags(st.get("Condition", {}), "ResourceTag", environment)]
    return allows({"Statement": untagged}, action, resource)


TAG_KEY = re.compile(r"(?:aws|secretsmanager):ResourceTag/(.+)")


def tag_conditions_hold(cond, tags):
    """Whether the resource-tag conditions of a statement hold for a resource
    carrying `tags`. Other conditions are taken as met, which errs towards
    finding an Allow; a negated or unknown operator on a tag fails the check."""
    for op, entries in cond.items():
        for key, wanted in entries.items():
            m = TAG_KEY.fullmatch(key)
            if not m:
                continue
            value = tags.get(m.group(1))
            if op == "StringEquals":
                ok = value in as_list(wanted)
            elif op == "StringLike":
                ok = value is not None and any(fnmatchcase(value, w) for w in as_list(wanted))
            elif op == "Null":
                ok = (value is None) == (str(wanted).lower() == "true")
            else:
                ok = False
            if not ok:
                return False
    return True


def allows_tagged(policy, action, resource, tags):
    """allows(), evaluating resource-tag conditions against `tags`."""
    granted = any(tag_conditions_hold(st.get("Condition", {}), tags)
                  for st in matching(policy, "Allow", action, resource))
    denied = any(tag_conditions_hold(st.get("Condition", {}), tags) if "Condition" in st else True
                 for st in matching(policy, "Deny", action, resource))
    return granted and not denied


def denies(policy, action, resource):
    return any("Condition" not in st for st in matching(policy, "Deny", action, resource))


def allows_existing(policy, action, resource, tags):
    """allows_tagged(), for an existing resource a create names (the VPC a
    subnet goes into): EC2 puts aws:RequestTag and aws:TagKeys in the request
    context only for the resource being created (Service Authorization
    Reference: CreateSubnet's vpc takes only aws:ResourceTag), so a statement
    conditioned on them cannot grant it."""
    usable = [st for st in policy["Statement"]
              if not any(k.startswith(("aws:RequestTag/", "aws:TagKeys"))
                         for entries in st.get("Condition", {}).values() for k in entries)]
    return allows_tagged({"Statement": usable}, action, resource, tags)


def sample_arns(env_name):
    """One ARN per kind of resource the stack of `env_name` owns."""
    p = f"<PREFIX>-{env_name}"
    return {
        "state": f"{STATE_BUCKET}/<PREFIX>/{env_name}/terraform.tfstate",
        "bucket": f"arn:aws:s3:::{p}-data",
        "object": f"arn:aws:s3:::{p}-data/avatar/x.png",
        "eb-version": f"{EB_BUCKET}/{p}/app-1.zip",
        "rds": f"arn:aws:rds:us-east-1:<ACCOUNT_ID>:db:{p}-database",
        "cache": f"arn:aws:elasticache:us-east-1:<ACCOUNT_ID>:serverlesscache:{p}-redis",
        "eb-app": f"arn:aws:elasticbeanstalk:us-east-1:<ACCOUNT_ID>:application/{p}",
        "eb-env": f"arn:aws:elasticbeanstalk:us-east-1:<ACCOUNT_ID>:environment/{p}/{p}-env",
        "role": f"arn:aws:iam::<ACCOUNT_ID>:role/{p}-eb-instance-role",
        "param": f"arn:aws:ssm:us-east-1:<ACCOUNT_ID>:parameter/{p}/DJANGO_SECRET_KEY",
        "secret": f"arn:aws:secretsmanager:us-east-1:<ACCOUNT_ID>:secret:{p}/app-AbCdEf",
    }


# The master user secret RDS creates for a database (manage_master_user_password).
RDS_SECRET = "arn:aws:secretsmanager:us-east-1:<ACCOUNT_ID>:secret:rds!db-0123abcd-AbCdEf"
# Calls that write, restore, destroy or read a secret's value.
# Calls that write, restore, destroy or read a secret's value, or change who
# may (resource policy), when it changes (rotation), where it lives
# (replication) or how it is tagged (tags can feed conditions).
SECRET_VALUE_CALLS = ("secretsmanager:CreateSecret", "secretsmanager:PutSecretValue", "secretsmanager:UpdateSecret",
                      "secretsmanager:RestoreSecret", "secretsmanager:DeleteSecret", "secretsmanager:GetSecretValue",
                      "secretsmanager:UpdateSecretVersionStage", "secretsmanager:ReplicateSecretToRegions",
                      "secretsmanager:RotateSecret", "secretsmanager:CancelRotateSecret",
                      "secretsmanager:PutResourcePolicy", "secretsmanager:DeleteResourcePolicy",
                      "secretsmanager:TagResource", "secretsmanager:UntagResource",
                      "secretsmanager:StopReplicationToReplica", "secretsmanager:RemoveRegionsFromReplication")
# RDS tags the master user secret with the database it belongs to. An
# rds!db-* name says nothing about the owner: the tag is the only scope.
RDS_SECRET_TAG = "aws:rds:primaryDBInstanceArn"


def rds_db_tag(owner):
    return {RDS_SECRET_TAG: f"arn:aws:rds:us-east-1:<ACCOUNT_ID>:db:{owner}-database"}


# IAM actions that accept the iam:PermissionsBoundary condition key: every one
# of them must require this environment's boundary.
BOUNDARY_KEYED = {"iam:CreateRole", "iam:PutRolePermissionsBoundary", "iam:AttachRolePolicy",
                  "iam:DetachRolePolicy", "iam:PutRolePolicy", "iam:DeleteRolePolicy"}
# Service-wide actions a boundary may allow on every resource, and why: the EB
# service role's managed updates and `eb deploy` drive these on resources EB
# names itself (awseb-e-*), so they cannot be scoped by name; the
# Environment / live-tag conditions still exclude the other environment and
# the live deployment.
BOUNDARY_WILDCARDS_ON_ANY_RESOURCE = {"ec2:*", "autoscaling:*", "elasticloadbalancing:*", "cloudformation:*"}


# --- Tag scoping (ABAC) rules for statements on Resource "*" ------------------
# A negated tag condition passes for an untagged resource, and the hand-built
# live resources carry no Environment/Project tags: conditions must name the
# own environment positively. aws:RequestTag says nothing about WHICH existing
# resource is acted on, so it is enough only for actions that create one;
# tagging actions could pull a live resource into the environment, so they
# need both, plus a limit on the tag keys.
TAGGING_ACTIONS = {
    "ec2:CreateTags", "elasticloadbalancing:AddTags", "autoscaling:CreateOrUpdateTags", "cloudfront:TagResource",
    "acm:AddTagsToCertificate", "cloudformation:TagResource", "cloudwatch:TagResource",
}
# Tag-on-create: the service authorises the tagging call for a resource that
# does not exist yet, and names the creating call in this key.
CREATE_ACTION_KEYS = {"ec2:CreateTags": "ec2:CreateAction", "elasticloadbalancing:AddTags": "elasticloadbalancing:CreateAction"}
# The stack's own tag keys, plus those Elastic Beanstalk and CloudFormation
# add to what they create (patterns, for ForAllValues:StringLike).
ALLOWED_TAG_KEYS = {"Environment", "ManagedBy", "Name", "Project", "Purpose", "Tier",
                    "elasticbeanstalk:*", "aws:cloudformation:*"}
CREATING_VERB = re.compile(r"(Create|Run|Allocate|Request|Import)")


def own_tags(cond, kind, environment, operators=("StringEquals",)):
    return any(cond.get(op, {}).get(f"aws:{kind}/Environment") == environment
               and cond.get(op, {}).get(f"aws:{kind}/Project") == "<PREFIX>" for op in operators)


def tag_keys_limited(cond):
    keys = [k for op in ("ForAllValues:StringEquals", "ForAllValues:StringLike")
            for k in as_list(cond.get(op, {}).get("aws:TagKeys", []))]
    return bool(keys) and set(keys) <= ALLOWED_TAG_KEYS


# A boundary limits tag keys once, with this Deny, where an apply policy
# repeats the list in each Allow (the same four lists were 600 of a
# boundary's 6144 characters). The two say the same: an Allow that needs
# every key sent to be in the list (ForAllValues:StringLike), or a Deny when
# any key sent is outside it (ForAnyValue:StringNotLike). Checked with the
# policy simulator: no tags sent and keys inside the list pass; one key
# outside is an explicit deny.
TAG_KEY_DENY_ACTIONS = ["autoscaling:*", "cloudformation:*", "ec2:*", "elasticloadbalancing:*"]


def tag_key_deny(policy):
    """The services whose tag keys `policy` limits with the Deny above."""
    wanted = {"Effect": "Deny", "Action": TAG_KEY_DENY_ACTIONS, "Resource": "*",
              "Condition": {"ForAnyValue:StringNotLike": {"aws:TagKeys": sorted(ALLOWED_TAG_KEYS)}}}
    return {a.split(":")[0] for a in TAG_KEY_DENY_ACTIONS} if wanted in policy["Statement"] else set()


# A service wildcard on own tagged resources also covers calls that take
# data or traffic out of them: an instance's console output, Windows
# password and launch template (user data), an image, snapshot or export of
# it, a mirror of its traffic, a peering of its VPC. No deploy and no
# running application needs them, and the boundaries never allowed them
# (the baseline check refuses a Deny that touches anything they did). Denied
# outright, by short patterns: IAM counts every character of a boundary.
BOUNDARY_DENIED_ACTIONS = ["ec2:CreateI*", "ec2:CreateSn*", "ec2:CreateTr*", "ec2:CreateVpcP*", "ec2:Export*", "ec2:Get*"]
BOUNDARY_DENIED_SAMPLES = (
    "ec2:GetPasswordData", "ec2:GetConsoleOutput", "ec2:GetConsoleScreenshot", "ec2:GetLaunchTemplateData",
    "ec2:CreateImage", "ec2:CreateInstanceExportTask", "ec2:CreateSnapshot", "ec2:CreateSnapshots", "ec2:ExportImage",
    "ec2:CreateTrafficMirrorSession", "ec2:CreateTrafficMirrorTarget", "ec2:CreateVpcPeeringConnection",
)


def tag_scope_problems(st, environment, keys_denied=frozenset()):
    """Why an Allow statement on Resource "*" is not scoped to its own
    environment's tags (empty when it is). `keys_denied`: the services whose
    tag keys the policy limits with a Deny (tag_key_deny)."""
    if st.get("Effect") != "Allow":
        return []
    cond = st.get("Condition", {})
    problems = [f"negated condition {op} fails open on untagged resources" for op in cond if "Not" in op]
    if "*" not in as_list(st.get("Resource", [])):
        return problems
    resource_tag = own_tags(cond, "ResourceTag", environment)
    for action in as_list(st.get("Action", [])):
        service, _, verb = action.partition(":")
        keys_limited = tag_keys_limited(cond) or service in keys_denied
        request_tag = own_tags(cond, "RequestTag", environment) and keys_limited
        if service not in TAG_SCOPED_SERVICES or action in UNTAGGABLE_ACTIONS:
            continue
        if re.match(r"(Describe|Get|List)[A-Za-z]*\*?$", verb) and "*" != verb:
            continue
        covered_tagging = [t for t in TAGGING_ACTIONS if fnmatchcase(t, action)]
        if covered_tagging:
            tag_on_create = all(CREATE_ACTION_KEYS.get(t) and any(CREATE_ACTION_KEYS[t] in c for c in cond.values())
                                for t in covered_tagging)
            both = resource_tag and own_tags(cond, "RequestTag", environment, ("StringEquals", "StringEqualsIfExists")) \
                and keys_limited
            if not (both or (tag_on_create and request_tag)):
                problems.append(f"'{action}' can tag ({', '.join(sorted(covered_tagging))}): needs aws:ResourceTag "
                                f"and aws:RequestTag Environment = {environment}, Project = <PREFIX>, and aws:TagKeys "
                                f"(or, for tag-on-create, the CreateAction key with aws:RequestTag and aws:TagKeys)")
        elif "*" not in verb and CREATING_VERB.match(verb):
            if not (request_tag or resource_tag):
                problems.append(f"'{action}' creates: needs aws:RequestTag Environment = {environment}, "
                                f"Project = <PREFIX> and aws:TagKeys")
        elif not resource_tag:
            problems.append(f"'{action}' on '*' needs aws:ResourceTag Environment = {environment} and Project = <PREFIX>")
    return problems


# Tag-on-create without a CreateAction key: CloudFront's
# CreateDistributionWithTags authorises TagResource on the new distribution,
# and ACM's RequestCertificate AddTagsToCertificate on the new certificate,
# which have no tags yet. The only statements allowed to match on missing tags
# (Null aws:ResourceTag/...): exactly that action on that resource type, with
# both tags absent and its own request tags. Accepted residual (README):
# another project's untagged distribution or certificate matches too.
CF_DISTRIBUTIONS = "arn:aws:cloudfront::<ACCOUNT_ID>:distribution/*"
ACM_CERTIFICATES = "arn:aws:acm:*:<ACCOUNT_ID>:certificate/*"
EB_ALARMS = "arn:aws:cloudwatch:*:<ACCOUNT_ID>:alarm:awseb-*"
UNTAGGED_CREATES = {"cloudfront:TagResource": CF_DISTRIBUTIONS, "acm:AddTagsToCertificate": ACM_CERTIFICATES,
                    "cloudwatch:TagResource": EB_ALARMS}


def untagged_create_ok(st, environment):
    cond = st.get("Condition", {})
    actions = as_list(st.get("Action"))
    return (len(actions) == 1 and actions[0] in UNTAGGED_CREATES
            and as_list(st.get("Resource")) == [UNTAGGED_CREATES[actions[0]]]
            and own_tags(cond, "RequestTag", environment) and tag_keys_limited(cond)
            and cond.get("Null") == {"aws:ResourceTag/Project": "true", "aws:ResourceTag/Environment": "true"})


# Elastic Beanstalk asks CloudFormation about its stack before creating it
# (DescribeStacks on stack/awseb-<environment id>-stack). No stack, no tags:
# read-only calls, on a stack without the environment-id tag that every
# Elastic Beanstalk stack is created with.
EB_STACKS = "arn:aws:cloudformation:*:<ACCOUNT_ID>:stack/awseb-*"
EB_STACK_READS = ["cloudformation:Describe*", "cloudformation:GetTemplate", "cloudformation:List*"]


def stack_not_yet_created_ok(st):
    return (as_list(st.get("Action")) == EB_STACK_READS and as_list(st.get("Resource")) == [EB_STACKS]
            and st.get("Condition") == {"Null": {"aws:ResourceTag/elasticbeanstalk:environment-id": "true"}})


def null_tag_problems(st, environment):
    """An Allow matching on absent resource tags anywhere but the one exception."""
    nulls = [k for k in st.get("Condition", {}).get("Null", {}) if TAG_KEY.fullmatch(k)]
    if st.get("Effect") != "Allow" or not nulls or untagged_create_ok(st, environment) or stack_not_yet_created_ok(st):
        return []
    return [f"an Allow on absent resource tags ({nulls}) is allowed only as {UNTAGGED_CREATES} (action on resource) "
            f"with Null true on both aws:ResourceTag/Project and aws:ResourceTag/Environment"]


_cf = {"Effect": "Allow", "Action": "cloudfront:TagResource", "Resource": CF_DISTRIBUTIONS,
       "Condition": {"StringEquals": {"aws:RequestTag/Environment": "test", "aws:RequestTag/Project": "<PREFIX>"},
                     "Null": {"aws:ResourceTag/Project": "true", "aws:ResourceTag/Environment": "true"},
                     "ForAllValues:StringEquals": {"aws:TagKeys": ["Environment", "Project"]}}}
for label, st, ok in (
    ("CloudFront tag-on-create", _cf, True),
    ("ACM tag-on-create", {**_cf, "Action": "acm:AddTagsToCertificate", "Resource": ACM_CERTIFICATES}, True),
    ("ACM tag-on-create on distributions", {**_cf, "Action": "acm:AddTagsToCertificate"}, False),
    ("both actions in one statement", {**_cf, "Action": ["cloudfront:TagResource", "acm:AddTagsToCertificate"]}, False),
    ("the pattern on ec2:CreateTags", {**_cf, "Action": "ec2:CreateTags", "Resource": "*"}, False),
    ("the pattern on cloudfront:UpdateDistribution", {**_cf, "Action": "cloudfront:UpdateDistribution"}, False),
    ("reads of a stack Elastic Beanstalk has not created yet",
     {"Effect": "Allow", "Action": EB_STACK_READS, "Resource": EB_STACKS,
      "Condition": {"Null": {"aws:ResourceTag/elasticbeanstalk:environment-id": "true"}}}, True),
    ("a write on such a stack",
     {"Effect": "Allow", "Action": EB_STACK_READS + ["cloudformation:DeleteStack"], "Resource": EB_STACKS,
      "Condition": {"Null": {"aws:ResourceTag/elasticbeanstalk:environment-id": "true"}}}, False),
    ("such reads on every stack",
     {"Effect": "Allow", "Action": EB_STACK_READS, "Resource": "arn:aws:cloudformation:*:<ACCOUNT_ID>:stack/*",
      "Condition": {"Null": {"aws:ResourceTag/elasticbeanstalk:environment-id": "true"}}}, False),
    ("only one Null key", {**_cf, "Condition": {**_cf["Condition"], "Null": {"aws:ResourceTag/Project": "true"}}}, False),
):
    check(bool(null_tag_problems(st, "test")) != ok,
          f"null_tag_problems: fixture '{label}' should be {'accepted' if ok else 'refused'}")


# The validator itself: statements that must be refused, and ones it must pass.
_tags = lambda kind, op="StringEquals": {op: {f"aws:{kind}/Environment": "test", f"aws:{kind}/Project": "<PREFIX>"}}
_keys = {"ForAllValues:StringEquals": {"aws:TagKeys": ["Environment", "Project"]}}
for label, st, ok in (
    ("terminate scoped by RequestTag only", {"Effect": "Allow", "Action": "ec2:TerminateInstances", "Resource": "*",
                                              "Condition": {**_tags("RequestTag"), **_keys}}, False),
    ("ec2:* scoped by RequestTag only", {"Effect": "Allow", "Action": "ec2:*", "Resource": "*",
                                         "Condition": {**_tags("RequestTag"), **_keys}}, False),
    ("ec2:* scoped by ResourceTag (covers CreateTags)", {"Effect": "Allow", "Action": "ec2:*", "Resource": "*",
                                                         "Condition": _tags("ResourceTag")}, False),
    ("ec2:Create* by RequestTag (covers CreateTags)", {"Effect": "Allow", "Action": "ec2:Create*", "Resource": "*",
                                                       "Condition": {**_tags("RequestTag"), **_keys}}, False),
    ("CreateTags by ResourceTag only", {"Effect": "Allow", "Action": "ec2:CreateTags", "Resource": "*",
                                        "Condition": _tags("ResourceTag")}, False),
    ("CreateTags without TagKeys", {"Effect": "Allow", "Action": "ec2:CreateTags", "Resource": "*",
                                    "Condition": {"StringEquals": {**_tags("ResourceTag")["StringEquals"],
                                                                   **_tags("RequestTag")["StringEquals"]}}}, False),
    ("RunInstances without TagKeys", {"Effect": "Allow", "Action": "ec2:RunInstances", "Resource": "*",
                                      "Condition": _tags("RequestTag")}, False),
    ("negated tag condition", {"Effect": "Allow", "Action": "ec2:Delete*", "Resource": "*",
                               "Condition": {"StringNotEquals": {"aws:ResourceTag/Environment": "production"}}}, False),
    ("other environment's tags", {"Effect": "Allow", "Action": "ec2:Delete*", "Resource": "*",
                                  "Condition": {"StringEquals": {"aws:ResourceTag/Environment": "production",
                                                                 "aws:ResourceTag/Project": "<PREFIX>"}}}, False),
    ("RunInstances with RequestTag and TagKeys", {"Effect": "Allow", "Action": "ec2:RunInstances", "Resource": "*",
                                                  "Condition": {**_tags("RequestTag"), **_keys}}, True),
    ("ec2:Delete* by ResourceTag", {"Effect": "Allow", "Action": "ec2:Delete*", "Resource": "*",
                                    "Condition": _tags("ResourceTag")}, True),
    ("tag-on-create", {"Effect": "Allow", "Action": "ec2:CreateTags", "Resource": "*",
                       "Condition": {"StringEquals": {**_tags("RequestTag")["StringEquals"],
                                                      "ec2:CreateAction": ["RunInstances"]}, **_keys}}, True),
    ("retag own resource", {"Effect": "Allow", "Action": "ec2:CreateTags", "Resource": "*",
                            "Condition": {**_tags("ResourceTag"), **_tags("RequestTag", "StringEqualsIfExists"), **_keys}}, True),
):
    check(bool(tag_scope_problems(st, "test")) != ok,
          f"tag_scope_problems: fixture '{label}' should be {'accepted' if ok else 'refused'}")
_deny = {"Effect": "Deny", "Action": TAG_KEY_DENY_ACTIONS, "Resource": "*",
         "Condition": {"ForAnyValue:StringNotLike": {"aws:TagKeys": sorted(ALLOWED_TAG_KEYS)}}}
_run = {"Effect": "Allow", "Action": "ec2:RunInstances", "Resource": "*", "Condition": _tags("RequestTag")}
for label, policy_, st, ok in (
    ("RunInstances without TagKeys, keys limited by the Deny", [_deny], _run, True),
    ("the Deny with a longer key list", [{**_deny, "Condition": {"ForAnyValue:StringNotLike": {"aws:TagKeys": [*sorted(ALLOWED_TAG_KEYS), "Owner"]}}}], _run, False),
    ("the Deny on fewer services", [{**_deny, "Action": ["autoscaling:*"]}], _run, False),
    ("the Deny as an Allow", [{**_deny, "Effect": "Allow"}], _run, False),
    ("the Deny does not cover CloudFront", [_deny], {**_run, "Action": "cloudfront:CreateDistribution"}, False),
    ("the Deny does not replace own tags", [_deny], {**_run, "Condition": {}}, False),
):
    check(bool(tag_scope_problems(st, "test", tag_key_deny({"Statement": policy_}))) != ok,
          f"tag_key_deny: fixture '{label}' should be {'accepted' if ok else 'refused'}")


def is_service_wide_write(action):
    verb = action.partition(":")[2]
    return action == "*" or (verb.endswith("*") and not re.match(r"(Describe|Get|List|Check)", verb))


policies = {}
for role, (environment, gh_environment, (ref_operator, ref)) in ROLES.items():
    trust = load_policy(f"{role}-trust")
    statements = trust["Statement"]
    check(len(statements) == 1, f"{role}-trust.json: needs exactly one statement")
    st = statements[0] if statements else {}
    condition = st.get("Condition", {})
    expected_subjects = {f"{repo}:environment:{gh_environment}" for repo in REPO_SUBJECTS}
    check(
        st.get("Effect") == "Allow"
        and st.get("Action") == "sts:AssumeRoleWithWebIdentity"
        and st.get("Principal") == {"Federated": OIDC_ARN},
        f"{role}-trust.json: must allow only sts:AssumeRoleWithWebIdentity from the GitHub OIDC provider",
    )
    check(
        set(condition) <= {"StringEquals", "StringLike"}
        and condition.get("StringEquals", {}).get(f"{OIDC}:aud") == "sts.amazonaws.com",
        f"{role}-trust.json: audience must be sts.amazonaws.com",
    )
    subjects = set(as_list(condition.get("StringEquals", {}).get(f"{OIDC}:sub", [])))
    check(
        subjects == expected_subjects and f"{OIDC}:sub" not in condition.get("StringLike", {}),
        f"{role}-trust.json: subject must be exactly {sorted(expected_subjects)} (StringEquals), "
        f"got {sorted(subjects)}",
    )
    check("pull_request" not in json.dumps(trust), f"{role}-trust.json: must not trust the pull_request subject")
    refs = [r for op in condition.values() for r in as_list(op.get(f"{OIDC}:ref", []))]
    check(
        sorted(as_list(condition.get(ref_operator, {}).get(f"{OIDC}:ref", []))) == sorted(ref)
        and sorted(refs) == sorted(ref),
        f"{role}-trust.json: needs {ref_operator} {OIDC}:ref = {ref} and no other ref, got {refs}",
    )
    check(
        all(r == "refs/heads/test/*" or "*" not in r for r in refs),
        f"{role}-trust.json: a ref wildcard other than refs/heads/test/* (e.g. refs/heads/*) trusts any branch: {refs}",
    )
    # A role's permissions may be split over several managed policies
    # (<role>-<part>.json for each part in ROLE_PARTS); the
    # checks below look at all of them together.
    parts = [load_policy(f"{role}-{part}") for part in ROLE_PARTS[role.split("-")[0]]]
    policies[role] = {"Statement": [st for part in parts for st in part["Statement"]]}

for env_name in ENVIRONMENTS:
    policies[f"boundary-{env_name}"] = load_policy(f"boundary-{env_name}")
check(
    not (set(p.stem for p in IAM.glob("*.json"))
         - {f"{r}-{k}" for r in ROLES for k in ("trust", *ROLE_PARTS[r.split("-")[0]])}
         - {f"boundary-{e}" for e in ENVIRONMENTS}
         - {"policy-check-trust", "policy-check-permissions"}) if IAM.exists() else True,
    "bootstrap/iam/: holds a policy file this check does not know about",
)

# The "IAM policy check" job's role (<PREFIX>-iam-policy-check): the one AWS
# access a pull request gets. It may only call Access Analyzer's
# validate-policy, which sends policy text and reads nothing in the account
# (the action takes no resource, hence "*"), and only from this repository's
# pull requests and its staging and main branches.
POLICY_CHECK_SUBJECTS = {f"{repo}:{what}" for repo in REPO_SUBJECTS
                         for what in ("pull_request", "ref:refs/heads/staging", "ref:refs/heads/main")}
_pc = load_policy("policy-check-permissions")
# The Deny of everything else also caps what a same-account resource policy
# could grant this pull-request-reachable role.
check(_pc["Statement"] == [{"Effect": "Allow", "Action": "access-analyzer:ValidatePolicy", "Resource": "*"},
                           {"Effect": "Deny", "NotAction": "access-analyzer:ValidatePolicy", "Resource": "*"}],
      "policy-check-permissions.json: exactly Allow access-analyzer:ValidatePolicy on *, and Deny NotAction "
      "access-analyzer:ValidatePolicy on *")
_pt = load_policy("policy-check-trust")
check(len(_pt["Statement"]) == 1, "policy-check-trust.json: needs exactly one statement")
_pts = (_pt["Statement"] or [{}])[0]
check(_pts.get("Effect") == "Allow" and _pts.get("Action") == "sts:AssumeRoleWithWebIdentity"
      and _pts.get("Principal") == {"Federated": OIDC_ARN},
      "policy-check-trust.json: must allow only sts:AssumeRoleWithWebIdentity from the GitHub OIDC provider")
check(_pts.get("Condition") == {"StringEquals": {f"{OIDC}:aud": "sts.amazonaws.com",
                                                 f"{OIDC}:sub": sorted(POLICY_CHECK_SUBJECTS)}},
      f"policy-check-trust.json: needs exactly StringEquals aud = sts.amazonaws.com and sub = {sorted(POLICY_CHECK_SUBJECTS)}")
# No apply role (nor a role the stack creates) can change it or its policy.
for name, policy in policies.items():
    for action in ("iam:PutRolePolicy", "iam:AttachRolePolicy", "iam:UpdateAssumeRolePolicy", "iam:DeleteRole", "iam:TagRole"):
        check(not allows(policy, action, "arn:aws:iam::<ACCOUNT_ID>:role/<PREFIX>-iam-policy-check"),
              f"{name}: allows {action} on the policy check's role")

# IAM size limits (characters without whitespace), with the placeholders
# replaced by long real values: a policy that fits only with short ones fails
# at setup time. The prefix is as long as bootstrap/main.tf lets it be: 16
# characters. The prefix is chatbotlab (10, docs/naming.md); 16 leaves room
# for a rename without spending the boundaries' 6144 characters on a
# hypothetical 37-character one (every Deny there repeats it).
PREFIX_MAX = 16
BOUNDARY_HEADROOM = 100
bootstrap_tf = (TERRAFORM / "bootstrap" / "main.tf").read_text()
prefix_rule = re.search(r'regex\("\^\[a-z0-9\]\[a-z0-9-\]\{0,(\d+)\}\$", var\.project_name\)', bootstrap_tf)
check(prefix_rule and int(prefix_rule.group(1)) + 1 == PREFIX_MAX,
      f"bootstrap/main.tf: project_name must be validated to at most {PREFIX_MAX} characters, the length the size check assumes")


def iam_size(path):
    text = json.dumps(json.loads(path.read_text()), separators=(",", ":"))
    return len(text.replace("<PREFIX>", "x" * PREFIX_MAX).replace("<SES_FROM_DOMAIN>", "x" * 30).replace("<SITE_DOMAIN>", "x" * 30)
            .replace("<ZONE_NAME>", "x" * 30).replace("<ZONE_ID>", "x" * 32))


for path in sorted(IAM.glob("*.json")) if IAM.exists() else []:
    # Trust policy: 2048. Everything else is a customer managed policy: 6144.
    limit = 2048 if path.stem.endswith("-trust") else 6144
    check(iam_size(path) <= limit,
          f"bootstrap/iam/{path.name}: {iam_size(path)} characters with a {PREFIX_MAX}-character prefix; the IAM limit is {limit}")
    # A role carries one boundary, so a boundary cannot be split like the
    # apply policies. At the limit, the next missing permission could not be
    # added without a rewrite (production's was 10 characters under it).
    if path.stem.startswith("boundary-"):
        check(iam_size(path) <= limit - BOUNDARY_HEADROOM,
              f"bootstrap/iam/{path.name}: {iam_size(path)} characters; keep {BOUNDARY_HEADROOM} free under the IAM limit of {limit}")

# ARNs IAM accepts. CreatePolicy refused two shapes in bootstrap's first apply
# (MalformedPolicyDocument) that every check above let through: a wildcard
# in the service ("arn:aws:*<PREFIX>-test*": "Resource vendor must be fully
# qualified and cannot contain regexes") and an IAM ARN without a resource
# type ("arn:aws:iam::*:*/<PREFIX>-test-*"). The types are the error's list.
IAM_RESOURCE_TYPES = ("user/", "federated-user/", "role/", "group/", "instance-profile/", "mfa/",
                      "server-certificate/", "policy/", "sms-mfa/", "saml-provider/", "oidc-provider/",
                      "report/", "access-report/", "role-template/")


def arn_problem(arn):
    """Why IAM would refuse `arn` in a Resource, or None."""
    if arn == "*":
        return None
    parts = arn.split(":", 5)
    if len(parts) >= 3 and (not parts[2] or re.search(r"[*?]", parts[1] + parts[2])):
        return f"'{arn}': partition and service must be spelled out, without a wildcard"
    if len(parts) < 6 or parts[0] != "arn":
        return f"'{arn}' is not arn:partition:service:region:account:resource"
    if parts[2] == "iam" and parts[5] not in ("*", "root") and not parts[5].startswith(IAM_RESOURCE_TYPES):
        return f"'{arn}': an IAM resource is '*', root or starts with a type ({', '.join(IAM_RESOURCE_TYPES)})"
    return None


for label, arn, ok in (
    ("service wildcard", "arn:aws:*<PREFIX>-test*", False),
    ("partial service wildcard", "arn:aws:s*:::<PREFIX>-test-*", False),
    ("IAM without a resource type", "arn:aws:iam::*:*/<PREFIX>-test-*", False),
    ("too few fields", "arn:aws:s3:<PREFIX>-test-*", False),
    ("IAM role", "arn:aws:iam::*:role/<PREFIX>-test-*", True),
    ("S3 bucket", "arn:aws:s3:::<PREFIX>-test-*", True),
    ("resource-type wildcard elsewhere", "arn:aws:rds:*:*:*:<PREFIX>-test-*", True),
):
    check((arn_problem(arn) is None) == ok, f"arn_problem: fixture '{label}' should be {'accepted' if ok else 'refused'}")

# Not IAM actions (Access Analyzer INVALID_ACTION). CreatePolicy accepts them
# and they grant nothing: CreateDistributionWithTags is authorised as
# CreateDistribution plus TagResource, Converse as InvokeModel.
NOT_ACTIONS = {"bedrock:Converse*", "cloudfront:CreateDistributionWithTags"}
# The service-linked roles the stack's services create on first use, each
# only for its own service: Auto Scaling and load balancing (Elastic
# Beanstalk's environment), Elastic Beanstalk, RDS, ElastiCache.
SLR_SERVICES = {"autoscaling.amazonaws.com", "elasticbeanstalk.amazonaws.com",
                "elasticloadbalancing.amazonaws.com", "rds.amazonaws.com", "elasticache.amazonaws.com"}

for path in sorted(IAM.glob("*.json")) if IAM.exists() else []:
    for i, st in enumerate(as_list(json.loads(path.read_text())["Statement"])):
        actions = as_list(st.get("Action", []))
        check(not set(actions) & NOT_ACTIONS,
              f"bootstrap/iam/{path.name}: Statement {i}: {sorted(set(actions) & NOT_ACTIONS)} are not IAM actions")
        if st.get("Effect") == "Allow" and any(fnmatchcase("iam:CreateServiceLinkedRole".lower(), a.lower()) for a in actions):
            check(
                actions == ["iam:CreateServiceLinkedRole"]
                and sorted(as_list(st.get("Resource"))) == sorted(f"arn:aws:iam::*:role/aws-service-role/{s}/*" for s in SLR_SERVICES)
                and st.get("Condition") == {"StringEquals": {"iam:AWSServiceName": sorted(SLR_SERVICES)}},
                f"bootstrap/iam/{path.name}: Statement {i}: iam:CreateServiceLinkedRole alone, on "
                f"role/aws-service-role/<service>/* and with iam:AWSServiceName, for exactly {sorted(SLR_SERVICES)}",
            )
        arns = [r for key in ("Resource", "NotResource") for r in as_list(st.get(key, []))]
        arns += as_list(st.get("Principal", {}).get("Federated", [])) if isinstance(st.get("Principal"), dict) else []
        for arn in arns:
            problem = arn_problem(arn)
            check(problem is None, f"bootstrap/iam/{path.name}: Statement {i} ({st.get('Sid', 'no Sid')}): {problem}")

live_statements = {}
for name, policy in policies.items():
    environment = name.rsplit("-", 1)[-1]
    fname = name if name.startswith("boundary") else f"{name}-permissions"
    others = OTHER[environment]
    kind = name.split("-", 1)[0]
    for st in policy["Statement"]:
        check(
            not {"NotAction", "NotResource", "NotPrincipal"} & set(st),
            f"{fname}.json: NotAction/NotResource are too easy to get wrong; list what is allowed",
        )
        if st.get("Effect") != "Allow":
            continue
        for action in as_list(st.get("Action", [])):
            check(action not in ("*", "iam:*"), f"{fname}.json: '{action}' is never allowed")
        for problem in tag_scope_problems(st, environment, tag_key_deny(policy) if kind == "boundary" else frozenset()):
            check(False, f"{fname}.json: {problem}")
        if kind == "boundary":
            check("aws:TagKeys" not in json.dumps(st), f"{fname}.json: tag keys are limited once, by the Deny (tag_key_deny), not in an Allow")
        for problem in null_tag_problems(st, environment):
            check(False, f"{fname}.json: {problem}")

    # Live deployment: denied by name, and by tag where EB names resources
    # unpredictably (instances, security groups, load balancers, Auto Scaling
    # groups, the awseb-e-* CloudFormation stacks).
    missing = sorted(arn for arn in LIVE_SAMPLES if not denies(policy, "*", arn))
    check(not missing, f"{fname}.json: must deny everything on the live resources; missing {missing}")
    if kind == "boundary":
        for live in LIVE_CERTIFICATES:
            check(not matching(policy, "Allow", "acm:DeleteCertificate", live),
                  f"{fname}.json: must allow no ACM change on the live certificate {live}")
    tag_denies = [
        st for st in policy["Statement"]
        if st.get("Effect") == "Deny" and as_list(st.get("Action")) == ["*"] and as_list(st.get("Resource")) == ["*"]
        and set(as_list(st.get("Condition", {}).get("StringEquals", {})
                        .get("aws:ResourceTag/elasticbeanstalk:environment-name", []))) == LIVE_EB_ENVIRONMENTS
    ]
    check(tag_denies, f"{fname}.json: must deny everything tagged with a live elasticbeanstalk:environment-name")
    live_statements[name] = sorted(
        json.dumps(st, sort_keys=True) for st in policy["Statement"]
        if st.get("Sid") in ("DenyHandBuiltLiveDeployment", "DenyHandBuiltLiveEnvironmentResources",
                             "DenyOidcProviderChanges")
    )

    # The shared OIDC provider: readable, never writable.
    for action in OIDC_WRITES:
        check(not matching(policy, "Allow", action, OIDC_ARN),
              f"{fname}.json: no statement may allow {action} on the OIDC provider (even if a Deny overrides it)")
        check(denies(policy, action, OIDC_ARN), f"{fname}.json: must explicitly deny {action}")

    # The other environment: the Terraform roles are denied it by name and by
    # tag. The boundary (size-limited to 6144 characters) instead allows
    # nothing that names it: every Allow there is scoped to its own names or
    # its own Environment tag.
    for other in others:
        if kind == "boundary":
            for what, arn in sample_arns(other).items():
                named = [r for st in policy["Statement"] if st.get("Effect") == "Allow"
                         for r in as_list(st.get("Resource", [])) if r != "*" and fnmatchcase(arn, r)]
                check(not named, f"{fname}.json: an Allow reaches the {other} {what} ({arn}) through {named}")
        if kind == "boundary" and other == "staging":
            continue  # retired: positive scoping above is enough for the boundary
        # A boundary (6144 characters at most) that allows nothing but
        # metadata reads (Describe/List) in a service needs no Deny there: its
        # implicit deny already caps every change and every data read.
        allowed_services = {a.split(":")[0] for st in policy["Statement"] if st.get("Effect") == "Allow"
                            for a in as_list(st.get("Action", []))
                            if not re.match(r"[\w-]+:(Describe|List)", a)}
        if True:
            for what, arn in sample_arns(other).items():
                if kind == "boundary" and arn.split(":")[2] not in allowed_services:
                    continue
                for action in ("s3:GetObject", "s3:PutObject"):
                    check(denies(policy, action, arn), f"{fname}.json: must deny {action} on the {other} {what} ({arn})")
            check(
                any(st.get("Effect") == "Deny" and as_list(st.get("Action")) == ["*"] and as_list(st.get("Resource")) == ["*"]
                    and other in as_list(st.get("Condition", {}).get("StringEquals", {}).get("aws:ResourceTag/Environment", []))
                    and set(st.get("Condition", {})) == {"StringEquals"}
                    and set(st["Condition"]["StringEquals"]) == {"aws:ResourceTag/Environment"}
                    for st in policy["Statement"]),
                f"{fname}.json: must deny everything tagged Environment={other}",
            )

    # Other projects in the account: nothing reaches them.
    samples = OTHER_PROJECT_SAMPLES + other_project_samples(environment)
    if kind == "boundary":
        # Known limit: no room in the boundary for a tag scope on subnets and
        # security groups (the apply roles have one).
        samples = [x for x in samples if not x[1].endswith(("sg-meetlab-db", "subnet-meetlab"))]
    # Every Elastic Beanstalk stack carries its environment id as a tag (seen
    # on all six in the account, 2026-11-30).
    for action, arn in samples:
        reached = (allows_tagged(policy, action, arn, {"elasticbeanstalk:environment-id": "e-meet123"})
                   if ":stack/awseb-" in arn else allows_untagged(policy, action, arn, environment))
        check(not reached,
              f"{fname}.json: must not allow {action} on another project's {arn}")

    for st in policy["Statement"]:
        if st.get("Effect") != "Allow":
            continue
        cond = st.get("Condition", {})
        tagged = own_tags(cond, "ResourceTag", environment) or own_tags(cond, "RequestTag", environment)
        actions = as_list(st.get("Action", []))
        if as_list(st.get("Resource")) == ["*"] and not tagged:
            extra = sorted(set(actions) - STAR_ALLOWLIST)
            check(not extra, f"{fname}.json: unconditioned Allow on '*' outside the allowlist: {extra}")
        if "*" not in as_list(st.get("Resource", [])):
            tagging = [a for a in actions if any(fnmatchcase(t, a) for t in TAGGING_ACTIONS)]
            # ElastiCache's own tag on the endpoint it creates: one key, only
            # inside CreateVpcEndpoint, only via the service (no retagging).
            elasticache_tag = (cond.get("Bool") == {"aws:ViaAWSService": "true"}
                               and cond.get("StringEquals", {}).get("ec2:CreateAction") == "CreateVpcEndpoint"
                               and cond.get("ForAllValues:StringEquals") == {"aws:TagKeys": ["AmazonElastiCacheManaged"]})
            untagged_only = untagged_create_ok(st, environment)
            check(not tagging or elasticache_tag
                  or ((own_tags(cond, "ResourceTag", environment) or untagged_only) and tag_keys_limited(cond)),
                  f"{fname}.json: {tagging} on named resources needs own aws:ResourceTag (or own aws:RequestTag on a "
                  f"distribution with no Project or Environment tag) and aws:TagKeys conditions")
        for a in actions:
            check(not DISTRIBUTION_WRITE.search(a) or tagged,
                  f"{fname}.json: {a} may only be allowed tag-scoped to Environment={environment}")
        for r in as_list(st.get("Resource", [])):
            if r.endswith(("::image/*", "::snapshot/*")):
                check(cond.get("StringEquals", {}).get("ec2:Owner") == "amazon",
                      f"{fname}.json: {r} needs StringEquals ec2:Owner = amazon (no other project's AMIs or snapshots)")

    # The test stack must not send real email: SES sends are explicitly denied
    # to the test apply role and to every role the test stack creates (its
    # boundary), and no test policy allows them. Production's boundary allows
    # sending from the configured domain only.
    for action in SES_SENDS:
        if environment == "test":
            check(denies(policy, action, SES_IDENTITY) and denies(policy, action, "*"),
                  f"{fname}.json: must explicitly deny {action} (the test stack sends no real email)")
            check(not matching(policy, "Allow", action, SES_IDENTITY),
                  f"{fname}.json: no statement may allow {action} in the test stack")

    if kind == "apply":
        # A first CloudFront create (CreateDistributionWithTags) also needs
        # TagResource on the new, untagged distribution. Accepted residual
        # (README): another project's untagged distribution could be tagged
        # this way too. A tagged one (another project's), and the live ones, cannot.
        _new = "arn:aws:cloudfront::<ACCOUNT_ID>:distribution/ENEW"
        check(allows_tagged(policy, "cloudfront:TagResource", _new, {}),
              f"{fname}.json: must allow cloudfront:TagResource on a new (untagged) distribution, with its own tags")
        check(not allows_tagged(policy, "cloudfront:TagResource", _new, {"Project": "meetlab"}),
              f"{fname}.json: must not allow cloudfront:TagResource on another project's tagged distribution")
        for live in [a for a in LIVE_SAMPLES if ":distribution/" in a]:
            check(denies(policy, "cloudfront:TagResource", live), f"{fname}.json: must deny cloudfront:TagResource on {live}")
        # A deleted distribution has no tags, so a read allowed only by tag
        # answers 403, not 404; Terraform then cannot drop it from the state
        # and every later plan stops (the test destroy of 2026-12-04). The
        # one read Terraform makes is allowed without a tag. Decision
        # (README): it returns any distribution's settings; no secret is
        # kept there (no origin custom headers). Writes stay tag-scoped.
        _gone = "arn:aws:cloudfront::<ACCOUNT_ID>:distribution/EGONE"
        check(allows_untagged(policy, "cloudfront:GetDistribution", _gone, environment),
              f"{fname}.json: must allow cloudfront:GetDistribution on a deleted (untagged) distribution")
        # Exactly that read: every CloudFront action a statement with no
        # condition grants on a distribution. One more (UntagResource,
        # CreateInvalidation) would reach other projects' distributions.
        _open = {a for st in policy["Statement"]
                 if st.get("Effect") == "Allow" and "Condition" not in st
                 and any(fnmatchcase(_gone, r) for r in as_list(st.get("Resource", [])))
                 for a in as_list(st.get("Action", [])) if a.lower().startswith("cloudfront:")}
        check(_open == {"cloudfront:GetDistribution", "cloudfront:List*"} | (UNTAGGABLE_ACTIONS - {"cloudwatch:PutMetricData"}),
              f"{fname}.json: with no condition, a distribution may only be read (GetDistribution, List*), found {sorted(_open)}")
        # RequestCertificate with tags (default_tags) authorises
        # acm:AddTagsToCertificate on the new certificate, which has no tags
        # yet: the same pattern and the same accepted residual as CloudFront.
        _cert = "arn:aws:acm:us-east-1:<ACCOUNT_ID>:certificate/0a1b2c3d"
        check(allows_tagged(policy, "acm:AddTagsToCertificate", _cert, {}),
              f"{fname}.json: must allow acm:AddTagsToCertificate on a new (untagged) certificate, with its own tags")
        check(not allows_tagged(policy, "acm:AddTagsToCertificate", _cert, {"Project": "meetlab"}),
              f"{fname}.json: must not allow acm:AddTagsToCertificate on another project's tagged certificate")
        for live in LIVE_CERTIFICATES:
            for action in ("acm:AddTagsToCertificate", "acm:DeleteCertificate", "acm:RemoveTagsFromCertificate",
                           "acm:UpdateCertificateOptions"):
                check(denies(policy, action, live), f"{fname}.json: must deny {action} on the live certificate {live}")

        # Every call the AWS provider (v6.43.0) makes on plan and refresh, for
        # every data source and resource in infra/terraform/*.tf (both
        # environments, migration_window and WAF included). A missing one
        # fails the first plan, as ec2:GetManagedPrefixListEntries did
        # (data.aws_ec2_managed_prefix_list.cloudfront, an AWS-managed list).
        own, own_tags_ = sample_arns(environment), {"Project": "<PREFIX>", "Environment": environment}
        p, a = f"<PREFIX>-{environment}", "<ACCOUNT_ID>"
        rds_ = lambda r: f"arn:aws:rds:us-east-1:{a}:{r}"
        plan_reads = [
            ("sts:GetCallerIdentity", "*"),
            ("s3:GetObject", own["state"]),
            ("route53:ListHostedZones", "*"),
            *((x, "arn:aws:route53:::hostedzone/<ZONE_ID>") for x in ("route53:GetHostedZone", "route53:ListResourceRecordSets", "route53:ListTagsForResource")),
            ("route53:GetChange", "arn:aws:route53:::change/C0123"),
            ("ec2:DescribeManagedPrefixLists", "*"),
            ("ec2:GetManagedPrefixListEntries", "arn:aws:ec2:us-east-1:aws:prefix-list/pl-3b927c52"),
            *((f"ec2:Describe{x}", "*") for x in ("Vpcs", "VpcAttribute", "Subnets", "RouteTables", "NetworkAcls",
                                                  "SecurityGroups", "SecurityGroupRules", "InternetGateways",
                                                  "NetworkInterfaces", "VpcEndpoints")),
            *((x, f"arn:aws:acm:us-east-1:{a}:certificate/0a1b2c3d") for x in ("acm:DescribeCertificate", "acm:ListTagsForCertificate")),
            *((x, own["cache"]) for x in ("elasticache:DescribeServerlessCaches", "elasticache:ListTagsForResource")),
            ("cloudfront:GetOriginAccessControl", f"arn:aws:cloudfront::{a}:origin-access-control/E1OAC"),
            *((x, f"arn:aws:cloudfront::{a}:function/{p}-spa-router") for x in ("cloudfront:DescribeFunction", "cloudfront:GetFunction")),
            *((x, f"arn:aws:cloudfront::{a}:distribution/EOWN") for x in ("cloudfront:GetDistribution", "cloudfront:ListTagsForResource")),
            *((x, f"arn:aws:s3:::{p}-{b}") for b in ("frontend", "data") for x in (
                "s3:ListBucket", "s3:GetBucketPolicy", "s3:GetBucketAcl", "s3:GetBucketCORS", "s3:GetBucketWebsite",
                "s3:GetBucketVersioning", "s3:GetAccelerateConfiguration", "s3:GetBucketRequestPayment",
                "s3:GetBucketLogging", "s3:GetLifecycleConfiguration", "s3:GetReplicationConfiguration",
                "s3:GetEncryptionConfiguration", "s3:GetBucketObjectLockConfiguration", "s3:GetBucketTagging",
                "s3:GetBucketPublicAccessBlock")),
            ("elasticbeanstalk:ListAvailableSolutionStacks",
             "arn:aws:elasticbeanstalk:us-east-1::solutionstack/64bit Amazon Linux 2023 v4.7.0 running Docker"),
            *((x, own["eb-app"]) for x in ("elasticbeanstalk:DescribeApplications", "elasticbeanstalk:ListTagsForResource")),
            *((f"elasticbeanstalk:{x}", own["eb-env"]) for x in ("DescribeEnvironments", "DescribeConfigurationSettings",
                                                               "DescribeEnvironmentResources", "DescribeEvents", "ListTagsForResource")),
            *((x, rds_(f"pg:{p}-{g}")) for g in ("mysql84", "migration-source-mysql80") for x in (
                "rds:DescribeDBParameterGroups", "rds:DescribeDBParameters", "rds:ListTagsForResource")),
            ("rds:DescribeDBSubnetGroups", rds_(f"subgrp:{p}-database-subnet-group")),
            *(("rds:DescribeDBInstances", rds_(f"db:{p}-{d}")) for d in ("database", "migration-source")),
            ("rds:DescribeDBSnapshots", rds_(f"snapshot:{p}-migration-source-20261201-1000")),
            *((f"iam:{x}", own["role"]) for x in ("GetRole", "ListRolePolicies", "GetRolePolicy", "ListAttachedRolePolicies",
                                                 "ListInstanceProfilesForRole", "ListRoleTags")),
            *((f"iam:{x}", f"arn:aws:iam::{a}:instance-profile/{p}-eb-instance-profile")
              for x in ("GetInstanceProfile", "ListInstanceProfileTags")),
            *((x, own["secret"]) for x in ("secretsmanager:DescribeSecret", "secretsmanager:GetResourcePolicy")),
            *((x, f"arn:aws:wafv2:us-east-1:{a}:global/webacl/{p}-edge/0a1b") for x in ("wafv2:GetWebACL", "wafv2:ListTagsForResource")),
            ("logs:DescribeLogGroups", "*"),
            ("cloudwatch:DescribeAlarms", "*"),  # CloudFormation reads Elastic Beanstalk's alarms back
            ("logs:ListTagsForResource", f"arn:aws:logs:us-east-1:{a}:log-group:/aws/elasticbeanstalk/{p}-migration-runner"),
        ]
        for action, arn in plan_reads:
            check(allows_tagged(policy, action, arn, own_tags_),
                  f"{fname}.json: a plan reads {action} on {arn}; it must be allowed")
        # ...but never the EC2 reads that return secrets or console contents.
        for action in ("ec2:GetPasswordData", "ec2:GetConsoleOutput", "ec2:GetConsoleScreenshot", "ec2:GetLaunchTemplateData"):
            for arn in ("*", "arn:aws:ec2:us-east-1:<ACCOUNT_ID>:instance/i-0123"):
                check(not matching(policy, "Allow", action, arn), f"{fname}.json: must not allow {action}")

        # ElastiCache Serverless creates its VPC endpoint with the caller's
        # credentials (a forward access session), so the apply role itself
        # needs ec2:*VpcEndpoint*. Without it the first test apply ended in
        # 'create-failed' (CloudTrail: UnauthorizedOperation on
        # ec2:CreateVpcEndpoint, vpc-endpoint/*). The grant mirrors AWS's
        # ElastiCacheServiceRolePolicy: only via an AWS service, and only
        # ElastiCache's own endpoints (its service name, or the
        # AmazonElastiCacheManaged=true tag it adds on create), never
        # another project's.
        _vpce = "arn:aws:ec2:us-east-1:<ACCOUNT_ID>:vpc-endpoint/vpce-0123"
        _svc = ("StringLike", "ec2:VpceServiceName", "com.amazonaws.elasticache.serverless.*")
        _managed = lambda kind: ("StringEquals", f"aws:{kind}/AmazonElastiCacheManaged", "true")
        scope = {"ec2:CreateVpcEndpoint": [_svc], "ec2:DeleteVpcEndpoints": [_svc],
                 "ec2:ModifyVpcEndpoint": [_managed("ResourceTag")],
                 "ec2:CreateTags": [_managed("RequestTag"), ("StringEquals", "ec2:CreateAction", "CreateVpcEndpoint")]}
        scoped = lambda st, needs: (st.get("Condition", {}).get("Bool", {}).get("aws:ViaAWSService") == "true"
                                    and all(st["Condition"].get(op, {}).get(k) == v for op, k, v in needs))
        for action, needs in scope.items():
            check(any(scoped(st, needs) for st in matching(policy, "Allow", action, _vpce)),
                  f"{fname}.json: ElastiCache calls {action} on its endpoint as this role: allow it via an AWS service, scoped by {needs}")
            check(all(scoped(st, needs) for st in matching(policy, "Allow", action, "arn:aws:ec2:us-east-1:<ACCOUNT_ID>:vpc-endpoint/*")
                      if not own_tags(st.get("Condition", {}), "ResourceTag", environment)
                      and not own_tags(st.get("Condition", {}), "RequestTag", environment)),
                  f"{fname}.json: {action} on other VPC endpoints only via an AWS service, scoped by {needs}")
        for res in ("subnet/subnet-0123", "security-group/sg-0123", "vpc/vpc-0123"):
            arn = f"arn:aws:ec2:us-east-1:<ACCOUNT_ID>:{res}"
            check(allows_existing(policy, "ec2:CreateVpcEndpoint", arn, own_tags_),
                  f"{fname}.json: ec2:CreateVpcEndpoint is authorised on its own tagged {res.split('/')[0]}: allow it")
            check(not allows_existing(policy, "ec2:CreateVpcEndpoint", arn, {"Project": "meetlab", "Environment": environment}),
                  f"{fname}.json: must not allow ec2:CreateVpcEndpoint in another project's {res.split('/')[0]}")
        # Elastic Beanstalk creates the environment's launch template without
        # tags (and checks CreateLaunchTemplate itself, untagged), so the
        # second test apply failed on ec2:CreateLaunchTemplate. AWS's standard
        # AdministratorAccess-AWSElasticBeanstalk grants exactly
        # ec2:CreateLaunchTemplate* and ec2:DeleteLaunchTemplate* without a
        # condition; the role mirrors that, on launch templates only.
        _lt = "arn:aws:ec2:us-east-1:<ACCOUNT_ID>:launch-template/lt-0123"
        for action in ("ec2:CreateLaunchTemplate", "ec2:CreateLaunchTemplateVersion",
                       "ec2:DeleteLaunchTemplate", "ec2:DeleteLaunchTemplateVersions"):
            check(allows_existing(policy, action, _lt, {}),
                  f"{fname}.json: Elastic Beanstalk's launch template has no tags: allow {action} on it (as AWS's EB policy does)")
        # Its listeners carry no tags either (CloudFormation's Listener has no
        # Tags property; seen on an existing environment: 0 tags, the target
        # group next to it 6). Create and delete on Elastic Beanstalk's own
        # load balancers (awseb-*), and create only on a load balancer that
        # carries this stack's tags. No ModifyListener: it could forward
        # another environment's traffic elsewhere.
        _lsn = "arn:aws:elasticloadbalancing:us-east-1:<ACCOUNT_ID>:listener/app/awseb--AWSEB-0a1b2c/0123abcd/4567ef01"
        _alb = "arn:aws:elasticloadbalancing:us-east-1:<ACCOUNT_ID>:loadbalancer/app/awseb--AWSEB-0a1b2c/0123abcd"
        for action in ("elasticloadbalancing:CreateListener", "elasticloadbalancing:DeleteListener"):
            check(allows_existing(policy, action, _lsn, {}),
                  f"{fname}.json: Elastic Beanstalk's listener has no tags: allow {action} on it")
            check(not allows_existing(policy, action, _lsn.replace("awseb--AWSEB-0a1b2c", "meetlab-alb"), {}),
                  f"{fname}.json: {action} on untagged listeners only for Elastic Beanstalk's awseb-* load balancers")
        check(not allows_existing(policy, "elasticloadbalancing:ModifyListener", _lsn, {}),
              f"{fname}.json: must not allow elasticloadbalancing:ModifyListener on an untagged listener")
        check(allows_existing(policy, "elasticloadbalancing:CreateListener", _alb, own_tags_),
              f"{fname}.json: CreateListener is authorised on the load balancer too: allow it on its own tagged one")
        for tags in ({}, {"Project": "meetlab", "Environment": environment}):
            check(not allows_existing(policy, "elasticloadbalancing:CreateListener", _alb, tags),
                  f"{fname}.json: must not allow CreateListener on a load balancer tagged {tags}")
        # Its two CloudWatch alarms (awseb-<env>-stack-AWSEBCloudwatchAlarmHigh/Low),
        # as AWS's EB policy grants them (alarm:awseb-*), plus TagResource
        # for the stack tags they carry.
        _alarm = "arn:aws:cloudwatch:us-east-1:<ACCOUNT_ID>:alarm:awseb-e-abc123-stack-AWSEBCloudwatchAlarmHigh-X1"
        for action in ("cloudwatch:PutMetricAlarm", "cloudwatch:DeleteAlarms", "cloudwatch:TagResource"):
            ok = (allows_tagged(policy, action, _alarm, {}) and not allows_tagged(policy, action, _alarm, {"Project": "meetlab"})
                  if action == "cloudwatch:TagResource" else allows_existing(policy, action, _alarm, {}))
            check(ok, f"{fname}.json: Elastic Beanstalk creates {_alarm}: allow {action}"
                      + (" (tag-on-create, own tags only)" if action == "cloudwatch:TagResource" else ""))
            check(not allows(policy, action, "arn:aws:cloudwatch:us-east-1:<ACCOUNT_ID>:alarm:meetlab-cpu"),
                  f"{fname}.json: {action} only on Elastic Beanstalk's awseb-* alarms")
        # Discovery run (2026-11-30): the test stack was built once with AWS's
        # standard AdministratorAccess-AWSElasticBeanstalk attached, and
        # CloudTrail showed the calls only that policy allowed. Granted here,
        # each as narrowly as AWS's policy or narrower.
        # Elastic Beanstalk asks CloudFormation about its awseb-* stack before
        # the stack (and so its tags) exists, and reads its template once it
        # does. Another environment's stack (its metadata holds environment
        # variables) carries the environment-id tag and stays out of reach.
        _stack = "arn:aws:cloudformation:us-east-1:<ACCOUNT_ID>:stack/awseb-e-abc123-stack/0a1b"
        for action in ("cloudformation:DescribeStacks", "cloudformation:DescribeStackResource",
                       "cloudformation:DescribeStackResources", "cloudformation:DescribeStackEvents",
                       "cloudformation:ListStackResources", "cloudformation:GetTemplate"):
            check(allows_existing(policy, action, _stack, {}),
                  f"{fname}.json: Elastic Beanstalk reads its stack before it exists: allow {action} on stack/awseb-*")
            check(allows_existing(policy, action, _stack, {**own_tags_, "elasticbeanstalk:environment-id": "e-abc123"}),
                  f"{fname}.json: must allow {action} on its own tagged Elastic Beanstalk stack")
            check(not allows_existing(policy, action, _stack, {"elasticbeanstalk:environment-id": "e-meet123"}),
                  f"{fname}.json: must not allow {action} on another environment's Elastic Beanstalk stack")
            check(not allows_existing(policy, action, _stack.replace("awseb-e-abc123-stack", "meetlab-network"), {}),
                  f"{fname}.json: {action} without tags only on Elastic Beanstalk's awseb-* stacks")
        for action in ("cloudformation:CreateStack", "cloudformation:UpdateStack", "cloudformation:DeleteStack",
                       "cloudformation:SignalResource"):
            check(not allows_existing(policy, action, _stack, {}),
                  f"{fname}.json: {action} on an awseb-* stack stays scoped to its own tags")
        # It creates and deletes a throwaway launch configuration (eb-*) to
        # check its permissions.
        _lc = "arn:aws:autoscaling:us-east-1:<ACCOUNT_ID>:launchConfiguration:0a1b:launchConfigurationName/eb-test-launch-configuration0123"
        for action in ("autoscaling:CreateLaunchConfiguration", "autoscaling:DeleteLaunchConfiguration"):
            check(allows_existing(policy, action, _lc, {}),
                  f"{fname}.json: Elastic Beanstalk's permission check needs {action} on launchConfigurationName/eb-*")
            check(not allows_existing(policy, action, _lc.replace("/eb-test-", "/meetlab-"), {}),
                  f"{fname}.json: {action} only on Elastic Beanstalk's eb-* launch configurations")
        # Auto Scaling dry-runs RunInstances, without tags, when the group is
        # created from the launch template. As AWS's policy: only with a
        # launch template. The network stays its own (UseOwnNetwork).
        _instance = "arn:aws:ec2:us-east-1:<ACCOUNT_ID>:instance/*"
        _untagged_run = [st for st in matching(policy, "Allow", "ec2:RunInstances", _instance)
                         if not own_tags(st.get("Condition", {}), "RequestTag", environment)]
        check(_untagged_run and all(st.get("Condition", {}).get("ArnLike", {}).get("ec2:LaunchTemplate")
                                    == "arn:aws:ec2:*:<ACCOUNT_ID>:launch-template/*" for st in _untagged_run),
              f"{fname}.json: Auto Scaling's launch check needs ec2:RunInstances on instances without request tags, "
              "and only with a launch template (ArnLike ec2:LaunchTemplate)")
        for res in ("subnet/subnet-0123", "security-group/sg-0123"):
            check(not allows_existing(policy, "ec2:RunInstances", f"arn:aws:ec2:us-east-1:<ACCOUNT_ID>:{res}",
                                      {"Project": "meetlab", "Environment": environment}),
                  f"{fname}.json: must not run instances in another project's {res.split('/')[0]}")
        # The shared bucket. Elastic Beanstalk keeps each environment's files
        # under resources/ (a random environment id, so no name of ours), and
        # rewrites the bucket policy on every create and terminate. The bucket
        # policy only through Elastic Beanstalk, never by the role directly;
        # never the other applications' source bundles; never the live folders.
        _env_file = f"{EB_BUCKET}/resources/environments/e-abc123/_runtime/versions/manifest_1"
        _env_actions = ("s3:GetObject", "s3:GetObjectAcl", "s3:PutObject", "s3:PutObjectAcl", "s3:DeleteObject")
        _direct = {"Statement": [st for st in policy["Statement"] if not via_eb(st)]}
        check(any(via_eb(st) for st in matching(policy, "Allow", "s3:PutBucketPolicy", EB_BUCKET)),
              f"{fname}.json: Elastic Beanstalk needs s3:PutBucketPolicy on {EB_BUCKET}: allow it with aws:CalledVia elasticbeanstalk.amazonaws.com")
        check(not allows(_direct, "s3:PutBucketPolicy", EB_BUCKET),
              f"{fname}.json: s3:PutBucketPolicy on {EB_BUCKET} only through Elastic Beanstalk (aws:CalledVia)")
        # Three updates of the environment were refused s3:GetObjectAcl with
        # the environment folders granted through Elastic Beanstalk only
        # (aws:CalledVia); S3 does not say on which object and CloudTrail does
        # not record object calls. So the object calls are granted directly,
        # as AWS's AdministratorAccess-AWSElasticBeanstalk grants them, but
        # only where Elastic Beanstalk keeps this application's files: the
        # environment folders, the application's own keys and a read of the
        # bucket's marker file.
        for action in _env_actions:
            if action == "s3:PutObjectAcl":
                continue
            check(allows(_direct, action, _env_file),
                  f"{fname}.json: Elastic Beanstalk needs {action} on {_env_file}: allow it without a condition")
            check(allows(_direct, action, own["eb-version"]),
                  f"{fname}.json: must allow {action} on its own application's keys in the elasticbeanstalk bucket")
        # Not the ACL writes: the shared bucket has no public-access block and
        # ACLs are enabled, so a direct s3:PutObjectAcl could make another
        # project's files public. Only through Elastic Beanstalk.
        for arn in (_env_file, own["eb-version"]):
            check(any(via_eb(st) for st in matching(policy, "Allow", "s3:PutObjectAcl", arn)),
                  f"{fname}.json: Elastic Beanstalk needs s3:PutObjectAcl on {arn}: allow it with aws:CalledVia elasticbeanstalk.amazonaws.com")
            check(not allows(_direct, "s3:PutObjectAcl", arn),
                  f"{fname}.json: s3:PutObjectAcl on {arn} only through Elastic Beanstalk (aws:CalledVia)")
        check(not any("elasticbeanstalk" in r or fnmatchcase(f"{EB_BUCKET}/x", r) for st in _direct["Statement"]
                      if st.get("Effect") == "Allow" and any(fnmatchcase("s3:putobjectacl", a.lower()) for a in as_list(st.get("Action", [])))
                      for r in as_list(st["Resource"])),
              f"{fname}.json: s3:PutObjectAcl anywhere in the shared elasticbeanstalk bucket only through Elastic Beanstalk (aws:CalledVia)")
        _marker = f"{EB_BUCKET}/.elasticbeanstalk"
        for action in ("s3:GetObject", "s3:GetObjectAcl"):
            check(allows(_direct, action, _marker), f"{fname}.json: must allow {action} on the bucket's marker file {_marker}")
        for action in ("s3:PutObject", "s3:PutObjectAcl", "s3:DeleteObject"):
            check(not allows(policy, action, _marker), f"{fname}.json: must not allow {action} on the shared marker file {_marker}")
        for st in policy["Statement"]:
            if st.get("Effect") == "Allow" and any("elasticbeanstalk-" in r for r in as_list(st.get("Resource", []))):
                check(not any("*" in a for a in as_list(st.get("Action", []))),
                      f"{fname}.json: {st.get('Sid')}: name each S3 action on the shared elasticbeanstalk bucket (no wildcard)")
        for action in ("s3:DeleteBucket", "s3:DeleteBucketPolicy", "s3:PutBucketAcl", "s3:PutBucketPublicAccessBlock"):
            check(not allows(policy, action, EB_BUCKET), f"{fname}.json: must not allow {action} on the shared elasticbeanstalk bucket")
        # The first update of the environment without AWS's broad policy was
        # still refused s3:GetObjectAcl; S3 does not say on which object. The
        # application's own source bundle had no ACL grant at all: allow the
        # read on the role's own application keys. The shared-bucket grants
        # stay with Elastic Beanstalk by name: aws:ViaAWSService would also
        # let a CloudFormation stack (which the role may create) put any
        # bucket policy.
        check(not allows(_direct, "s3:GetObjectAcl", f"{EB_BUCKET}/meetlab-v2/app.zip"),
              f"{fname}.json: s3:GetObjectAcl only on its own application's keys")
        check(not any(st.get("Condition", {}).get("Bool", {}).get("aws:ViaAWSService") and not st["Condition"].get("StringEquals")
                      and not st["Condition"].get("StringLike") for st in policy["Statement"] if st.get("Effect") == "Allow"),
              f"{fname}.json: aws:ViaAWSService alone admits any AWS service (CloudFormation included): name the service "
              "(aws:CalledVia) or add a second condition")
        for action in ("s3:PutLifecycleConfiguration", "s3:PutBucketVersioning"):
            check(not allows(policy, action, EB_BUCKET), f"{fname}.json: must not allow {action} on the shared elasticbeanstalk bucket")
        check(all(r.startswith("arn:aws:s3:::elasticbeanstalk-*-<ACCOUNT_ID>") for st in policy["Statement"] if via_eb(st)
                  for r in as_list(st["Resource"])),
              f"{fname}.json: grants through Elastic Beanstalk only on this account's elasticbeanstalk-*-<ACCOUNT_ID> bucket")
        # Under resources/ only the environment folders (e-<id>): not the
        # logs of every environment (resources/environments/logs/<kind>/<id>/),
        # saved configurations (resources/templates/) or shared runtime files.
        for key in ("meetlab-v2/app.zip", "twilio-texet/app.zip",
                    "resources/environments/logs/publish/e-other/i-0123/access.log.gz",
                    *(f"resources/environments/logs/deployments/{i}/eb.log" for i in (*LIVE_EB_ENVIRONMENT_IDS, *OTHER_EB_ENVIRONMENT_IDS)),
                    "resources/templates/meetlab-v2/saved", "resources/_runtime/_embedded_extensions/twilio-texet/x"):
            for action in _env_actions:
                check(not allows(policy, action, f"{EB_BUCKET}/{key}"),
                      f"{fname}.json: must not allow {action} on another application's '{key}', even through Elastic Beanstalk")
        # Elastic Beanstalk reads AWS's own files with the caller's
        # permissions when it creates an environment: the sample application
        # and platform files in AWS's buckets
        # elasticbeanstalk-platform-assets-<region> and
        # elasticbeanstalk-env-resources-<region>. Without the read, the test
        # build of 2026-12-05 (UTC) stopped: "Access Denied: S3Bucket=
        # elasticbeanstalk-platform-assets-us-east-1 ... EBSampleApp-Docker.zip".
        # Read only: these are AWS's buckets, not the account's shared one.
        for aws_bucket in ("elasticbeanstalk-platform-assets-us-east-1", "elasticbeanstalk-env-resources-us-east-1"):
            _asset = f"arn:aws:s3:::{aws_bucket}/stalks/eb_docker_amazon_linux_2023_1.0.0/sampleapp/EBSampleApp-Docker.zip"
            for action in ("s3:GetObject", "s3:GetObjectAcl", "s3:GetObjectVersion"):
                check(allows(policy, action, _asset), f"{fname}.json: Elastic Beanstalk needs {action} on AWS's {aws_bucket}")
            for action in ("s3:PutObject", "s3:DeleteObject", "s3:PutObjectAcl"):
                check(not allows(policy, action, _asset), f"{fname}.json: must not allow {action} on AWS's {aws_bucket}")
        # Exactly the three reads on exactly the two buckets: a deny-list of
        # writes would let another action or a bucket-level resource in.
        _assets = [st for st in policy["Statement"] if st.get("Sid") == "ElasticBeanstalkAwsAssets"]
        check(len(_assets) == 1 and "Condition" not in _assets[0]
              and sorted(as_list(_assets[0].get("Action"))) == ["s3:GetObject", "s3:GetObjectAcl", "s3:GetObjectVersion"]
              and sorted(as_list(_assets[0].get("Resource"))) == ["arn:aws:s3:::elasticbeanstalk-env-resources-*/*",
                                                                 "arn:aws:s3:::elasticbeanstalk-platform-assets-*/*"],
              f"{fname}.json: ElasticBeanstalkAwsAssets must be exactly the three object reads on AWS's two buckets")
        # The read of AWS's buckets must not reach the account's shared bucket.
        check(not allows(policy, "s3:GetObject", f"{EB_BUCKET}/twilio-texet/app-1.zip"),
              f"{fname}.json: must not allow s3:GetObject on another application's bundle in the shared bucket")
        # Two keys per folder: a Deny narrowed to one part of it must fail.
        for env_id in (*LIVE_EB_ENVIRONMENT_IDS, *OTHER_EB_ENVIRONMENT_IDS):
            for key in ("_runtime/versions/manifest_1", "x"):
                check(denies(policy, "*", f"{EB_BUCKET}/resources/environments/{env_id}/{key}"),
                      f"{fname}.json: must deny everything in the existing environment folder resources/environments/{env_id}/")
        check(not allows(policy, "ec2:ModifyLaunchTemplate", _lt) or allows_tagged(policy, "ec2:ModifyLaunchTemplate", _lt, own_tags_)
              and not allows_existing(policy, "ec2:ModifyLaunchTemplate", _lt, {}),
              f"{fname}.json: ec2:ModifyLaunchTemplate (default version) stays on its own tagged templates")
        # Calls that take no resource (Service Authorization Reference: no
        # resource type) are granted only by an Allow on "*"; one on a named
        # ARN never matches them.
        for action in ("cloudfront:CreateFunction", "cloudfront:CreateOriginAccessControl"):
            check(allows_existing(policy, action, "*", {}),
                  f"{fname}.json: {action} takes no resource and carries no tags: it needs an Allow on '*' with no tag condition")
        # Creating a subnet, route table or security group is authorised on
        # the VPC too, with its tags only (no aws:RequestTag there).
        _vpc = "arn:aws:ec2:us-east-1:<ACCOUNT_ID>:vpc/vpc-0123"
        for action in ("ec2:CreateSubnet", "ec2:CreateRouteTable", "ec2:CreateSecurityGroup"):
            check(allows_existing(policy, action, _vpc, own_tags_),
                  f"{fname}.json: {action} is authorised on the VPC by its tags: allow it on its own tagged VPC")
            for tags in ({}, {"Project": "meetlab", "Environment": environment}):
                check(not allows_existing(policy, action, _vpc, tags), f"{fname}.json: must not allow {action} in a VPC tagged {tags}")
    if kind == "apply":
        check(not allows(policy, "s3:GetObject", "arn:aws:s3:::someone-elses-bucket/key"),
              f"{fname}.json: must not read objects in buckets that are not its own")
    if kind == "apply":
        own = sample_arns(environment)
        for action in ("s3:GetObject", "s3:PutObject", "s3:DeleteObject"):
            check(allows(policy, action, own["state"]), f"{fname}.json: {action} on its own state must be allowed")
            check(not allows(policy, action, f"{STATE_BUCKET}/<PREFIX>/terraform.tfstate"),
                  f"{fname}.json: {action} on the old project-wide state key must not be allowed")
        check(allows(policy, "elasticbeanstalk:DescribeConfigurationSettings", own["eb-env"]),
              f"{fname}.json: must read its own Elastic Beanstalk environment's settings")
        # A configuration template copies the settings of the environment it
        # is made from, and EB checks that source only through
        # elasticbeanstalk:FromEnvironment. The stack makes none: denied.
        check(denies(policy, "elasticbeanstalk:CreateConfigurationTemplate",
                     f"arn:aws:elasticbeanstalk:us-east-1:<ACCOUNT_ID>:configurationtemplate/<PREFIX>-{environment}/t"),
              f"{fname}.json: must deny elasticbeanstalk:CreateConfigurationTemplate")
        # User data and launch template data can hold secrets. An instance's:
        # readable only on instances tagged with this environment. A launch
        # template's (DescribeLaunchTemplateVersions) has no resource, so no
        # tag condition applies to it: a Deny on aws:ResourceTag never matched
        # (Access Analyzer DENY_WITH_UNSUPPORTED_TAG_CONDITION_KEY_FOR_SERVICE).
        # The stack has no launch template of its own; Elastic Beanstalk's
        # are read by CloudFormation and Auto Scaling on the role's behalf
        # (aws:ViaAWSService), so the role's own calls are denied outright.
        check(any(st.get("Effect") == "Deny" and as_list(st.get("Resource")) == ["*"]
                  and "ec2:DescribeInstanceAttribute" in as_list(st.get("Action"))
                  and st.get("Condition") == {"StringNotEquals": {"aws:ResourceTag/Environment": environment}}
                  for st in policy["Statement"]),
              f"{fname}.json: must deny ec2:DescribeInstanceAttribute unless tagged Environment={environment}")
        check(any(st.get("Effect") == "Deny" and as_list(st.get("Resource")) == ["*"]
                  and sorted(as_list(st.get("Action"))) == sorted(NO_RESOURCE_TAG)
                  and st.get("Condition") == {"Bool": {"aws:ViaAWSService": "false"}}
                  for st in policy["Statement"]),
              f"{fname}.json: must deny its own {sorted(NO_RESOURCE_TAG)} calls (Bool aws:ViaAWSService = false)")
        for st in policy["Statement"]:
            keys = {k for entries in st.get("Condition", {}).values() for k in entries}
            untaggable = set(as_list(st.get("Action", []))) & NO_RESOURCE_TAG
            check(not (untaggable and any(TAG_KEY.fullmatch(k) for k in keys)),
                  f"{fname}.json: {sorted(untaggable)} support no aws:ResourceTag condition; a statement that needs one never applies to them")
        # One state bucket holds both environments' state and production's
        # backups (<PREFIX>/production/backups/). Each role reads and writes
        # only its own <PREFIX>/<env>/, may not create or reconfigure the
        # bucket (bootstrap/ creates it, applied by a person), and may not
        # list another environment's keys.
        if environment == "test":
            check(denies(policy, "s3:GetObject", f"{STATE_BUCKET}/<PREFIX>/production/backups/20261127T000000Z/data/x"),
                  f"{fname}.json: must deny production's backups in the state bucket")
        # Both environments: bootstrap/ creates and configures the bucket.
        for action in ("s3:CreateBucket", "s3:DeleteBucket", "s3:DeleteBucketPolicy", "s3:PutBucketPolicy",
                       "s3:PutBucketVersioning", "s3:PutBucketPublicAccessBlock", "s3:PutEncryptionConfiguration",
                       "s3:PutLifecycleConfiguration", "s3:PutBucketAcl"):
            check(denies(policy, action, STATE_BUCKET) and not matching(policy, "Allow", action, STATE_BUCKET),
                  f"{fname}.json: must deny (and not allow) {action} on the shared state bucket")
        # Production also lists the old project-wide key (the legacy check).
        listable = (["<PREFIX>/test/*", "env:/*"] if environment == "test"
                    else ["<PREFIX>/production/*", "<PREFIX>/terraform.tfstate", "env:/*"])
        check(any(st.get("Effect") == "Deny" and "s3:ListBucket" in as_list(st.get("Action"))
                  and STATE_BUCKET in as_list(st.get("Resource"))
                  and sorted(as_list(st.get("Condition", {}).get("StringNotLike", {}).get("s3:prefix", [])))
                  == sorted(listable)
                  and st["Condition"].get("Null") == {"s3:prefix": "false"}
                  for st in policy["Statement"]),
              f"{fname}.json: must deny s3:ListBucket on the state bucket for any s3:prefix but {listable}")
        # Name-scoped services: its own resources yes, anyone else's no.
        for action, what in (("rds:DeleteDBInstance", "rds"), ("elasticache:DeleteServerlessCache", "cache"),
                             ("elasticbeanstalk:TerminateEnvironment", "eb-env"),
                             ("elasticbeanstalk:DeleteApplication", "eb-app"), ("s3:PutObject", "eb-version"),
                             ("s3:DeleteBucket", "bucket")):
            check(allows(policy, action, own[what]), f"{fname}.json: must allow {action} on its own {what}")
            check(not allows(policy, action, own[what].replace(f"<PREFIX>-{environment}", "someone-else")),
                  f"{fname}.json: {action} must be limited to <PREFIX>-{environment} names")
        # The shared Elastic Beanstalk bucket: only this application's keys.
        for key in ("humanlikebot/app.zip", "resources/environments/logs/publish/e-live/x", "meetlab-v2/app.zip",
                    "1718816789469-backend.zip",
                    *(f"<PREFIX>-{o}/app.zip" for o in others)):
            check(not allows({"Statement": [st for st in policy["Statement"] if not via_eb(st)]}, "s3:PutObject", f"{EB_BUCKET}/{key}"),
                  f"{fname}.json: must not write '{key}' in the shared elasticbeanstalk bucket")
        # IAM: only the actions Terraform needs, only on its own names, only
        # under the boundary, attaching only the EB managed policies.
        for st in policy["Statement"]:
            if st.get("Effect") != "Allow":
                continue
            actions = as_list(st.get("Action", []))
            for action in actions:
                if not action.startswith("iam:") or re.match(r"iam:(Get|List)", action):
                    continue
                check("*" not in action, f"{fname}.json: IAM actions must be named, not '{action}'")
                for resource in as_list(st.get("Resource", [])):
                    check(
                        re.fullmatch(rf"arn:aws:iam::<ACCOUNT_ID>:(role|instance-profile)/<PREFIX>-{environment}-\*", resource)
                        or (action == "iam:CreateServiceLinkedRole" and ":role/aws-service-role/" in resource),
                        f"{fname}.json: {action} may act only on <PREFIX>-{environment}-* roles and instance profiles, not '{resource}'",
                    )
                cond = st.get("Condition", {})
                if action in BOUNDARY_KEYED:
                    check(cond.get("StringEquals", {}).get("iam:PermissionsBoundary") == boundary_arn(environment),
                          f"{fname}.json: {action} needs iam:PermissionsBoundary = {boundary_arn(environment)}")
                check(action != "iam:UpdateAssumeRolePolicy",
                      f"{fname}.json: iam:UpdateAssumeRolePolicy could make a role assumable by anyone; not allowed")
                if action in ("iam:AttachRolePolicy", "iam:DetachRolePolicy"):
                    arns = set(as_list(cond.get("ArnEquals", {}).get("iam:PolicyARN", [])))
                    check(arns and arns <= EB_MANAGED_POLICIES,
                          f"{fname}.json: {action} must be limited to the EB managed policies, got {sorted(arns)}")
                if action == "iam:PassRole":
                    services = set(as_list(cond.get("StringEquals", {}).get("iam:PassedToService", [])))
                    check(services and services <= {"elasticbeanstalk.amazonaws.com", "ec2.amazonaws.com"},
                          f"{fname}.json: iam:PassRole needs iam:PassedToService = EB / EC2")
        # Secrets Manager. The secrets under <PREFIX>-<env>/ are created once by
        # an administrator, out of band; Terraform only looks them up. Any call
        # that can set a value (CreateSecret and UpdateSecret take a
        # SecretString), restore an old one, or destroy one counts as a value
        # write: allowing it would let a workflow on main replace SECRET_KEY
        # (and forge sessions) or an API key. Reading a value is refused too.
        # Each must be explicitly denied, not merely missing.
        for action in ("secretsmanager:DescribeSecret", "secretsmanager:GetResourcePolicy"):
            check(allows(policy, action, own["secret"]), f"{fname}.json: must allow {action} on its own secrets")
            check(not allows(policy, action, own["secret"].replace(f"<PREFIX>-{environment}", "someone-else")),
                  f"{fname}.json: {action} must be limited to <PREFIX>-{environment}/ secrets")
        for action in SECRET_VALUE_CALLS:
            check(not matching(policy, "Allow", action, own["secret"]),
                  f"{fname}.json: must not allow {action} on its own secrets (a value write or read)")
            check(denies(policy, action, own["secret"]),
                  f"{fname}.json: must explicitly deny {action} on <PREFIX>-* secrets")
        # manage_master_user_password: RDS creates and tags rds!db-<id> with
        # the caller's credentials (a forward access session). Only that way:
        # directly, the role could tag or touch any project's RDS secret in the
        # shared account. kms:DescribeKey describes aws/secretsmanager.
        # And only for this environment's database: RDS puts the
        # aws:rds:primaryDBInstanceArn tag on the secret it creates.
        own_db = f"arn:aws:rds:*:<ACCOUNT_ID>:db:<PREFIX>-{environment}-*"
        for action in ("secretsmanager:CreateSecret", "secretsmanager:TagResource"):
            grants = matching(policy, "Allow", action, RDS_SECRET)
            check(grants and all(st.get("Condition") == {"Bool": {"aws:ViaAWSService": "true"},
                                                         "StringLike": {f"aws:RequestTag/{RDS_SECRET_TAG}": own_db}}
                                 for st in grants),
                  f"{fname}.json: {action} on rds!db-* only with Bool aws:ViaAWSService = true (through RDS) and "
                  f"StringLike aws:RequestTag/{RDS_SECRET_TAG} = {own_db}")
        for action in ("secretsmanager:DeleteSecret", "secretsmanager:PutSecretValue", "secretsmanager:UpdateSecret",
                       "secretsmanager:GetSecretValue", "secretsmanager:UntagResource"):
            check(not matching(policy, "Allow", action, RDS_SECRET), f"{fname}.json: must not allow {action} on rds!db-*")
        check(allows(policy, "kms:DescribeKey", "arn:aws:kms:us-east-1:<ACCOUNT_ID>:key/aws-secretsmanager"),
              f"{fname}.json: manage_master_user_password needs kms:DescribeKey (RDS user guide, rds-secrets-manager)")
        check(allows(policy, "iam:CreateRole", own["role"]), f"{fname}.json: must be able to create its own roles")
        check(
            any(st.get("Effect") == "Deny" and "iam:PutRolePermissionsBoundary" in as_list(st.get("Action"))
                and st.get("Condition", {}).get("StringNotEquals", {}).get("iam:PermissionsBoundary") == boundary_arn(environment)
                for st in policy["Statement"]),
            f"{fname}.json: must deny iam:PutRolePermissionsBoundary to any boundary but {boundary_arn(environment)}",
        )
        for action in ("iam:DeleteRolePermissionsBoundary", "iam:CreatePolicyVersion", "iam:DeletePolicy",
                       "iam:SetDefaultPolicyVersion"):
            check(denies(policy, action, boundary_arn(environment)) or denies(policy, action, own["role"]),
                  f"{fname}.json: must deny {action} (the boundary must stay in place)")
        for target in ("role/<PREFIX>-terraform-apply-production", "role/<PREFIX>-terraform-apply-test",
                       "role/aws-elasticbeanstalk-ec2-role", *(f"role/<PREFIX>-{o}-github-actions" for o in others)):
            check(not allows(policy, "iam:PutRolePolicy", f"arn:aws:iam::<ACCOUNT_ID>:{target}"),
                  f"{fname}.json: must not change {target}")
    else:  # boundary: the most any role the stack creates can ever do
        own = sample_arns(environment)
        for action in BOUNDARY_DENIED_SAMPLES:
            check(denies(policy, action, f"arn:aws:ec2:us-east-1:<ACCOUNT_ID>:instance/i-0123"),
                  f"{fname}.json: must deny {action} outright (it takes data or traffic out of the stack's own resources)")
        check({"Effect": "Deny", "Action": BOUNDARY_DENIED_ACTIONS, "Resource": "*"} in policy["Statement"],
              f"{fname}.json: must carry the Deny of {BOUNDARY_DENIED_ACTIONS} on every resource, with no condition")
        check(tag_key_deny(policy), f"{fname}.json: must deny {TAG_KEY_DENY_ACTIONS} with a tag key outside {sorted(ALLOWED_TAG_KEYS)} "
                                    "(ForAnyValue:StringNotLike aws:TagKeys)")
        for st in policy["Statement"]:
            if st.get("Effect") != "Allow":
                continue
            for action in as_list(st.get("Action", [])):
                check(not action.startswith(("sns:", "sqs:")), f"{fname}.json: the stack uses no SNS/SQS; '{action}'")
                if action.endswith(":*") and "*" in as_list(st.get("Resource", [])):
                    check(action in BOUNDARY_WILDCARDS_ON_ANY_RESOURCE,
                          f"{fname}.json: '{action}' on '*' is wider than the stack's roles need")
        # What Elastic Beanstalk names itself (awseb-e-*) is reached by tag.
        # An update drives these services with the caller's permissions, and
        # a list of verbs was one failed deploy per missing verb
        # (autoscaling:SuspendProcesses, cloudformation:GetTemplate). So:
        # every action of the four services, on the stack's own tagged
        # resources only.
        _own_tags = {"Environment": environment, "Project": "<PREFIX>"}
        for action in ("autoscaling:SuspendProcesses", "autoscaling:EnableMetricsCollection", "autoscaling:StartInstanceRefresh",
                       "cloudformation:GetTemplate", "cloudformation:DescribeStackEvents", "cloudformation:CreateChangeSet",
                       "ec2:RebootInstances", "ec2:TerminateInstances", "ec2:DeleteTags",
                       "elasticloadbalancing:ModifyTargetGroupAttributes", "elasticloadbalancing:AddListenerCertificates"):
            _arn = f"arn:aws:{action.split(':')[0]}:us-east-1:<ACCOUNT_ID>:awseb-e-abc123"
            # A call that sends no tags: the tag key Deny does not apply.
            _no_tags_sent = {"Statement": [st for st in policy["Statement"] if "aws:TagKeys" not in json.dumps(st)]}
            check(allows_tagged(_no_tags_sent, action, _arn, _own_tags), f"{fname}.json: must allow {action} on its own tagged resources")
            for label, tags in (("untagged", {}), ("another project's", {"Environment": environment, "Project": "meetlab"}),
                                *((f"the {o} stack's", {"Environment": o, "Project": "<PREFIX>"}) for o in others)):
                check(not allows_tagged(policy, action, _arn, tags), f"{fname}.json: must not allow {action} on {label} resources")
        for action, arn, expected in (
            # The application reads Secrets Manager (its own secrets and the
            # RDS master user secret), and no SSM parameters.
            ("ssm:GetParameter", own["param"], False),
            ("secretsmanager:GetSecretValue", own["secret"], True),
            ("secretsmanager:GetSecretValue", "arn:aws:secretsmanager:us-east-1:<ACCOUNT_ID>:secret:someone-else/x-AbCdEf", False),
            ("secretsmanager:PutSecretValue", own["secret"], False),
            ("secretsmanager:UpdateSecret", own["secret"], False),
            ("ssm:GetParameter", "arn:aws:ssm:us-east-1:<ACCOUNT_ID>:parameter/someone-else/x", False),
            ("ses:SendEmail", SES_IDENTITY, environment == "production"),
            ("ses:SendEmail", "arn:aws:ses:us-east-1:<ACCOUNT_ID>:identity/someone-else.org", False),
            ("s3:GetObject", own["object"], True),
            ("s3:PutObject", own["eb-version"], True),
            ("s3:GetObject", "arn:aws:s3:::someone-elses-bucket/key", False),
            ("s3:PutObject", f"{EB_BUCKET}/someone-else/app.zip", False),
        ):
            check(allows(policy, action, arn) == expected,
                  f"{fname}.json: {action} on {arn} must be {'allowed' if expected else 'refused'}")
        # The RDS master user secrets of every database in the shared account
        # are rds!db-*: only the one tagged with this environment's database.
        # Another environment's, another project's (MeetLab's production
        # database uses one), or an untagged one: refused.
        for owner, expected in ((f"<PREFIX>-{environment}", True),
                                *((f"<PREFIX>-{o}", False) for o in others),
                                ("meetlab-v2-production", False), ("meetlab-v2", False), (None, False)):
            tags = rds_db_tag(owner) if owner else {}
            check(allows_tagged(policy, "secretsmanager:GetSecretValue", RDS_SECRET, tags) == expected,
                  f"{fname}.json: GetSecretValue on an rds!db secret of {owner or 'an untagged database'} "
                  f"must be {'allowed' if expected else 'refused'}")
        check(denies(policy, "s3:GetObject", sample_arns(environment)["state"]),
              f"{fname}.json: must explicitly deny the Terraform state to the roles the stack creates")
        # Elastic Beanstalk's engine on the instance downloads its deployment
        # manifest (resources/environments/e-<id>/_runtime/versions/manifest_*)
        # with the instance role before it installs the proxy, the health
        # agent and the application. The boundary refused that read, so the
        # test environment's instance never served anything (502, "has not
        # sent any data since launch"). Read only: an instance that could
        # write there could replace another environment's deployed files.
        _manifest = f"{EB_BUCKET}/resources/environments/e-abc123/_runtime/versions/manifest_1"
        check(allows(policy, "s3:GetObject", _manifest),
              f"{fname}.json: the instance role must be able to read its deployment manifest ({_manifest})")
        check(not any("Condition" in st for st in matching(policy, "Allow", "s3:GetObject", _manifest)),
              f"{fname}.json: the manifest read must not depend on a condition")
        for action, arn in (("s3:GetObject", f"{EB_BUCKET}/resources/environments/e-abc123/_runtime/_versions/<PREFIX>-{environment}/app-1"),
                            ("elasticbeanstalk:PutInstanceStatistics", own["eb-env"]),
                            ("logs:PutLogEvents", f"arn:aws:logs:us-east-1:<ACCOUNT_ID>:log-group:/aws/elasticbeanstalk/<PREFIX>-{environment}-env/var/log/eb-engine.log:log-stream:i-0123")):
            check(allows(policy, action, arn), f"{fname}.json: the instance role needs {action} on {arn}")
        check(not allows(policy, "logs:PutLogEvents", "arn:aws:logs:us-east-1:<ACCOUNT_ID>:log-group:/aws/elasticbeanstalk/meetlab-v2-env/var/log/eb-engine.log:log-stream:i-0123"),
              f"{fname}.json: roles the stack creates must not write another project's log group")
        for arn in ("arn:aws:s3:::someone-elses-bucket/a/_runtime/versions/manifest_1",
                    "arn:aws:s3:::elasticbeanstalk-us-east-1-999999999999/resources/environments/e-x/_runtime/versions/manifest_1"):
            check(not allows(policy, "s3:GetObject", arn), f"{fname}.json: manifests only in this account's elasticbeanstalk bucket, not {arn}")
        for action in ("s3:PutObject", "s3:DeleteObject", "s3:PutObjectAcl", "s3:GetObjectAcl", "s3:GetObjectVersion",
                       "s3:DeleteObjectVersion", "s3:PutObjectTagging"):
            check(not allows(policy, action, _manifest),
                  f"{fname}.json: roles the stack creates must not {action} in an environment folder")
        for key in ("resources/environments/logs/publish/e-other/i-0123/access.log.gz", "meetlab-v2/app.zip",
                    "resources/_runtime/_embedded_extensions/twilio-texet/x", "backend.zip",
                    # Only the manifests: not the deployed code next to them.
                    "resources/environments/e-other/_runtime/_versions/meetlab-v2/app-1",
                    "resources/environments/e-other/_runtime/_embedded_extensions/meetlab-v2/0a1b",
                    "resources/environments/e-other/anything-else",
                    "resources/environments/e-other/_runtime/versions/other",
                    "resources/environments/e-other/_runtime/manifest_1",
                    "resources/environments/e-other/manifest_1"):
            check(not allows(policy, "s3:GetObject", f"{EB_BUCKET}/{key}"),
                  f"{fname}.json: roles the stack creates must not read '{key}' in the shared elasticbeanstalk bucket")
        for key in ("resources/environments/e-live1/_runtime/_versions/humanlikebot/app-1",
                    *(f"resources/environments/e-abc123/_runtime/_versions/<PREFIX>-{o}/app-1" for o in others if o != "staging")):
            check(denies(policy, "s3:GetObject", f"{EB_BUCKET}/{key}"),
                  f"{fname}.json: must deny the deployed bundle '{key}' (live deployment or other environment)")
        # A version deploy by the stack's deploy role (production.yml:
        # update-environment). Elastic Beanstalk works in the shared bucket
        # with the caller's permissions, and the boundary refused it
        # ("You do not have permission to perform the 's3:GetObjectAcl'
        # action", 2026-12-10, with s3:GetObject* on the bundle already
        # allowed). S3 does not say on which object and CloudTrail does not
        # record object calls, so the boundary allows what the same update
        # used when an administrator ran it, and nothing else in the bucket:
        # - the bucket's settings, read only (CloudTrail: GetBucketPolicy);
        # - the bucket's marker file, read only;
        # - an ACL write on the application's own keys under resources/, and
        #   only through Elastic Beanstalk (aws:CalledVia): every bundle copy
        #   under _runtime/_versions/<application>/ in the bucket carries a
        #   READ grant. Never directly: the bucket has no public-access block,
        #   so a direct s3:PutObjectAcl could make a file public;
        # - the stack's own environment folder, by its id (the update wrote
        #   _runtime/versions/manifest_* there).
        _marker = f"{EB_BUCKET}/.elasticbeanstalk"
        _copy = f"{EB_BUCKET}/resources/environments/e-abc123/_runtime/_versions/<PREFIX>-{environment}/app-1"
        _extensions = f"{EB_BUCKET}/resources/_runtime/_embedded_extensions/<PREFIX>-{environment}/0a1b"
        _direct = {"Statement": [st for st in policy["Statement"] if not via_eb(st)]}
        for action, arn in (("s3:GetBucketPolicy", EB_BUCKET), ("s3:GetBucketLocation", EB_BUCKET), ("s3:ListBucket", EB_BUCKET),
                            ("s3:GetObject", _marker), ("s3:GetObjectAcl", _marker),
                            *((a, k) for k in (_copy, own["eb-version"], _extensions)
                              for a in ("s3:GetObject", "s3:GetObjectAcl", "s3:PutObject", "s3:DeleteObject"))):
            check(allows(_direct, action, arn), f"{fname}.json: a version deploy needs {action} on {arn}")
        check(any(via_eb(st) for st in matching(policy, "Allow", "s3:PutObjectAcl", _copy)),
              f"{fname}.json: Elastic Beanstalk needs s3:PutObjectAcl on {_copy}: allow it with aws:CalledVia elasticbeanstalk.amazonaws.com")
        check(not any(fnmatchcase("s3:putobjectacl", a.lower()) for st in _direct["Statement"] if st.get("Effect") == "Allow"
                      for a in as_list(st["Action"])),
              f"{fname}.json: s3:PutObjectAcl only through Elastic Beanstalk (aws:CalledVia), never directly")
        # The account's bucket only, and the application's keys only where
        # Elastic Beanstalk keeps them: <application>/ and, under resources/,
        # a folder named after the application.
        for key in (f"arn:aws:s3:::elasticbeanstalk-evil/<PREFIX>-{environment}/x",
                    f"arn:aws:s3:::elasticbeanstalk-us-east-1-999999999999/<PREFIX>-{environment}/x",
                    f"arn:aws:s3:::elasticbeanstalk-us-east-1-999999999999/resources/environments/e-abc123/_runtime/_versions/<PREFIX>-{environment}/x",
                    f"{EB_BUCKET}/meetlab-v2/<PREFIX>-{environment}/x"):
            for action in ("s3:GetObject", "s3:GetObjectAcl", "s3:PutObject", "s3:PutObjectAcl", "s3:DeleteObject"):
                check(not allows(policy, action, key), f"{fname}.json: must not allow {action} on {key}")
        for action in ("s3:PutObject", "s3:PutObjectAcl", "s3:DeleteObject"):
            check(not allows(policy, action, _marker), f"{fname}.json: must not allow {action} on the shared marker file")
        for action in ("s3:PutBucketPolicy", "s3:DeleteBucketPolicy", "s3:DeleteBucket", "s3:PutBucketAcl", "s3:PutBucketPublicAccessBlock",
                       "s3:PutBucketOwnershipControls", "s3:PutLifecycleConfiguration", "s3:PutBucketVersioning"):
            check(not allows(policy, action, EB_BUCKET), f"{fname}.json: must not allow {action} on the shared elasticbeanstalk bucket")
        _own_id = OWN_EB_ENVIRONMENT_ID.get(environment)
        _folder = lambda env_id: f"{EB_BUCKET}/resources/environments/{env_id}"
        _env_actions = ("s3:GetObject", "s3:GetObjectAcl", "s3:PutObject", "s3:PutObjectAcl", "s3:DeleteObject")
        if _own_id:
            for key in ("_runtime/versions/manifest_1", "_runtime/immutable_deployment_versions/manifest_1"):
                for action in set(_env_actions) - {"s3:PutObjectAcl"}:
                    check(allows(_direct, action, f"{_folder(_own_id)}/{key}"),
                          f"{fname}.json: a version deploy needs {action} on {key} in its own environment folder {_own_id}")
        # Every other environment's folder, those that exist today and one
        # made later: only the manifest read above. A write there would
        # change the code another site runs.
        for env_id in (*LIVE_EB_ENVIRONMENT_IDS, *OTHER_EB_ENVIRONMENT_IDS, "e-new0000000",
                       *(i for e, i in OWN_EB_ENVIRONMENT_ID.items() if e != environment)):
            for key in ("_runtime/versions/manifest_1", "_runtime/immutable_deployment_versions/manifest_1",
                        "_runtime/_versions/meetlab-v2/app-1", "_runtime/_embedded_extensions/meetlab-v2/0a1b", "x"):
                for action in _env_actions:
                    check(not allows(policy, action, f"{_folder(env_id)}/{key}") or (action, key) == ("s3:GetObject", "_runtime/versions/manifest_1"),
                          f"{fname}.json: must not allow {action} on '{key}' in another environment's folder {env_id}")
        # Exactly these places in the shared bucket, so a later edit cannot
        # widen one quietly: each needs a decision here.
        _shared = {
            f"arn:aws:s3:::elasticbeanstalk-*-<ACCOUNT_ID>/<PREFIX>-{environment}/*": None,  # the application's own keys
            f"arn:aws:s3:::elasticbeanstalk-*-<ACCOUNT_ID>/resources/*/<PREFIX>-{environment}/*": None,  # and its folders under resources/
            "arn:aws:s3:::elasticbeanstalk-*-<ACCOUNT_ID>": None,  # the bucket: bucket actions only apply
            "arn:aws:s3:::elasticbeanstalk-*-<ACCOUNT_ID>/*/_runtime/versions/manifest_*": ["s3:GetObject"],
            "arn:aws:s3:::elasticbeanstalk-*-<ACCOUNT_ID>/.elasticbeanstalk": ["s3:GetObject*"],
            **({f"arn:aws:s3:::elasticbeanstalk-*-<ACCOUNT_ID>/resources/environments/{_own_id}/*": None} if _own_id else {}),
        }
        for st in policy["Statement"]:
            for r in as_list(st.get("Resource", [])) if st.get("Effect") == "Allow" else []:
                if not (r.startswith("arn:aws:s3:::") and ("elasticbeanstalk" in r or fnmatchcase(EB_BUCKET, r)
                                                           or fnmatchcase(f"{EB_BUCKET}/x/y", r))):
                    continue
                check(r in _shared, f"{fname}.json: '{r}' is not a known place in the shared elasticbeanstalk bucket")
                check(_shared.get(r) in (None, as_list(st["Action"])),
                      f"{fname}.json: '{r}' may only be allowed {_shared.get(r)}, in a statement of its own")
        _s3 = sorted({a for st in policy["Statement"] if st.get("Effect") == "Allow" for a in as_list(st["Action"]) if a.startswith("s3:")})
        check(_s3 == ["s3:DeleteObject", "s3:GetBucket*", "s3:GetObject", "s3:GetObject*", "s3:ListBucket", "s3:PutObject", "s3:PutObjectAcl"],
              f"{fname}.json: the S3 actions are object reads, writes and deletes, bucket reads, and the one ACL write; got {_s3}")
        for action in ("iam:CreateRole", "iam:PutRolePolicy", "iam:AttachRolePolicy", "iam:CreatePolicyVersion",
                       "iam:CreateUser", "iam:CreateAccessKey"):
            check(not allows(policy, action, "arn:aws:iam::<ACCOUNT_ID>:role/<PREFIX>-x"),
                  f"{fname}.json: roles the stack creates must not be able to {action}")

check(len({json.dumps(v) for v in live_statements.values()}) == 1 and all(len(v) == 3 for v in live_statements.values()),
      "bootstrap/iam: every policy must carry the same three live/OIDC Deny statements")

# --- A boundary change must take nothing away --------------------------------
# tests/boundary-baseline/ holds both boundaries as they were live in AWS on
# 2026-12-10 (IAM version v4). The roles the production stack created (the
# running application's instance role among them) work under them, so a
# rewrite must still grant every action on every resource they grant. An
# Allow is kept when a new Allow covers its action and resource patterns and
# asks for no condition the old one did not. The Deny statements must stay
# word for word.
#
# Three differences are deliberate, and each is spelled out here:
# - Tag keys. The baseline lists the allowed keys in three Allows; the
#   boundary has one Deny for them (tag_key_deny), which says the same for
#   those three. It also binds the calls the baseline allowed by resource tag
#   alone, and a service wildcard (ec2:*) covers the calls that set tags, so
#   that Allow adds: tags sent, if any, carry the stack's own Environment and
#   Project. So one thing the baseline allows is refused now: a call on an
#   own resource that sends another key or another stack's Environment or
#   Project (ec2:DeleteTags of a key outside the list,
#   cloudformation:UpdateStack with such a tag).
# - The shared bucket is named with the account, and the application's keys
#   by where Elastic Beanstalk keeps them. The baseline's
#   elasticbeanstalk-*/<PREFIX>-<env>/* matched any bucket whose name starts
#   with elasticbeanstalk-, and any key with /<PREFIX>-<env>/ in it. Refused
#   now: such keys in other buckets, and under another top-level folder.
# - A Deny of calls that take data or traffic out (BOUNDARY_DENIED_ACTIONS).
#   It may only name actions the baseline never allowed: taken_away refuses
#   it when one of its patterns can match an action of a baseline Allow.
# - Nothing else: every other Deny stays word for word.
BASELINE = TERRAFORM / "tests" / "boundary-baseline"


def baseline_differences(environment):
    eb = "arn:aws:s3:::elasticbeanstalk-*-<ACCOUNT_ID>"
    return {
        "may_add": {"StringEqualsIfExists": {"aws:RequestTag/Environment": environment, "aws:RequestTag/Project": "<PREFIX>"}},
        "replaced": {f"arn:aws:s3:::elasticbeanstalk-*/<PREFIX>-{environment}/*":
                     [f"{eb}/<PREFIX>-{environment}/*", f"{eb}/resources/*/<PREFIX>-{environment}/*"]},
        "added_denies": [{"Effect": "Deny", "Action": TAG_KEY_DENY_ACTIONS, "Resource": "*",
                          "Condition": {"ForAnyValue:StringNotLike": {"aws:TagKeys": sorted(ALLOWED_TAG_KEYS)}}}],
        "never_allowed": [{"Effect": "Deny", "Action": BOUNDARY_DENIED_ACTIONS, "Resource": "*"}],
    }


def overlap(a, b):
    """Whether two action patterns can match the same action. Exact for a
    name with at most one `*`, at its end, which is all a Deny here may use."""
    a, b = a.lower(), b.lower()
    return fnmatchcase(a.rstrip("*"), b) or fnmatchcase(b.rstrip("*"), a) or covers(a, b) or covers(b, a)


def covers(new, old):
    """Whether IAM pattern `new` matches everything pattern `old` matches. A
    `*` of `old` stands for any text, so only a `*` of `new` can take it."""
    return fnmatchcase(old.replace("*", "\0"), new)


def taken_away(old, new, may_add={}, replaced={}, added_denies=(), never_allowed=()):
    """What `old` grants that `new` does not, and Deny statements that differ.
    `may_add`: the conditions a new Allow may carry that the old one did not.
    `replaced`: an old resource pattern and the narrower ones that stand for it.
    `added_denies`: the Deny statements `new` may have that `old` did not.
    `never_allowed`: more such Deny statements, of actions no Allow of `old` can match."""
    problems = []
    allows_ = [st for st in new["Statement"] if st.get("Effect") == "Allow"]
    for st in old["Statement"]:
        if st.get("Effect") != "Allow":
            continue
        cond = st.get("Condition", {})
        for action in as_list(st["Action"]):
            for resource in [r for old_r in as_list(st["Resource"]) for r in replaced.get(old_r, [old_r])]:
                kept = any(
                    all(value in (cond.get(op, {}).get(key), may_add.get(op, {}).get(key))
                        for op, entries in n.get("Condition", {}).items() for key, value in entries.items())
                    and any(covers(a.lower(), action.lower()) for a in as_list(n["Action"]))
                    and any(covers(r, resource) for r in as_list(n["Resource"]))
                    for n in allows_)
                if not kept:
                    problems.append(f"no longer allows {action} on {resource}")
    denies_ = lambda p: sorted(json.dumps(st, sort_keys=True) for st in p["Statement"] if st.get("Effect") == "Deny")
    for st in never_allowed:
        for action in as_list(st["Action"]):
            if "*" in action[:-1] or "?" in action:
                problems.append(f"the Deny of {action}: only a name, or a name ending in *")
            for was in [a for o in old["Statement"] if o.get("Effect") == "Allow" for a in as_list(o["Action"]) if overlap(action, a)]:
                problems.append(f"the Deny of {action} takes away {was}")
    if denies_(old) != denies_({"Statement": [st for st in new["Statement"] if st not in [*added_denies, *never_allowed]]}):
        problems.append("the Deny statements changed")
    return problems


_old = {"Statement": [
    {"Effect": "Allow", "Action": ["ec2:Delete*", "ec2:Modify*"], "Resource": "*",
     "Condition": {"StringEquals": {"aws:ResourceTag/Environment": "test"}}},
    {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "arn:aws:s3:::<PREFIX>-test-*"},
    {"Effect": "Deny", "Action": "*", "Resource": "arn:aws:s3:::<PREFIX>-production-*"},
    {"Effect": "Allow", "Action": "s3:PutObject", "Resource": "arn:aws:s3:::elasticbeanstalk-*/<PREFIX>-test/*"},
]}
_diff = baseline_differences("test")
_with = lambda i, **change: {"Statement": [{**st, **change} if n == i else st for n, st in enumerate(_old["Statement"])]}
for label, new, ok in (
    ("the same policy", _old, True),
    ("a wider action", _with(0, Action="ec2:*"), True),
    ("a wider resource", _with(1, Resource="arn:aws:s3:::<PREFIX>-*"), True),
    ("a dropped action", _with(0, Action="ec2:Delete*"), False),
    ("a narrower action", _with(1, Action="s3:GetObjectAcl"), False),
    ("a narrower resource", _with(1, Resource="arn:aws:s3:::<PREFIX>-test-data"), False),
    ("an added condition", _with(1, Condition={"Bool": {"aws:ViaAWSService": "true"}}), False),
    ("another tag value", _with(0, Condition={"StringEquals": {"aws:ResourceTag/Environment": "production"}}), False),
    ("a dropped condition", {"Statement": [{k: v for k, v in _old["Statement"][0].items() if k != "Condition"}, *_old["Statement"][1:]]}, True),
    ("a wider action with own request tags", _with(0, Action="ec2:*", Condition={**_old["Statement"][0]["Condition"], **_diff["may_add"]}), True),
    ("the request tags of another environment", _with(0, Condition={**_old["Statement"][0]["Condition"],
                                                                     **baseline_differences("production")["may_add"]}), False),
    ("the tag key Deny", {"Statement": [*_old["Statement"], *_diff["added_denies"]]}, True),
    ("the tag key Deny with fewer keys", {"Statement": [*_old["Statement"], {**_diff["added_denies"][0], "Condition": {
        "ForAnyValue:StringNotLike": {"aws:TagKeys": ["Name"]}}}]}, False),
    ("a Deny of actions never allowed", {"Statement": [*_old["Statement"], {"Effect": "Deny", "Action": ["ec2:Get*", "ec2:CreateTr*"], "Resource": "*"}]}, True),
    ("such a Deny, of an allowed action", {"Statement": [*_old["Statement"], {"Effect": "Deny", "Action": ["ec2:DeleteT*"], "Resource": "*"}]}, False),
    ("such a Deny, wider than an allowed action", {"Statement": [*_old["Statement"], {"Effect": "Deny", "Action": ["ec2:*"], "Resource": "*"}]}, False),
    ("such a Deny, of one allowed name", {"Statement": [*_old["Statement"], {"Effect": "Deny", "Action": ["ec2:ModifyVolume"], "Resource": "*"}]}, False),
    ("such a Deny, with a wildcard inside", {"Statement": [*_old["Statement"], {"Effect": "Deny", "Action": ["ec2:*Password*"], "Resource": "*"}]}, False),
    ("the replaced pattern, both parts", _with(3, Resource=_diff["replaced"]["arn:aws:s3:::elasticbeanstalk-*/<PREFIX>-test/*"]), True),
    ("the replaced pattern, one part", _with(3, Resource=_diff["replaced"]["arn:aws:s3:::elasticbeanstalk-*/<PREFIX>-test/*"][:1]), False),
    ("a wider Deny", _with(2, Resource="*"), False),
    ("an added Deny", {"Statement": [*_old["Statement"], {"Effect": "Deny", "Action": "s3:*", "Resource": "*"}]}, False),
):
    check(bool(taken_away(_old, new, **{**_diff, "never_allowed": [st for st in new["Statement"] if st not in _old["Statement"]
                                                                     and st.get("Effect") == "Deny" and "Condition" not in st
                                                                     and st.get("Action") != "s3:*" and st.get("Resource") == "*"
                                                                     and label.startswith(("a Deny of", "such a Deny"))]})) != ok,
          f"taken_away: fixture '{label}' should be {'accepted' if ok else 'refused'}")

for env_name in ENVIRONMENTS:
    _text = (BASELINE / f"boundary-{env_name}.json").read_text() + (IAM / f"boundary-{env_name}.json").read_text()
    check("?" not in _text, f"boundary-{env_name}.json: covers() does not know the '?' wildcard")
    for problem in taken_away(json.loads((BASELINE / f"boundary-{env_name}.json").read_text()), policies[f"boundary-{env_name}"],
                              **baseline_differences(env_name)):
        check(False, f"boundary-{env_name}.json: {problem} (allowed by the boundary live on 2026-12-10)")

# The boundary is mandatory: no switch turns it off.
for name, text in {**all_workflows, "variables.tf": (TERRAFORM / "variables.tf").read_text()}.items():
    check("use_permissions_boundary" not in text, f"{name}: the permissions boundary must not be optional")
# The setup steps attach every policy file of a role, by its exact name.
_readme = (TERRAFORM / "README.md").read_text()
for role in ROLES:
    parts = ROLE_PARTS[role.split("-")[0]]
    check(f"{len(parts)} customer managed policies" in _readme,
          f"README.md: must say the apply roles carry {len(parts)} customer managed policies")
    for part in parts:
        check(f"bootstrap/iam/{role}-{part}.json" in _readme and f"<PREFIX>-terraform-{role}-{part}" in _readme,
              f"README.md: the setup steps must attach bootstrap/iam/{role}-{part}.json as <PREFIX>-terraform-{role}-{part}")
check(
    "put-role-permissions-boundary" in (TERRAFORM / "README.md").read_text(),
    "README.md: must say to attach the boundary to existing stack roles before granting the apply policy",
)

# --- Bootstrap: a person applies the apply roles (bootstrap/main.tf) ---------
# It renders them from bootstrap/iam/. No workflow may plan or apply it: an
# apply role that could change its own IAM could widen itself.
check('data "aws_iam_openid_connect_provider" "github"' in bootstrap_tf
      and 'resource "aws_iam_openid_connect_provider"' not in bootstrap_tf,
      "bootstrap/main.tf: the GitHub OIDC provider is shared with other projects: a data source, never a resource")
for name, text in all_workflows.items():
    # -chdir=, cd (on the same line or an earlier one) or working-directory:
    # any plan/apply/import/state after a step enters bootstrap/.
    for m in re.finditer(r"(-chdir=|\bcd\s+|working-directory:\s*)\S*bootstrap\b", text):
        rest = text[m.start():].split("\n      - ", 1)[0]
        check(not re.search(r"\bterraform\b[^\n]*\b(plan|apply|import|state|destroy)\b", rest),
              f"{name}: must not plan or apply bootstrap/ (a person does, with administrator credentials)")
check("terraform -chdir=bootstrap test" in all_workflows["ci.yml"],
      "ci.yml: the Terraform test job must run bootstrap's offline tests (terraform -chdir=bootstrap test)")
# Its state sits in the shared state bucket, outside every key an apply role
# (or a role the stack creates, under the boundary) may read or write.
_bootstrap_key = re.search(r'backend "s3" \{[^}]*key\s*=\s*"([^"]+)"[^}]*use_lockfile\s*=\s*true', bootstrap_tf)
check(_bootstrap_key, "bootstrap/main.tf: needs an s3 backend with a fixed key and use_lockfile = true")
for name, policy in policies.items():
    for obj in ([_bootstrap_key.group(1), _bootstrap_key.group(1) + ".tflock"] if _bootstrap_key else []):
        for action in ("s3:GetObject", "s3:GetObjectVersion", "s3:GetObjectAcl", "s3:PutObject", "s3:PutObjectAcl",
                       "s3:DeleteObject", "s3:DeleteObjectVersion", "s3:RestoreObject"):
            check(not allows(policy, action, f"{STATE_BUCKET}/{obj}"),
                  f"{name}: allows {action} on the bootstrap state {obj}")
# Credentials must outlast a first production apply, and may not ask for more
# than the role's max_session_duration (the assume call would fail).
_max_session = re.search(r"max_session_duration\s*=\s*(\d+)", bootstrap_tf)
for name, text in infra_workflows.items():
    _duration = re.search(r"role-duration-seconds:\s*(\d+)", block(text, r"- name: Configure AWS credentials"))
    check(_max_session and _duration and 3600 < int(_duration.group(1)) <= int(_max_session.group(1)),
          f"{name}: Configure AWS credentials needs role-duration-seconds above 3600 and at most the apply "
          "roles' max_session_duration in bootstrap/main.tf")
# The state bucket holds every environment's state and production's backups:
# it may never be destroyed, emptied, unversioned or public. Destroying the
# versioning resource suspends versioning, so each part is prevent_destroy.
def tf_block(text, header):
    start = text.find(header + " {")
    if start < 0:
        return ""
    depth, i = 0, text.index("{", start)
    for j in range(i, len(text)):
        depth += {"{": 1, "}": -1}.get(text[j], 0)
        if depth == 0:
            return text[start:j + 1]
    return text[start:]


for res in ("aws_s3_bucket", "aws_s3_bucket_versioning", "aws_s3_bucket_server_side_encryption_configuration",
            "aws_s3_bucket_public_access_block"):
    body = tf_block(bootstrap_tf, f'resource "{res}" "terraform_state"')
    check(re.search(r"prevent_destroy\s*=\s*true", body),
          f"bootstrap/main.tf: {res}.terraform_state needs lifecycle prevent_destroy = true")
check(not re.search(r"force_destroy\s*=\s*true", tf_block(bootstrap_tf, 'resource "aws_s3_bucket" "terraform_state"')),
      "bootstrap/main.tf: the state bucket must not set force_destroy")
check(re.search(r'status\s*=\s*"Enabled"', tf_block(bootstrap_tf, 'resource "aws_s3_bucket_versioning" "terraform_state"')),
      "bootstrap/main.tf: state bucket versioning must be Enabled")
check(re.search(r"bucket_key_enabled\s*=\s*true",
                tf_block(bootstrap_tf, 'resource "aws_s3_bucket_server_side_encryption_configuration" "terraform_state"')),
      "bootstrap/main.tf: state bucket encryption needs bucket_key_enabled = true")
_pab = tf_block(bootstrap_tf, 'resource "aws_s3_bucket_public_access_block" "terraform_state"')
for flag in ("block_public_acls", "block_public_policy", "ignore_public_acls", "restrict_public_buckets"):
    check(re.search(rf"{flag}\s*=\s*true", _pab), f"bootstrap/main.tf: state bucket public access block needs {flag} = true")
# The account is checked again at apply time, not only when planning: a saved
# plan applied with other credentials is refused by the provider.
check(re.search(r"allowed_account_ids\s*=\s*\[var\.account_id\]", tf_block(bootstrap_tf, 'provider "aws"')),
      "bootstrap/main.tf: the aws provider needs allowed_account_ids = [var.account_id]")
# Trust policies render only <ACCOUNT_ID> (12 digits), so the size check above
# is exact for them and no precondition is needed in bootstrap/.
for env_name in ENVIRONMENTS:
    _trust = (IAM / f"apply-{env_name}-trust.json").read_text()
    check(set(re.findall(r"<[A-Z_]+>", _trust)) <= {"<ACCOUNT_ID>"},
          f"bootstrap/iam/apply-{env_name}-trust.json: may hold no placeholder but <ACCOUNT_ID>")
# Only bootstrap/ creates or configures the state bucket: no workflow, no apply role.
for name, text in infra_workflows.items():
    for call in ("create-bucket", "put-bucket-versioning", "put-bucket-encryption", "put-public-access-block"):
        check(f"aws s3api {call}" not in text, f"{name}: must not run aws s3api {call} (bootstrap/ owns the state bucket)")
check("exit 1" in block(bootstrap_step, re.escape('if ! aws s3api head-bucket --bucket "$BUCKET"')),
      "deploy-infrastructure.yml: the bootstrap step must exit 1 when the state bucket is missing")

# The owner's setup applies bootstrap with Terraform; no hand-rendered policies.
_setup = _readme.split("### One-time setup (the owner)", 1)[-1].split("\n### ", 1)[0]
check("s/<ACCOUNT_ID>/" not in _readme and "create-policy" not in _readme and "attach-role-policy" not in _readme,
      "README.md: the apply roles come from bootstrap/ with Terraform, not sed and the AWS CLI")
for needle in ("bootstrap.tfvars", "terraform -chdir=bootstrap init -backend-config=", "terraform -chdir=bootstrap plan",
               "terraform -chdir=bootstrap apply", "terraform -chdir=bootstrap import", "-migrate-state"):
    check(needle in _setup, f"README.md: the one-time setup must show `{needle}`")
# Access Analyzer before every plan: CreatePolicy rejected four policies of
# the first apply, and accepted two that grant less than they say.
_validate_at = _setup.find("bash bootstrap/validate.sh bootstrap/bootstrap.tfvars")
check(0 <= _validate_at < _setup.find("terraform -chdir=bootstrap plan"),
      "README.md: the one-time setup must run `bash bootstrap/validate.sh bootstrap/bootstrap.tfvars` before planning")
check("iam-policy-check" in _setup, "README.md: the one-time setup must name the <PREFIX>-iam-policy-check role")
# After moving the first run's local state into the bucket, the local copy is
# a stale second state: it goes.
check(_setup.find("-migrate-state") < _setup.find("rm bootstrap/terraform.tfstate"),
      "README.md: after init -migrate-state, remove the local bootstrap/terraform.tfstate*")
check("production's first apply, or an administrator, creates it" not in _readme,
      "README.md: bootstrap/ creates the state bucket, not a production apply")

# bootstrap/validate.sh: IAM Access Analyzer on every rendered bootstrap/iam/
# file, before a person plans bootstrap and in the "IAM policy check" job.
# CreatePolicy accepts what Access Analyzer reports (a non-action, a Deny whose
# condition never applies), so its findings are the gate. Its one AWS call is
# validate-policy, and it fails closed: an error once passed for "0 findings".
VALIDATE = TERRAFORM / "bootstrap" / "validate.sh"
ALLOWLIST = TERRAFORM / "bootstrap" / "access-analyzer-allowlist.json"
_validate = uncommented(VALIDATE) if VALIDATE.exists() else ""
check(VALIDATE.exists() and VALIDATE.read_text().startswith("#!/usr/bin/env bash\n") and "set -euo pipefail" in _validate,
      "bootstrap/validate.sh: bash, with set -euo pipefail")
_aws_calls = re.findall(r"(?<![\w$-])aws\s+[\w-]+(?:\s+[\w-]+)?", _validate)
check(_aws_calls and set(_aws_calls) == {"aws accessanalyzer validate-policy"},
      f"bootstrap/validate.sh: its only AWS call is aws accessanalyzer validate-policy, found {sorted(set(_aws_calls))}")
_allowed = json.loads(ALLOWLIST.read_text()) if ALLOWLIST.exists() else []
check(ALLOWLIST.exists(), "bootstrap/access-analyzer-allowlist.json is missing")
for entry in _allowed:
    check(entry.get("findingType") in ("WARNING", "SUGGESTION") and entry.get("reason", "").strip()
          and (IAM / f"{entry.get('file')}.json").exists(),
          f"access-analyzer-allowlist.json: an entry may accept only a WARNING or SUGGESTION, of an existing "
          f"bootstrap/iam/ file, with a reason: {entry}")


def run_validate(fake_aws):
    """validate.sh's exit status with `aws` replaced by a script."""
    import os, subprocess, tempfile
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "aws").write_text("#!/bin/sh\n" + fake_aws + "\n")
        (Path(d) / "aws").chmod(0o755)
        env = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}", "ACCOUNT_ID": "123456789012",
               "PROJECT_NAME": "chatbotlab", "SES_FROM_DOMAIN": "bot.example.org", "SITE_DOMAIN": "site.example.org",
               "ZONE_NAME": "example.org", "ZONE_ID": "Z0123456789ABCDEFGHIJ"}
        return subprocess.run(["bash", str(VALIDATE)], env=env, capture_output=True, text=True).returncode


_finding = lambda t, code: ('{"findings": [{"findingType": "%s", "issueCode": "%s", "findingDetails": "x", '
                            '"locations": [{"path": [{"value": "Statement"}, {"index": 0}]}]}]}' % (t, code))
if VALIDATE.exists():
    for label, fake, ok in (
        ("no findings", "echo '{\"findings\": []}'", True),
        ("the call fails", "echo 'AccessDenied' >&2; exit 254", False),
        ("the answer is not JSON", "echo 'oops'", False),
        ("the answer has no findings list", "echo '{}'", False),
        ("an ERROR", f"echo '{_finding('ERROR', 'INVALID_ACTION')}'", False),
        ("a SECURITY_WARNING", f"echo '{_finding('SECURITY_WARNING', 'DENY_WITH_UNSUPPORTED_TAG_CONDITION_KEY_FOR_SERVICE')}'", False),
        ("a SUGGESTION not in the allowlist", f"echo '{_finding('SUGGESTION', 'SOMETHING_NEW')}'", False),
        # jq failing inside the loop's input once passed as "0 finding(s)".
        ("a finding without a location path",
         "echo '{\"findings\": [{\"findingType\": \"ERROR\", \"issueCode\": \"X\", \"findingDetails\": \"x\", "
         "\"locations\": [{}]}]}'", False),
        # Allowlisted file, type and code, only on apply-production-trust:
        # passes with the allowlisted details, fails with any other.
        *((label, 'case "$*" in *AssumeRoleWithWebIdentity*environment:production*) echo \'' + json.dumps({"findings": [{
            "findingType": "SUGGESTION", "issueCode": "CONFIRM_AUDIENCE_CLAIM_TYPE", "findingDetails": details,
            "locations": []}]}) + "\';; *) echo '{\"findings\": []}';; esac", ok)
          for label, details, ok in (
              ("an allowlisted finding (control)", next((e["details"] for e in _allowed if e["file"] == "apply-production-trust"), "?"), True),
              ("an allowlisted file/type/code with other details", "something else", False))),
    ):
        check((run_validate(fake) == 0) == ok, f"bootstrap/validate.sh: must {'pass' if ok else 'fail'} when {label}")


# --- The boundary lets the stack's EB instance role do its job ---------------
# The boundary caps the roles the stack creates, so every action the
# instance role is granted in iam.tf must be inside each boundary (an
# Allow there, by action), or the application loses it silently. Not the
# non-actions bedrock:Converse / ConverseStream (authorised as InvokeModel*),
# nor SES sends in test, which its boundary denies on purpose.
_iam_tf = (TERRAFORM / "iam.tf").read_text()
_instance_actions = set()
for _block in re.findall(r'resource "aws_iam_role_policy" "\w+" \{', _iam_tf):
    _body = tf_block(_iam_tf, _block[:-2])
    if "role = aws_iam_role.eb_instance_role.name" in _body:
        for _a in re.findall(r'Action\s*=\s*(\[[^\]]*\]|"[^"]*")', _body):
            _instance_actions |= set(re.findall(r'"([\w-]+:[\w*]+)"', _a))
check({"bedrock:InvokeModel", "s3:GetObject", "secretsmanager:GetSecretValue"} <= _instance_actions,
      f"iam.tf: could not read the EB instance role's actions, found {sorted(_instance_actions)}")
for env_name in ENVIRONMENTS:
    for action in sorted(_instance_actions - {"bedrock:Converse", "bedrock:ConverseStream"}):
        if env_name == "test" and action.startswith("ses:Send"):
            continue
        check(any(fnmatchcase(action.lower(), a.lower()) for st in policies[f"boundary-{env_name}"]["Statement"]
                     if st.get("Effect") == "Allow" for a in as_list(st.get("Action", []))),
              f"boundary-{env_name}.json: must allow {action}, which iam.tf grants the EB instance role")


# --- Edge: DNS records in the shared Route 53 zone, and the web ACL ------------
# The zone (wwbp.org) holds the live deployment's records, SES's DKIM, MAIL
# FROM and DMARC records and other projects'. Each apply role may change only
# its own names: <PREFIX>-<env>-origin.<zone>, production's site name
# (<SITE_DOMAIN>, at the cutover) and their ACM validation records
# (_<32 hex>.<name>), and only those record types.
ACM_LABEL = "_" + "0123456789abcdef" * 2
ZONE_ARN = "arn:aws:route53:::hostedzone/<ZONE_ID>"
OTHER_ZONE_ARN = "arn:aws:route53:::hostedzone/Z0OTHERPROJECTZONE"


def _record_condition_matches(cond, names, rtype):
    """Evaluate the record-name and record-type condition keys for one
    ChangeBatch changing `names` (a list: IAM sees all of a batch's names at
    once). None when the statement has a condition this does not know."""
    known = {"ForAllValues:StringLike", "ForAnyValue:StringLike", "ForAllValues:StringEquals"}
    if set(cond) - known:
        return None
    ok = True
    for op, values in cond.items():
        for key, patterns in values.items():
            batch = {"route53:ChangeResourceRecordSetsNormalizedRecordNames": names,
                     "route53:ChangeResourceRecordSetsRecordTypes": [rtype]}.get(key)
            if batch is None:
                return None
            hits = [any(fnmatchcase(v, x) for x in as_list(patterns)) for v in batch]
            ok = ok and (all(hits) if op.startswith("ForAllValues") else any(hits))
    return ok


def changes_record(policy, names, rtype="CNAME", zone=ZONE_ARN):
    """True when an Allow lets one route53:ChangeResourceRecordSets batch
    change `names` (a name or a list) in `zone` and no Deny (conditions
    evaluated) refuses it."""
    names = as_list(names)
    action = "route53:ChangeResourceRecordSets"
    # A Deny conditioned on other keys (resource tags) does not concern
    # record names: the shared zone carries none of those tags.
    if any(_record_condition_matches(st.get("Condition", {}), names, rtype)
           for st in matching(policy, "Deny", action, zone)):
        return False
    return any(_record_condition_matches(st.get("Condition", {}), names, rtype)
               for st in matching(policy, "Allow", action, zone))


for role in ROLES:
    environment = role.split("-", 1)[1]
    policy = policies[role]
    fname = f"{role}-permissions"
    origin = f"<PREFIX>-{environment}-origin.<ZONE_NAME>"
    own = [origin, f"{ACM_LABEL}.{origin}"] + (["<SITE_DOMAIN>", f"{ACM_LABEL}.<SITE_DOMAIN>"] if environment == "production" else [])
    for name in own:
        check(changes_record(policy, name), f"{fname}.json: must allow route53:ChangeResourceRecordSets on its own record {name}")
        check(not changes_record(policy, name, zone=OTHER_ZONE_ARN),
              f"{fname}.json: route53 changes must be limited to the one hosted zone <ZONE_ID>, not {OTHER_ZONE_ARN}")
    check(environment != "production" or changes_record(policy, "<SITE_DOMAIN>", "AAAA"),
          f"{fname}.json: must allow the site's AAAA alias record")
    dotted_label = "_0123456789abcdef.0123456789abcde"  # 32 characters after "_", one a dot
    foreign = ["<ZONE_NAME>", "dev.bot.<ZONE_NAME>", "_dmarc.<SITE_DOMAIN>", "mail.<SITE_DOMAIN>",
               "gclnjpce._domainkey.<SITE_DOMAIN>", f"x.{origin}", "meetlab.<ZONE_NAME>",
               f"<PREFIX>-{environment}-origin.<SITE_DOMAIN>", f"<PREFIX>-{environment}-origin.meetlab.<ZONE_NAME>",
               f"{ACM_LABEL}.<PREFIX>-{environment}-origin.meetlab.<ZONE_NAME>",
               f"{dotted_label}.{origin}", f"{dotted_label}.<SITE_DOMAIN>",
               *(f"<PREFIX>-{o}-origin.<ZONE_NAME>" for o in OTHER[environment])]
    if environment == "test":
        foreign += ["<SITE_DOMAIN>", f"{ACM_LABEL}.<SITE_DOMAIN>"]
    for name in foreign:
        check(not changes_record(policy, name), f"{fname}.json: must not change the record {name} in the shared zone")
    # One batch pairing an own name with someone else's record.
    for pair in ([origin, "_dmarc.<SITE_DOMAIN>"], [origin, "_abcdefghijklmnopqrstu._domainkey.<SITE_DOMAIN>"],
                 [f"{ACM_LABEL}.{origin}", "mail.<SITE_DOMAIN>"]):
        check(not changes_record(policy, pair), f"{fname}.json: must not change {pair} in one batch")
    check(not changes_record(policy, origin, "MX") and not changes_record(policy, origin, "TXT"),
          f"{fname}.json: route53 changes must be limited to A, AAAA and CNAME records")
    # Any other route53 write would bypass the name scope.
    for st in policy["Statement"]:
        if st.get("Effect") == "Allow":
            for a in as_list(st.get("Action", [])):
                if a.startswith("route53:") and not re.match(r"route53:(Get|List)", a):
                    check(a == "route53:ChangeResourceRecordSets", f"{fname}.json: {a} is not allowed (only record changes)")
    # The web ACL: its own (<PREFIX>-<env>-edge), using AWS's managed groups,
    # never the live distributions' ACLs or another environment's.
    acl = "arn:aws:wafv2:us-east-1:<ACCOUNT_ID>:global/webacl/{}/0000"
    for action in ("wafv2:CreateWebACL", "wafv2:UpdateWebACL", "wafv2:DeleteWebACL", "wafv2:GetWebACL", "wafv2:TagResource"):
        check(allows(policy, action, acl.format(f"<PREFIX>-{environment}-edge")),
              f"{fname}.json: must allow {action} on its own web ACL")
        for other_acl in ("CreatedByCloudFront-036700af", "meetlab-acl", *(f"<PREFIX>-{o}-edge" for o in OTHER[environment])):
            check(not allows(policy, action, acl.format(other_acl)),
                  f"{fname}.json: must not allow {action} on the web ACL {other_acl}")
    check(allows(policy, "wafv2:CreateWebACL", "arn:aws:wafv2:us-east-1:<ACCOUNT_ID>:global/managedruleset/AWS/AWSManagedRulesCommonRuleSet"),
          f"{fname}.json: CreateWebACL needs AWS's managed rule groups")

# --- The live certificate's validation record ----------------------------------
# ACM gives bot.wwbp.org the same validation record in this account for the
# live certificate (CloudFront and the live ALB, renewed by ACM) and for the
# stack's. Terraform adopts it; it must never delete it, or the live
# certificate's renewal fails silently.
cloudfront_tf = (TERRAFORM / "cloudfront.tf").read_text()
validation_block = re.search(r'resource "aws_route53_record" "custom_domain_validation" \{.*?\n\}', cloudfront_tf, re.S)
check(bool(validation_block) and re.search(r"lifecycle\s*\{\s*prevent_destroy\s*=\s*true", validation_block.group(0)),
      "cloudfront.tf: aws_route53_record.custom_domain_validation needs lifecycle { prevent_destroy = true } "
      "(the live certificate renews through the same record)")

readme = (TERRAFORM / "README.md").read_text()
check(":pull_request" not in readme, "README.md: no role may trust the pull_request subject")
check(
    re.search(r"- `production`: \*\*Required reviewers\*\*(?:(?!\n *- )[\s\S])*?\*\*Deployment branches\*\*: `main` only", readme)
    and re.search(r"- `test`: \*\*Required reviewers\*\*(?:(?!\n *- )[\s\S])*?\*\*Deployment branches\*\*: `main` and `test/\*`", readme),
    "README.md: the production Environment needs required reviewers and main only; test needs required "
    "reviewers and deployment branches `main` and `test/*` (as apply-test-trust.json)",
)
check(
    "trusts that branch's code with the shared AWS account" in readme and "never production's" in readme,
    "README.md: say that approving a test run trusts that branch's code with the shared AWS account, and that "
    "the test stack uses its own API keys, never production's",
)
# One account (the owner's decision, 2026-11-27): no document may still send
# the test stack to a separate account, or call the test policy safe to widen
# because of one.
for doc in (TERRAFORM / "README.md", ROOT / "docs" / "deployment" / "technical-reference.rst",
            ROOT / "docs" / "deployment" / "data-migration.rst", TERRAFORM / "environments" / "test.tfvars",
            WORKFLOWS / "deploy-infrastructure.yml", WORKFLOWS / "destroy-infrastructure.yml"):
    text = doc.read_text()
    for stale in ("TEST account", "separate account", "different AWS accounts", "cross-account copy", "separate TEST"):
        check(stale.lower() not in text.lower() or f"no {stale.lower()}" in text.lower(),
              f"{doc.name}: still says '{stale}'; the test stack lives in the production account")
for needle in ("IAM Access Analyzer", "iam:CreateRole", "TF_AWS_ACCOUNT_ID", "<PREFIX>-terraform-apply-production", "<PREFIX>-terraform-apply-test",
               "<PREFIX>-terraform-boundary-test", "Environment=production", "positive scoping", "ses:Send*",
               "Bedrock"):
    check(needle in readme, f"README.md: the single-account setup must name {needle}")
check("TF_AWS_ACCOUNT_ID" in reference and "same AWS account" in reference,
      "technical-reference.rst: describe the one account (TF_AWS_ACCOUNT_ID) both stacks share")
# The owner approves their own runs: no document may tell them to switch on
# "Prevent self-review" (it would lock them out of their own deploys).
for doc in (TERRAFORM / "README.md", ROOT / "docs" / "deployment" / "technical-reference.rst",
            ROOT / "docs" / "deployment" / "for-researchers.rst"):
    for line in doc.read_text().splitlines():
        check("self-review" not in line.lower() or re.search(r"\b(off|not|unticked)\b", line),
              f"{doc.name}: must not tell anyone to enable Prevent self-review: '{line.strip()}'")
# The owner's one-time setup: the account secrets, and what to delete.
for needle in ("`TF_PROD_ACCOUNT_ID`", "`TF_TEST_ACCOUNT_ID`", "`plan-staging`", "`plan-production`",
               "`TF_PLAN_ROLE_ARN`", "`TF_APPLY_ROLE_ARN`", "bootstrap/iam/apply-test-trust.json"):
    check(needle in readme, f"README.md: the setup steps must name {needle}")
check("plan-staging" not in reference and "TF_APPLY_ROLE_ARN" not in reference,
      "technical-reference.rst: describes the removed pull-request plan or TF_APPLY_ROLE_ARN")
runbook = (ROOT / "docs" / "deployment" / "data-migration.rst").read_text()
check("test stack" in runbook and "Follow it for **staging first**" not in runbook,
      "data-migration.rst: the rehearsal runs on the test stack, not on a Terraform staging stack")
step11 = runbook.split("11. **Switch.**", 1)[-1].split("\n12. ", 1)[0]
switch, _, rollback = step11.partition("*Rollback:*")
check("terraform state rm 'aws_route53_record.custom_domain_validation[0]'" in runbook
      and "describe-certificate" in switch and "848180123498" in switch,
      "data-migration.rst: step 11 must check the live certificate's validation record and the account before "
      "domain_name, and keep the shared record out of any revert or destroy with terraform state rm")
check(0 <= rollback.find("associate-alias --target-distribution-id E2Q6P4TGU4GOC")
      < rollback.find("terraform state rm 'aws_route53_record.site[\"A\"]'")
      < rollback.find("cutover_dns = false"),
      "data-migration.rst: the rollback moves the alias back (associate-alias to E2Q6P4TGU4GOC), repoints the "
      "records, takes them out of the state, and only then sets cutover_dns = false")
check("immediately after" in switch and "no other production apply" in switch,
      "data-migration.rst: step c must be applied right after the alias move, with no other production apply between")
rehearsal_source = runbook.split("Rehearsal source\n", 1)[-1].split("\nProcedure\n", 1)[0]
step13 = runbook.split("13. **Rehearsal before production.**", 1)[-1].split("\n14. ", 1)[0]
# The rehearsal source is the stack's own migration source (migration.tf,
# tests/migration.tftest.hcl prove it private and encrypted): restored by
# Terraform from an encrypted copy an administrator makes, destroyed with the
# stack. Its snapshots are not in the state: step 13 deletes them.
check("same AWS account" in runbook
      and all(n in rehearsal_source for n in ("copy-db-snapshot", "--kms-key-id", "$P-migration-source",
                                              "migration_window = true", "main`` only")),
      "data-migration.rst: the rehearsal restores an encrypted copy (copy-db-snapshot --kms-key-id) named "
      "<prefix>-test-migration-source through migration_window, in the same AWS account, with the test "
      "Environment's deployment branches set to ``main`` only")
# The data source reads $SRC on every plan while the window is open: delete
# it only after the stack is destroyed, or the destroy's plan fails and
# leaves a stack holding real data.
check(0 <= step13.find("Destroy Infrastructure") < step13.find("delete-db-snapshot --db-snapshot-identifier $SRC"),
      "data-migration.rst: step 13 must destroy the test stack first, then delete the rehearsal's snapshot copy")
check("12. **Check and close the window.**" not in runbook,
      "data-migration.rst: step 12 no longer closes the window (step 10 does)")
# The window's copy runs inside AWS, with a time limit per step; the
# workstation path only as a fallback, and also through runner.py.
step7 = runbook.split("7. **Copy and prove it", 1)[-1].split("\n8. ", 1)[0]
check("run --timeout" in step7 and " copy" in step7 and "dbcopy.py" not in step7,
      "data-migration.rst: step 7 runs the copy with the in-AWS runner and a time limit")
check("scripts/migration/runner.py --run-dir" in runbook.split("Fallback: from a workstation\n", 1)[-1],
      "data-migration.rst: the workstation fallback must go through runner.py (time limit and retries)")
# The run() helper: refuses anything but a task ARN, waits a bounded time,
# and passes only exit code 0 (apt failing is 100, which "ends in 0" accepted).
_runner = runbook.split("The in-AWS runner\n", 1)[-1].split("\nAccounts and grants\n", 1)[0]
check(all(n in _runner for n in ('case "$T" in arn:aws:ecs:*)', "for i in $(seq 1 ", '[ "$code" = "0" ]')),
      "data-migration.rst: run() must check the task ARN, bound its wait, and accept exactly exit code 0")
check("80/443" not in runbook and "80 and 443" not in runbook,
      "data-migration.rst: the runner's egress is 443 only (migration.tf)")
# Each attempt has its own snapshot, newer than its freeze; a rolled-back
# attempt closes the window and deletes its copy.
check("migration_source_snapshot" in runbook and "migration_freeze_time" in runbook,
      "data-migration.rst: the window's apply names this attempt's snapshot and the freeze time")
_glance = runbook.split("Rollback at a glance\n", 1)[-1].split("\nTimings\n", 1)[0]
check("migration_window = false" in _glance and "delete-db-snapshot" in _glance,
      "data-migration.rst: the rollback table must close the window and delete this attempt's snapshot copy")
# Nothing reaches the old database: every security group it has, not one.
check("VpcSecurityGroups[].VpcSecurityGroupId" in runbook,
      "data-migration.rst: the freeze proof must check every security group of the old database")
# The new app stays down while the copy runs (migration.tf scales it to 0).
_step6 = runbook.split("6. **Empty the new database.**", 1)[-1].split("\n7. ", 1)[0]
check("describe-network-interfaces" in _step6 and "app-instances" in _step6,
      "data-migration.rst: before emptying the target, prove the new app has no instance (no ENI in its group)")
# Closing the window removes the runner's security group while the database's
# group still has an inline rule naming it. Without create_before_destroy,
# Terraform deletes the runner's group first and AWS refuses
# (DependencyViolation, the 2026-12-01 rehearsal); with it, the database's
# group is updated first.
_runner_sg = (TERRAFORM / "migration.tf").read_text().split(
    'resource "aws_security_group" "migration_runner" {', 1)[-1].split("\n}\n", 1)[0]
_runner_sg = re.sub(r"(?m)^\s*#.*$", "", _runner_sg)  # a commented-out block must not count
check(re.search(r"lifecycle\s*{[^}]*create_before_destroy\s*=\s*true", _runner_sg),
      "migration.tf: aws_security_group.migration_runner needs create_before_destroy = true, or closing the "
      "window deletes it before the database's rule that names it is removed (DependencyViolation)")
_facts = runbook.split("Facts to establish first\n", 1)[-1].split("\nThe in-AWS runner\n", 1)[0]
check("DBParameterGroups" in _facts,
      "data-migration.rst: confirm the old database runs the default parameter group (the restored copy does)")
check("ecs:RunTask" in (TERRAFORM / "README.md").read_text(),
      "README.md: the migration window's known limits must name the PassRole + ecs:RunTask residual")
check(
    not re.search(r"Deployment branches\*\*[^.]*`staging`[^.]*production|production[^.]*Deployment branches\*\*[^.]*`staging`", readme),
    "README.md: production may deploy only from main",
)
check("bootstrap/iam/" in readme, "README.md: setup must point at the committed policies in bootstrap/iam/")
# GH_PAT can write repository secrets. As a repository secret any same-repo
# workflow run could read it; write_deploy_secrets is production only, so it
# belongs to the production Environment (approved runs from main only).
deploy_header = (WORKFLOWS / "deploy-infrastructure.yml").read_text().split("\non:\n", 1)[0]
check(
    "#   Environment secrets (Settings → Environments → production)" in deploy_header
    and deploy_header.find("GH_PAT") > deploy_header.find("#   Environment secrets (Settings → Environments → production)"),
    "deploy-infrastructure.yml header: GH_PAT must be listed as a production Environment secret",
)
repo_bullet = re.search(r"\n\d+\. \*\*Repository secrets\*\*(?:(?!\n\d+\. )[\s\S])*", readme)
env_bullet = re.search(r"\n\d+\. \*\*Environment secrets\*\*(?:(?!\n\d+\. )[\s\S])*", readme)
check(
    repo_bullet and env_bullet and "GH_PAT" not in repo_bullet.group(0) and "`GH_PAT`" in env_bullet.group(0)
    and "production" in env_bullet.group(0),
    "README.md: GH_PAT is a production Environment secret, not a repository secret",
)
check(repo_bullet and "`TF_AWS_ACCOUNT_ID`" in repo_bullet.group(0),
      "README.md: the repository secrets step must name `TF_AWS_ACCOUNT_ID`")

# --- Destroy: manual, one named environment; production needs every yes ----
# The test stack needs only its typed name and the test Environment's
# approval. Production needs the typed confirmations, allow_production and
# main, and is backed up first.

destroy_triggers = destroy.split("\njobs:\n", 1)[0]
check(
    re.findall(r"\n  (\w+):", "\n" + destroy_triggers.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]) == ["workflow_dispatch"],
    "destroy-infrastructure.yml: may be started only by workflow_dispatch",
)
check(
    re.search(r"\n      environment:\n(?:        .*\n)*?        type: string", destroy_triggers),
    "destroy-infrastructure.yml: the environment must be typed, not picked from a list (a list preselects its first entry)",
)
check(
    re.search(r"\n      allow_production:\n(?:        .*\n)*?        default: false", destroy_triggers)
    and re.search(r"\n      allow_production:\n(?:        .*\n)*?        type: boolean", destroy_triggers),
    "destroy-infrastructure.yml: needs an 'allow_production' boolean input that defaults to false",
)
destroy_jobs = jobs_of(destroy)
check(set(destroy_jobs) == {"validate", "destroy"}, f"destroy-infrastructure.yml: expected jobs validate and destroy, found {sorted(destroy_jobs)}")
validate_job = destroy_jobs.get("validate", "")
destroy_job = destroy_jobs.get("destroy", "")
# The inputs are checked in a job of their own, before the job that names a
# GitHub Environment: GitHub creates an Environment for any name it is given,
# and a new one has no reviewers.
check("\n    environment:" not in "\n" + validate_job, "destroy validate job: must not use a GitHub Environment")
check("role-to-assume" not in validate_job, "destroy validate job: must not sign in to AWS")
for needle, why in (
    ('"$ENVIRONMENT" != "test" && "$ENVIRONMENT" != "production"', "reject any environment other than test or production"),
    ('"$ENVIRONMENT" == "production" && "$CONFIRM_DESTROY" != "destroy production"',
     "require the typed confirmation 'destroy production' for production"),
    ('"$ENVIRONMENT" == "production" && "$ALLOW_PRODUCTION" != "true"', "refuse production unless allow_production is set"),
    ('"$ENVIRONMENT" == "production" && "$CONFIRM_DATA" != "destroy data"',
     "require the typed confirmation 'destroy data' for production"),
    (MAIN_ONLY, "refuse production unless the run is on main"),
):
    check(needle in validate_job, f"destroy validate job: must {why}")
    # ...and each refusal must count: the if-block sets fail=1.
    check("fail=1" in block(validate_job, re.escape(f"if [[ {needle} ]]; then")),
          f"destroy validate job: the check that must {why} does not set fail=1")
check(
    re.search(r"\n    needs: \[?validate\]?\n", "\n" + destroy_job),
    "destroy job: must depend on the validate job",
)
check("role-to-assume" in destroy_job, "destroy job: must sign in through an OIDC role")

# --- Destroy: the gates must be able to stop the run ---------------------------

check(
    re.search(r"\n          if \[\[ \$fail -eq 1 \]\]; then exit 1; fi\n", validate_job),
    "destroy validate job: must exit 1 when any check failed",
)
check("continue-on-error" not in destroy, "destroy-infrastructure.yml: no step or job may continue on error")
check(
    not re.search(r"\n    if:", "\n" + destroy_job),
    "destroy job: must have no job-level if: (always() or !cancelled() would run it after a failed validation)",
)
check("configure-aws-credentials" not in validate_job, "destroy validate job: must not configure AWS credentials")
check("\npermissions: {}\n" in destroy, "destroy-infrastructure.yml: top-level permissions must be empty")
for job_name, job in {"deploy apply": apply_job, "destroy": destroy_job}.items():
    check(
        "\n    concurrency:\n      group: terraform-${{ inputs.environment }}\n" in "\n" + job,
        f"{job_name} job: concurrency group must be terraform-${{{{ inputs.environment }}}} (shared, so apply and destroy never overlap)",
    )
destroy_steps = steps_of(destroy_job)
destroy_titles = [st.splitlines()[0] for st in destroy_steps]


def destroy_step(prefix):
    return next((st for st in destroy_steps if st.startswith(f"name: {prefix}")), "")


tf_destroy = destroy_step("Destroy infrastructure")
check(
    re.search(r'terraform destroy [^\n]*-var-file="environments/\$\{ENVIRONMENT\}\.tfvars"', tf_destroy)
    and "\n          ENVIRONMENT:                        ${{ inputs.environment }}\n" in tf_destroy,
    "destroy job: terraform destroy must read environments/${ENVIRONMENT}.tfvars, with ENVIRONMENT from inputs.environment",
)
# Values reach shell scripts through env:, never pasted into the script.
for st in destroy_steps:
    run = st.split("\n        run: |\n", 1)[1] if "\n        run: |\n" in st else ""
    check("${{" not in run, f"destroy job, step '{st.splitlines()[0]}': pass ${{{{ }}}} values through env:, not inline in run:")

# Deletion protection: errors must show, and the change must finish before
# anything is deleted.
rds = destroy_step("Disable RDS deletion protection")
check(rds, "destroy job: no 'Disable RDS deletion protection' step")
check(
    "|| true" not in rds and "2>/dev/null" not in rds,
    "destroy job: the RDS step must not hide errors (|| true, 2>/dev/null)",
)
check("aws rds wait db-instance-available" in rds, "destroy job: must wait for the RDS change to finish")
check("DBInstanceNotFound" in rds, "destroy job: only DBInstanceNotFound may mean 'no database'")

# The data bucket is backed up, and the backup verified, before anything is
# changed; deletion protection comes off only after that, and the buckets are
# emptied only after it is off.
backup = destroy_step("Back up the data bucket")
# Production's data bucket is always backed up; the test stack's never is.
check(
    re.search(r"\n        if: (\$\{\{ *)?inputs\.environment == 'production'( *\}\})? *\n", "\n" + backup),
    "destroy job: the backup step must run exactly when inputs.environment == 'production'",
)
order = [destroy_titles.index(t) if t in destroy_titles else -1 for t in (
    "name: Back up the data bucket", "name: Disable RDS deletion protection", "name: Empty S3 buckets",
    "name: Destroy infrastructure")]
check(-1 not in order and order == sorted(order),
      f"destroy job: order must be back up, RDS protection off, empty, destroy; got {destroy_titles}")
# If the run fails after it turned protection off, it turns it back on.
check(re.search(r"\n        id: rds\n", rds) and 'echo "unprotected=true" >> "$GITHUB_OUTPUT"' in rds,
      "destroy job: the RDS step (id: rds) must record unprotected=true when it turned protection off")
reprotect = destroy_step("Re-enable RDS deletion protection")
check(
    re.search(r"\n        if: failure\(\) && steps\.rds\.outputs\.unprotected == 'true'\n", reprotect)
    and "--deletion-protection" in reprotect and "--no-deletion-protection" not in reprotect
    and destroy_titles.index("name: Re-enable RDS deletion protection") > destroy_titles.index("name: Destroy infrastructure")
    if reprotect and "name: Destroy infrastructure" in destroy_titles else False,
    "destroy job: needs a 'Re-enable RDS deletion protection' step after destroy, if: failure() && "
    "steps.rds.outputs.unprotected == 'true', running modify-db-instance --deletion-protection",
)
check(
    re.search(r'BACKUP="s3://\$\{STATE_BUCKET\}/\$\{PREFIX\}/\$\{ENVIRONMENT\}/backups/', backup),
    "destroy job: the backup must go to <state bucket>/<prefix>/<environment>/backups/<date>/",
)
check(
    "o++" in backup and "s+=$3" in backup
    and re.search(r'if \[\[ "\$src" != "\$dst" \]\]; then\n(?:.*\n)*?\s+exit 1\n', backup),
    "destroy job: the backup step must compare object count and total size and exit 1 on a mismatch",
)
# The backup is compared with the source, not the source with itself.
check(
    'aws s3 sync "s3://$DATA" "$BACKUP/"' in backup and '\n          src=$(totals "s3://$DATA")\n' in backup
    and '\n          dst=$(totals "$BACKUP/")\n' in backup,
    "destroy job: the backup must sync s3://$DATA to $BACKUP/, with src from s3://$DATA and dst from $BACKUP/",
)
# Participants' raw photos (uploads/) expire after a day in the data bucket;
# the backup goes to the versioned state bucket, which never expires them.
check(
    re.search(r'aws s3 sync "s3://\$DATA" "\$BACKUP/"[^\n]* --exclude \'uploads/\*\'', backup),
    "destroy job: the backup sync must pass --exclude 'uploads/*' (raw participant photos)",
)
check(
    "--summarize" not in backup and "$4 !~ /^uploads\\//" in backup,
    "destroy job: the backup totals must leave uploads/ out of the count and size",
)
# No state for this environment: stop before anything is emptied.
locate_state = destroy_step("Locate Terraform state bucket")
check(
    "exit 1" in block(locate_state, re.escape(
        'if ! aws s3api head-object --bucket "$BUCKET" --key "${TF_PROJECT_PREFIX}/${ENVIRONMENT}/terraform.tfstate" >/dev/null; then')),
    "destroy job: must exit 1 when the environment's state file is missing",
)
# Any RDS error other than DBInstanceNotFound stops the run.
check(
    re.search(r'\n {12}fi\n {12}echo "\$PROTECTED"\n {12}exit 1\n', rds),
    "destroy job: the RDS step must exit 1 on any describe error other than DBInstanceNotFound",
)
summary = destroy_step("Write summary")
check(
    "BACKUP: ${{ steps.backup.outputs.location }}" in summary and "SNAPSHOT: ${{ steps.snapshot.outputs.name }}" in summary
    and '"$BACKUP"' in summary and '"$SNAPSHOT"' in summary,
    "destroy job: the summary must name the data backup and the RDS final snapshot",
)
check(
    "ENVIRONMENT: ${{ inputs.environment }}" in summary and "test stack is destroyed without a backup" in summary,
    "destroy job: the summary must say plainly that the test stack is destroyed without a backup",
)
check(
    "final_snapshot_identifier" in destroy_step("Read the RDS final snapshot name"),
    "destroy job: the final snapshot name must be read from the state before destroy",
)
for line in summary.splitlines():
    check("OIDC provider" not in line or "kept" in line,
          f"destroy job: the summary must not claim the shared GitHub OIDC provider was deleted: '{line.strip()}'")

# The owner's choice: one code owner for everything.
codeowners = [l.strip() for l in (ROOT / ".github" / "CODEOWNERS").read_text().splitlines()
              if l.strip() and not l.lstrip().startswith("#")] if (ROOT / ".github" / "CODEOWNERS").exists() else []
check(codeowners == ["* @1xabhay"], f".github/CODEOWNERS must be exactly '* @1xabhay', got {codeowners}")

# --- CI databases follow rds.tf ----------------------------------------------


def database_engine_problems():
    """CI must test the engine Terraform deploys, and the copy from live
    production (MySQL 8.0) into it."""
    rds = (TERRAFORM / "rds.tf").read_text()
    engine = re.search(r'^\s*engine\s*=\s*"([^"]+)"', rds, re.M)
    version = re.search(r'^\s*engine_version\s*=\s*"([^"]+)"', rds, re.M)
    if not (engine and version):
        return ["rds.tf: engine / engine_version not found"]
    image = f"{engine.group(1)}:{version.group(1)}"
    problems = []
    backend = jobs_of(all_workflows["ci.yml"]).get("backend-test", "")
    images = [i for i in re.findall(r"^\s*image:\s*(\S+)", backend, re.M) if not i.startswith("redis")]
    if images != [image]:
        problems.append(f"ci.yml 'Backend test': database image must be {image} (rds.tf), found {images}")
    pair = f'{{source: "mysql:8.0", target: "{image}"}}'
    if pair not in all_workflows["ci.yml"]:
        problems.append(f"ci.yml data-migration matrix: must include {pair} (live production into rds.tf's engine)")
    return problems


for problem in database_engine_problems():
    check(False, problem)

# --- Stale files and statements ----------------------------------------------

check(
    not (WORKFLOWS / "test-iac.yml").exists(),
    "test-iac.yml deployed directories that no longer exist, from a branch that does not exist",
)
for name, text in all_workflows.items():
    check(
        "REACT_APP_" not in text,
        f"{name}: refers to directories or variables the repository no longer has",
    )
readme = (TERRAFORM / "README.md").read_text()
check(
    "test-iac" not in readme and "tf-iac" not in readme,
    "README.md: refers to the removed test-iac workflow or the tf-iac branch",
)
reference = (ROOT / "docs" / "deployment" / "technical-reference.rst").read_text()
check(
    "backup_retention_period = 0" not in reference and "backups are disabled" not in reference,
    "technical-reference.rst: says backups are disabled, but every stack keeps backup_retention_period days",
)
# The account is a member of an AWS Organization: only the management account
# can activate cost allocation tags.
naming = (ROOT / "docs" / "naming.md").read_text()
check(
    "Cost allocation tags" not in naming or "management account" in naming,
    "docs/naming.md: cost allocation tags are activated in the Organization's management account, not this member account",
)

if failures:
    print("\n".join(f"FAIL: {f}" for f in failures))
    sys.exit(1)
print("workflow guard checks passed")
