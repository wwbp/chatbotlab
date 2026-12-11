# ChatbotLab — Infrastructure as Code

This directory contains the Terraform configuration that provisions the complete
AWS infrastructure for the ChatbotLab application. Running `bash setup.sh`
creates everything from scratch: networking, database, cache, storage, CDN, and
application server. All environment variables are wired automatically — there is
nothing to configure in the AWS console after apply completes.

> **The resource prefix is `chatbotlab`**
>
> `var.project_name` (the `TF_PROJECT_PREFIX` secret in CI) is `chatbotlab`,
> the project's one name. It prefixes every resource Terraform creates and is
> the `Project` tag on all of them, so costs group under `Project=chatbotlab`
> (see `docs/naming.md`). Throughout these docs it is written as
> `<project-prefix>` or `<PREFIX>`.
>
> No `chatbotlab` stack exists yet, so nothing is renamed by choosing it (a
> partial, unused June 2026 stack under the old prefix does exist; it is
> removed at the teardown, see `docs/naming.md`). Once one does,
> **changing `project_name` recreates every resource of that stack, the
> database included**: set it once and leave it.

> **This Terraform does not manage the live deployment**
>
> The live sites (production `bot.wwbp.org`, and the dev site
> `dev.bot.wwbp.org` that `staging.yml` deploys) were built **manually**, before this IaC existed, and
> are not tracked in any Terraform state. As of this writing the live stack is:
>
> | Layer | Live (manual, unmanaged) | What Terraform would create |
> |---|---|---|
> | Frontend | S3 `bot.wwbp.org` / `dev.bot.wwbp.org` + CloudFront | `<prefix>-<env>-frontend` |
> | Backend | EB application `humanlikebot` | EB application `<prefix>-<env>` |
> | Database | EB-managed `awseb-e-*-stack-awsebrdsdatabase-*` — **real study data** | `<prefix>-<env>-database` |
>
> The two name sets do not overlap, so `terraform apply` will **not** adopt or
> modify the live deployment — it will stand up a *second*, parallel stack that
> you also pay for. Migrating the live deployment under Terraform is a separate
> exercise requiring deliberate `terraform import` of each resource.
>
> To validate the IaC, build the on-demand **test stack** and destroy it
> afterwards (see "Running Terraform from GitHub Actions"). It lives in the
> same AWS account as production and the live deployment, isolated by name,
> tags and explicit Denies.

---

## What gets created

| Resource | Type | Purpose |
|---|---|---|
| VPC | 10.0.0.0/16 across 2 AZs | Private network — nothing reaches the DB or cache except the app |
| Public subnets | 10.0.1/24, 10.0.2/24 | Load balancer and application instances |
| Private subnets | 10.0.10/24, 10.0.11/24 | RDS and ElastiCache — no internet route |
| Security groups | 4 (CloudFront → ALB → EB → RDS/Cache) | Least-privilege firewall chain; the ALB accepts CloudFront only |
| RDS MySQL 8.4 | db.t3.micro | Primary database, encrypted, automated backups |
| ElastiCache Serverless Redis | TLS-only | Django session cache |
| S3 frontend bucket | Private + CloudFront OAC | Compiled React app |
| S3 data bucket | Private + CORS | Avatars, uploads, voice audio |
| CloudFront distribution | OAC, SPA routing | CDN for the React app |
| Elastic Beanstalk | Docker on AL2023, ALB | Django API server |
| IAM instance role | Least privilege | App reads/writes S3, calls Bedrock — no hardcoded keys |
| IAM GitHub OIDC role | Scoped to this repo | GitHub Actions deploys without storing AWS keys |
| Terraform state | S3 | One bucket, `<project_name>-tfstate-<account id>`. One state file per environment (`<project_name>/<environment>/terraform.tfstate`), encrypted, locked with an S3 lock file (`use_lockfile`) |

---

## Prerequisites

Install these before running anything:

```bash
# Terraform >= 1.11
brew install terraform          # macOS
# or: https://developer.hashicorp.com/terraform/install

# AWS CLI v2
brew install awscli             # macOS
# or: https://aws.amazon.com/cli/

# Verify
terraform version               # should show >= 1.11.x
aws --version                   # should show aws-cli/2.x
```

Your AWS credentials must have permission to create IAM roles, VPCs, RDS
instances, ElastiCache clusters, S3 buckets, CloudFront distributions, and
Elastic Beanstalk environments. The simplest approach for a fresh account is
to use an IAM user or role with `AdministratorAccess` during initial setup,
then tighten permissions afterward.

---

## First-time deployment

### Step 1 — Configure AWS credentials

```bash
aws configure
# AWS Access Key ID: <your key>
# AWS Secret Access Key: <your secret>
# Default region name: us-east-1
# Default output format: json
```

Verify it works:
```bash
aws sts get-caller-identity
# Should print your account ID and ARN — no error
```

### Step 2 — Fill in your secrets

```bash
cd terraform
cp terraform.tfvars.example terraform.tfvars
```

Open `terraform.tfvars` and fill in every value:

| Variable | Where to get it |
|---|---|
| `admin_panel_password` | Test stack only: make up a password — you log into `/api/admin/` with it as user `admin`. Production creates no account at boot (its database has the real admins) |
| `project_name` | A short prefix for every AWS resource (must match `TF_PROJECT_PREFIX`) |
| `environment` | `"test"` or `"production"` |

No secret value goes in `terraform.tfvars`: whatever is there ends up in
Terraform state in clear text. Before the first apply, create the Secrets
Manager secret `<project_name>-<environment>/app` holding Django's
`SECRET_KEY` and your OpenAI and/or Anthropic keys (and `SURVEY_INGEST_TOKEN`
if a study uses it): see "Secrets" in
[docs/deployment/technical-reference.rst](../../docs/deployment/technical-reference.rst).
The plan fails until it exists. RDS generates the database password and keeps
it in Secrets Manager itself.

### Step 3 — Deploy everything

```bash
bash setup.sh
```

This takes approximately 15–20 minutes. RDS and ElastiCache take the longest.
The script will pause after `terraform plan` and ask you to confirm before
making any changes.

What the script does:
1. Checks that `terraform`, `aws`, and credentials are ready
2. Runs the bootstrap step (creates the S3 state bucket)
3. Runs `terraform init` pointing at that state bucket
4. Shows you the full plan — review it before confirming
5. Applies the plan
6. Prints the 6 deploy secrets of the environment it built

### Step 4 — Configure GitHub Actions secrets

For a production stack, `setup.sh` prints the secrets `production.yml` reads
(`AWS_PROD_ACCOUNT_ID`, `AWS_PROD_ROLE_NAME`, `AWS_S3_PROD_BUCKET_NAME_FRONTEND`,
...). A test stack prints none: it has no app deploy workflow (deploy to it by
hand, see "Manual deployment").

Go to `https://github.com/<org>/<repo>/settings/secrets/actions` and add each
value as a repository secret using the exact name shown. Never copy a value
into the plain `AWS_*` names `staging.yml` reads: that workflow deploys the
hand-built dev site and empties the bucket named in
`AWS_S3_BUCKET_NAME_FRONTEND` before each deploy.

You can re-print these values at any time:
```bash
cd terraform
terraform output
```
The output names (`github_secret_AWS_...`) are not the secret names for
production; use the `AWS_PROD_*` names above.

### Step 5 — First application deployment

For production, push to `main` (triggers `.github/workflows/production.yml`).
For the test stack, deploy by hand ("Manual deployment" below).

The workflow builds the React app, syncs it to S3, invalidates CloudFront, and
deploys the Django backend to Elastic Beanstalk. The first deploy takes about
5 minutes.

When it completes, visit the URLs from terraform output:
```bash
terraform output frontend_url    # https://xxxx.cloudfront.net
terraform output backend_api_url # https://<prefix>-origin.wwbp.org (CloudFront only)
```

The load balancer admits only CloudFront, so check the site through it:
```bash
scripts/smoke.sh $(terraform output -raw frontend_url)   # from the repository root
```

---

## Running Terraform from GitHub Actions

| Where | What | AWS access |
|---|---|---|
| Your laptop | Local containers, the full test suite | None |
| Pull requests | Offline checks only (`ci.yml`, job **Terraform test**): `terraform fmt -check`, `terraform validate` (`init -backend=false`), the mocked `terraform test`, `tests/check_workflows.py` | None: no OIDC, no role, no GitHub Environment, no secrets |
| Test stack | Applied on demand for a rehearsal or a risky change, tested, then destroyed | The shared account, through `<PREFIX>-terraform-apply-test` only |
| Production | Plan, then apply, by hand from `main`, behind the `production` GitHub Environment | The shared account, through `<PREFIX>-terraform-apply-production` only |

`.github/workflows/deploy-infrastructure.yml` has one job, started by hand
(**Actions → Deploy Infrastructure → Run workflow**). Pick `environment`
(`test` or `production`) and `action`: `plan` (the default) prints the plan
and stops; `apply` prints the plan, then applies exactly that plan. A plan
that deletes or replaces anything stops unless `allow_destroy` is ticked. A
second run on the same environment waits for the first. A failed apply
leaves everything in place; the workflow never destroys.

`.github/workflows/destroy-infrastructure.yml` removes a stack:

- **test**: type `test` and approve the run. Nothing is backed up: the test
  stack's data bucket and database are deleted for good. It holds no study
  data. The account is shared with production, the live deployment and other
  lab projects: the run signs in as the test role, which is denied all of
  them, and empties only `<PREFIX>-test-*` buckets. Check the plan's
  resource names in the log anyway. A rehearsal's restored database copy is
  not in the test state; delete it by hand (see the data migration
  runbook).
- **production**: type `production`, `destroy production` and
  `destroy data`, tick `allow_production`, run from `main`, approve. The data
  bucket is copied to the state bucket and verified first, and the database
  leaves a final snapshot.

### Settings

- **Non-secret settings** are in `environments/production.tfvars` and
  `environments/test.tfvars` (instance sizes, `domain_name`, data safety).
  Production keeps `deletion_protection = true`, `backup_retention_period = 7`
  and `force_destroy_buckets = false`; `variables.tf` refuses relaxing them
  anywhere but test. Change them in a pull request.
- **Secrets** are GitHub secrets. Their names are listed at the top of the
  workflow file.

### One account, two roles

Both stacks live in **one AWS account** (`TF_AWS_ACCOUNT_ID`), the one that
also holds the hand-built live deployment (EB application `humanlikebot`,
its `awseb-e-*` RDS instances, the `bot.wwbp.org` / `dev.bot.wwbp.org` /
`bot-avatar.wwbp.org` / `dev.bot-avatar.wwbp.org` buckets and their two
CloudFront distributions) and other lab projects (e.g. MeetLab). Each run
assumes the role of its environment, `<PREFIX>-terraform-apply-production`
or `<PREFIX>-terraform-apply-test`, and refuses credentials from any other
account. One state bucket, `<PREFIX>-tfstate-<account id>`, holds one state
file per environment, `<PREFIX>/<environment>/terraform.tfstate`.

The two roles have the same shape (the test policies are production's with
`test` in place of `production`, so a rehearsal also tests them), and are
isolated by policy:

- **positive scoping**: every Allow names `<PREFIX>-<env>-*` (RDS,
  ElastiCache, Elastic Beanstalk, logs, S3, IAM roles) or requires the tags
  `Environment=<env>` and `Project=<PREFIX>` (EC2, load balancing, Auto
  Scaling, CloudFormation, CloudFront, ACM). That is what keeps other
  projects' resources out; there is no Deny per project;
- the **other environment**, explicitly denied, in the apply policies and
  in the boundaries (by name and tag): the test role everything
  named `<PREFIX>-production-*` or tagged `Environment=production`, and
  production's state key; the production role everything named
  `<PREFIX>-test-*` or tagged `Environment=test`, and the test state key.
  Both are also denied the retired `<PREFIX>-staging-*` names and
  `Environment=staging`;
- the **live deployment**, explicitly denied to both, by name and by the
  tag `elasticbeanstalk:environment-name` = `humanlikebot-env` /
  `humanlike-bot-development-env` (the EB-made instances, security groups,
  load balancers, Auto Scaling groups and `awseb-e-*` CloudFormation stacks);
- **shared account-level resources**: the GitHub OIDC provider is
  read-only to both; in the account's `elasticbeanstalk-<region>-<account>`
  storage bucket each role writes only its own `<PREFIX>-<env>/` keys;
- **the shared state bucket**: one bucket, so production's existing state
  stays where it is. `bootstrap/` creates and protects it; neither role
  may create, delete or reconfigure it. The test role reads and writes
  only `<PREFIX>/test/`, may list no other prefix, and is denied
  `<PREFIX>/production/`, where production's state and the Destroy
  workflow's backups live; production reads and writes only
  `<PREFIX>/production/` and lists only that and the old
  `<PREFIX>/terraform.tfstate`;
- **account-wide reads** are metadata only, from an allowlist that
  `tests/check_workflows.py` enforces: neither role (nor any role a stack
  creates) may read Elastic Beanstalk configuration settings (the
  environment variables, which hold database passwords and API keys),
  CloudFormation stacks (an EB stack's `AWSEBBeanstalkMetadata` holds the
  same settings) or CloudFront functions of anything but its own
  environment, and the apply roles may read instance user data and launch
  template data only on their own environment's resources. Elastic
  Beanstalk names are matched as `application/<PREFIX>-<env>` (a bare
  `*/<PREFIX>-<env>` would also match a template or environment of that name
  in another project's application), and configuration templates, which
  copy another environment's settings, are denied. So neither role can read
  the live deployment's or another project's secrets. The production
  cutover needs none of them: `write_deploy_secrets` reads Terraform's own
  outputs, and the data migration runs with administrator credentials;
- **EC2 inputs**: instances start only from Amazon-owned AMIs and
  snapshots, the apply roles place them only in subnets and security groups
  tagged with their own environment, and no role creates a volume by itself
  (no volume from another project's snapshot). CloudFront origin access
  controls cannot be tagged, so neither role may update one (any
  distribution in the account could depend on it); creating and deleting
  stay allowed, and deleting fails while one is in use;
- **DNS and WAF**: the zone (`wwbp.org`) is shared with the live
  deployment, SES (DKIM, MAIL FROM, DMARC) and other projects. Each apply
  role may change records only in that one hosted zone (`<ZONE_ID>`), only
  A, AAAA and CNAME, and only named exactly `<PREFIX>-<env>-origin.<ZONE_NAME>`,
  production also `<SITE_DOMAIN>`, and their ACM validation records
  (`_` + 32 characters + `.<name>`; a Deny refuses such a label with a dot
  in it, so `_dmarc` and `_domainkey` names stay out); it can read the
  rest. IAM cannot see `cutover_dns`: production's role may change the
  `<SITE_DOMAIN>` records whenever it applies, and the variable is what
  holds the change back to the cutover. Web ACLs:
  only `<PREFIX>-<env>-*`, never the live distributions' `CreatedByCloudFront-*`.
  The roles' existing policies need this added (re-apply `bootstrap/`, see
  the one-time setup below) before the first apply of this change; the
  boundaries are unchanged;
- **email**: the test role and every role the test stack creates (its
  boundary, `<PREFIX>-terraform-boundary-test`) are denied `ses:Send*`, so
  the test stack cannot send real email through the account's SES
  identities. Leave `email_backend` unset in `environments/test.tfvars`:
  its email goes to the application log;
- each role trusts one GitHub Environment: production only on `main`, test
  on `main` or a `test/*` branch (push a risky infrastructure change to
  `test/<name>` to try it before it merges).

Residual risks, accepted for now:

- **`iam:CreateRole`**: each apply role may create `<PREFIX>-<env>-*` roles,
  always under its boundary, but IAM cannot limit the trust policy of a new
  role. A malicious approved run could leave a role that an outside account
  can assume, with the boundary's permissions (its own environment's
  resources, Bedrock spend, metadata reads). Turn on **IAM Access Analyzer**
  (external access, account zone of trust) in the account and act on its
  findings. Removing `iam:CreateRole` means an administrator pre-creates the
  stack's three roles per environment outside Terraform; that restructures
  `iam.tf` and is a separate change.
- **ElastiCache Serverless endpoints** (edge policy): ElastiCache creates its
  VPC endpoint with the apply role's credentials, so the role may create,
  delete and modify `vpc-endpoint/*` when an AWS service makes the call, for
  ElastiCache's service name or its `AmazonElastiCacheManaged=true` tag, as in
  AWS's `ElastiCacheServiceRolePolicy`. Another project's ElastiCache Serverless
  endpoint could be deleted this way only through a cache call, and the role
  can only call its own caches.
- **Elastic Beanstalk launch templates, listeners and alarms** (edge policy):
  Elastic Beanstalk creates its launch template and its listeners without
  tags, so tag rules cannot match them. The apply role has AWS's standard
  grant for them (`AdministratorAccess-AWSElasticBeanstalk`), by name and not
  by tag: `ec2:CreateLaunchTemplate*` and `ec2:DeleteLaunchTemplate*` on any
  launch template; listener create and delete on `awseb-*` load balancers;
  `PutMetricAlarm` and `DeleteAlarms` on `awseb-*` alarms. A malicious
  approved run could therefore delete a launch template, listener or alarm of
  another Elastic Beanstalk environment in the account (another project's,
  or, from the test role, production's), overwrite such an alarm, or add a
  launch template version (a group that follows `$Latest` would then launch
  it; none does today). That is an outage, not a data leak: no
  `ModifyLaunchTemplate`, no `ModifyListener` (which could send another
  environment's traffic elsewhere). The rest of that AWS policy (all
  databases, all `elasticbeanstalk-*` buckets) is deliberately not granted.
  Separate AWS accounts remove this.
- **Elastic Beanstalk's shared bucket** (edge policy): every application in
  the account keeps files in `elasticbeanstalk-<region>-<account>`, and
  Elastic Beanstalk keeps each environment's files in
  `resources/environments/e-<random id>/`. The apply role may read, write and
  delete in every one of those folders directly, not only through Elastic
  Beanstalk: with the grant through Elastic Beanstalk only (`aws:CalledVia`),
  environment updates were refused `s3:GetObjectAcl`. The ids are random, so
  the folders cannot be told apart by name. Every environment that exists
  in the account today is denied by its id (`DenyOtherEnvironmentFolders`):
  the two live ChatbotLab ones and the other projects' three (twilio-texet
  `bot-prod` and `twilio-staging`, xetex `production`). What is left: an
  environment made later, by another project or by the other ChatbotLab
  stack. A malicious approved run could read, overwrite or delete its
  deployed files (the bucket has no versioning). So **add each new
  environment's id to both roles' `DenyOtherEnvironmentFolders`, except the
  role's own**: the new production environment's id goes into the test
  role's list as soon as M5 has built it. Also blocked: the other applications' source bundles
  (`<application>/`), every environment's logs
  (`resources/environments/logs/`) and saved configurations
  (`resources/templates/`). ACL changes (`s3:PutObjectAcl`) and the bucket
  policy are allowed only through Elastic Beanstalk. The bucket has no
  public-access block, so a direct ACL write could make a file public; that
  is why it is not granted directly. Separate AWS accounts remove this.
- **Deployment manifests, read by the instance role** (boundary): Elastic
  Beanstalk's engine on each instance downloads its deployment manifest
  (`resources/environments/e-<random id>/_runtime/versions/manifest_*` in the
  shared bucket) with the instance role, before it installs the proxy, the
  health agent and the application. The ids are random, so the boundary lets
  the roles the stack creates read (`s3:GetObject`, never write) every
  environment's manifests (any key that contains
  `/_runtime/versions/manifest_`), the live ChatbotLab environments' and,
  from test, production's included: the boundary has no room to deny them by
  id. A manifest names an application, a version label and where its bundle
  is; the deployed code next to it stays out of reach, except the role's own
  application's. Separate AWS accounts remove this.
- **The deploy role in the shared bucket** (boundary): `production.yml`
  deploys a version as `<PREFIX>-production-github-actions`, and Elastic
  Beanstalk then works in the shared bucket with that role's permissions.
  The boundary allows there, and nowhere else in the bucket:
  - the application's own keys: `<PREFIX>-<env>/` and, under `resources/`,
    any folder named `<PREFIX>-<env>` (Elastic Beanstalk copies the bundle
    to `resources/environments/<id>/_runtime/_versions/<PREFIX>-<env>/`);
  - reads of the bucket's settings (`s3:GetBucket*`) and of its marker file
    `.elasticbeanstalk`;
  - `s3:PutObjectAcl` on the application's keys under `resources/`, only
    through Elastic Beanstalk (`aws:CalledVia`): the bucket has no
    public-access block, so a direct ACL write could make a file public;
  - production only: its own environment folder,
    `resources/environments/e-zkzmvdcb3g/`, where the deployment manifests
    are. The folder is named by the environment id, so no other
    environment's folder is reachable, not even one made later.
    **If the production environment is rebuilt it gets a new id**: put it in
    `bootstrap/iam/boundary-production.json` and in `OWN_EB_ENVIRONMENT_ID`
    (`tests/check_workflows.py`), then apply `bootstrap/` again. Until then
    a version deploy is refused in the new folder; the application itself
    keeps running.

  This covers every role the stack creates, the instance role too: it can
  now write in its own environment's folder (it could already write its
  own application's keys there). S3 does not say which object a refused
  call was for, and CloudTrail does not record object calls, so the list
  above is what the same update used when an administrator ran it
  (2026-12-10), not a proven minimum.
- **Reads of an Elastic Beanstalk stack that does not exist yet** (edge
  policy): allowed on `stack/awseb-*` only while the stack has no
  `elasticbeanstalk:environment-id` tag. This relies on CloudFormation
  giving the stack's tags to IAM on every read, as the Service Authorization
  Reference lists. Not yet confirmed against a real stack with the role
  itself: an administrator should confirm that `DescribeStackResource` and
  `GetTemplate` on another environment's stack are refused.
- **Launch check without tags** (edge policy): Auto Scaling dry-runs
  `ec2:RunInstances` without tags when it creates the group, so the role may
  run an instance from a launch template without tagging it. Only in its own
  subnets and security groups; an untagged instance would have to be removed
  by an administrator.
- The boundaries do not restrict which subnets and security groups the
  stack's own roles launch instances into; the apply roles do.
  Production/test crossing is still refused by the tag Deny.
- **Service wildcards in the boundaries**: a role the stack creates may
  call every Auto Scaling, CloudFormation, EC2 and load balancing action,
  but only on resources tagged with its own `Environment` and `Project`
  (Elastic Beanstalk drives these services with the caller's permissions,
  and a list of verbs was one failed deploy per missing verb). An action
  that takes no tagged resource is not granted by this: the tag condition
  cannot hold. So the role can now, on its own environment's resources,
  also stop, start or reboot instances, change the stack directly
  (change sets, stack policy), replace routes and instance profiles, and
  retag them within the stack's keys. One Deny limits the tag keys such a
  call may send. Another refuses the calls that take data or traffic out:
  console output, the Windows password, launch template data, images,
  snapshots, exports, traffic mirrors and VPC peering.
  `tests/check_workflows.py`
  keeps each boundary 100 characters under IAM's 6144, and checks against
  `tests/boundary-baseline/` (the boundaries live on 2026-12-10) that a
  change takes nothing away.
- RDS actions that name a source (`CopyDBSnapshot`,
  `RestoreDBInstanceToPointInTime`, `CreateDBInstanceReadReplica`) are
  authorised on the source ARN too: confirm with
  `aws iam simulate-principal-policy` at the first apply that neither role
  can use another project's database or snapshot as a source.
- **AWS's own Elastic Beanstalk files** (`ElasticBeanstalkAwsAssets`): each
  apply role may read (never write) objects in AWS's buckets
  `elasticbeanstalk-platform-assets-<region>` and
  `elasticbeanstalk-env-resources-<region>`. Elastic Beanstalk fetches its
  sample application and platform files from there with the caller's
  permissions when it creates an environment (the test build of 2026-12-05 UTC
  stopped on this read). The files are AWS's and public to its customers; the
  patterns cannot match the account's shared bucket (checked).
- **CloudFront read** (`ReadDistribution`, in the abac policy file only because it has room): each apply role may
  `cloudfront:GetDistribution` any distribution in the account, with or
  without tags. A deleted distribution has no tags, so a read allowed only by
  tag answers 403 where Terraform expects 404, and Terraform then cannot drop
  the distribution from its state: every later plan stops (the test destroy
  of 2026-12-04 needed a `terraform state rm` by hand). The read returns
  another project's distribution settings (origins, behaviours): no data, and
  no secret as long as no distribution keeps one in an origin custom header
  (none did on 2026-12-04). Updates and deletes stay tag-scoped (checked).
- **CloudFront tag-on-create** (`TagOnCreateCloudFront`): a new distribution
  has no tags when it is created with tags, so each apply role may
  `cloudfront:TagResource` any distribution with neither a `Project` nor an
  `Environment` tag (only that action, only on distributions; checked). An
  approved run could so adopt another project's untagged distribution and
  then manage it: a website misconfigured, no data. The live ones are denied by ID.
  The same holds for **ACM tag-on-create** (`TagOnCreateAcm`): RequestCertificate
  with tags authorises `acm:AddTagsToCertificate` on the new, untagged
  certificate, so an untagged certificate of another project could be adopted
  and then deleted if nothing uses it (one in use cannot be deleted). The live
  distributions' two certificates are denied by ID (`DenyHandBuiltLiveCertificates`).
- **`cloudfront:CreateFunction` and `CreateOriginAccessControl` on `*`** (they
  take no resource): either role may create a function under the other
  environment's name or use up account-wide CloudFront quotas. Availability
  only: a function does nothing until attached to a distribution the role owns.
- **Verify at the first test apply** that the launch-template user-data Deny
  (`DenyOwnLaunchTemplateDataReads`, `aws:ViaAWSService = false`) does not
  block Elastic Beanstalk or CloudFormation; an AccessDenied on
  `ec2:DescribeLaunchTemplateVersions` without "via a service" means it does.
- `iam.tf` grants the EB instance role `bedrock:Converse` and
  `bedrock:ConverseStream`, which are not IAM actions (Access Analyzer
  INVALID_ACTION): harmless, the calls are authorised as `InvokeModel*`.

Shared spend: Bedrock (`bedrock:InvokeModel*` is allowed to both stacks'
instance roles) bills the one account, and nothing separates the test
stack's model use from production's in the bill except the cost allocation
tags. OpenAI and Anthropic usage is separate only if the test Environment
has its own keys (below).

The account is not a throwaway: during a data-migration rehearsal it holds
a restored copy of a production snapshot, with real participant data, and it
always holds the live deployment.
**Approving a test run trusts that branch's code with the shared AWS account**,
within the test role's limits. Read the branch before you approve.

### One-time setup (the owner)

The apply roles, their policies and the boundaries are Terraform in
`bootstrap/` (next to the state bucket), applied **by a person with
administrator credentials, never by CI**: an apply role that could change its
own IAM could widen itself. `bootstrap/` renders the committed policies in
`bootstrap/iam/` (the files `tests/check_workflows.py` checks), replacing
each placeholder with a variable, and refuses to plan if any placeholder is
left, a policy is over IAM's size limit, the credentials are for another
account, or the GitHub OIDC provider is missing or lacks the audience
`sts.amazonaws.com`. Its state is `bootstrap/terraform.tfstate` in the state
bucket, outside the `<PREFIX>/<env>/` keys the apply roles can reach.

| Placeholder | Variable | Value |
|---|---|---|
| `<ACCOUNT_ID>` | `account_id` | `TF_AWS_ACCOUNT_ID` |
| `<PREFIX>` | `project_name` | `TF_PROJECT_PREFIX` |
| `<SES_FROM_DOMAIN>` | `ses_from_domain` | the SES sending domain, `bot.wwbp.org` |
| `<SITE_DOMAIN>` | `site_domain` | production's public name, `bot.wwbp.org` |
| `<ZONE_NAME>` | `zone_name` | the Route 53 zone (`dns_zone_name`), `wwbp.org` |
| `<ZONE_ID>` | `zone_id` | its hosted zone ID: `aws route53 list-hosted-zones-by-name --dns-name wwbp.org` |

Write them to `bootstrap/bootstrap.tfvars` (git ignores it):

```hcl
project_name    = "<PREFIX>"
account_id      = "<ACCOUNT_ID>"
ses_from_domain = "bot.wwbp.org"
site_domain     = "bot.wwbp.org"
zone_name       = "wwbp.org"
zone_id         = "<ZONE_ID>"
```

What it creates, for `<env>` = `production` and `test`:

1. **GitHub OIDC provider** `token.actions.githubusercontent.com` (audience
   `sts.amazonaws.com`): **not created**, only read. It is shared with other
   lab projects. Check with `aws iam list-open-id-connect-providers`; if
   missing, `aws iam create-open-id-connect-provider --url https://token.actions.githubusercontent.com --client-id-list sts.amazonaws.com`.
   No Terraform stack owns it: the workflows always pass
   `create_github_oidc_provider = false`. If an existing state already owns
   the provider (an older stack built with `create_github_oidc_provider =
   true`), its next plan shows the provider as deleted and the deletion
   check stops the run: move it out of that state with
   `terraform state rm aws_iam_openid_connect_provider.github_actions[0]`
   (by hand, with admin credentials) first.
2. **Permissions boundary** `<PREFIX>-terraform-boundary-<env>`, from
   `bootstrap/iam/boundary-<env>.json`. It caps every role the stack
   creates; Terraform always attaches it. **Roles that already exist** (a
   stack built before the boundary) must get it once, before the apply
   policies are granted: apply only the boundaries first
   (`-target='aws_iam_policy.this["boundary-<env>"]'`), then
   `aws iam put-role-permissions-boundary --role-name <role> --permissions-boundary arn:aws:iam::<ACCOUNT_ID>:policy/<PREFIX>-terraform-boundary-<env>`
   for each `<PREFIX>-<env>-*` role, then the full apply. The apply role
   cannot change a role's trust policy; that is an administrator's job.
3. **Apply role** `<PREFIX>-terraform-apply-<env>` (the workflow builds the
   ARN from this name), with no boundary of its own and a two-hour maximum
   session (the workflows ask for `role-duration-seconds: 7200`: a first
   production apply creates RDS, Elastic Beanstalk and CloudFront and can
   outlast one hour). Trust: `bootstrap/iam/apply-production-trust.json`
   (environment `production`, ref `refs/heads/main`) or
   `bootstrap/iam/apply-test-trust.json` (environment `test`, refs
   `refs/heads/main` and `refs/heads/test/*`). Permissions:
   5 customer managed policies (one would exceed IAM's 6144-character
   limit), each from its file, attached to the role:

   | Policy name | File (production) | File (test) |
   |---|---|---|
   | `<PREFIX>-terraform-apply-<env>-permissions` | `bootstrap/iam/apply-production-permissions.json` | `bootstrap/iam/apply-test-permissions.json` |
   | `<PREFIX>-terraform-apply-<env>-abac` | `bootstrap/iam/apply-production-abac.json` | `bootstrap/iam/apply-test-abac.json` |
   | `<PREFIX>-terraform-apply-<env>-guardrails` | `bootstrap/iam/apply-production-guardrails.json` | `bootstrap/iam/apply-test-guardrails.json` |
   | `<PREFIX>-terraform-apply-<env>-secrets` | `bootstrap/iam/apply-production-secrets.json` | `bootstrap/iam/apply-test-secrets.json` |
   | `<PREFIX>-terraform-apply-<env>-edge` | `bootstrap/iam/apply-production-edge.json` | `bootstrap/iam/apply-test-edge.json` |

   That is `<PREFIX>-terraform-apply-production-permissions`,
   `<PREFIX>-terraform-apply-production-abac`,
   `<PREFIX>-terraform-apply-production-guardrails`,
   `<PREFIX>-terraform-apply-production-secrets` and
   `<PREFIX>-terraform-apply-production-edge` for production, and
   `<PREFIX>-terraform-apply-test-permissions`,
   `<PREFIX>-terraform-apply-test-abac`,
   `<PREFIX>-terraform-apply-test-guardrails`,
   `<PREFIX>-terraform-apply-test-secrets` and
   `<PREFIX>-terraform-apply-test-edge` for test.
   They scope RDS, ElastiCache, Elastic
   Beanstalk, logs and S3 to `<PREFIX>-<env>` names, and EC2, load
   balancing, Auto Scaling, CloudFormation, CloudFront and ACM to the
   `Environment=<env>` / `Project=<PREFIX>` tags, and deny the other
   environment. If the first test apply fails with AccessDenied, fix the
   test policy narrowly (a name or tag scope, never a broad Allow: the
   account is shared with production) and carry the same fix to production
   in a pull request.

Bootstrap also creates the role **`<PREFIX>-iam-policy-check`**, which
ci.yml's "IAM policy check" job assumes (GitHub OIDC; trust
`bootstrap/iam/policy-check-trust.json`: this repository's pull requests and
its `staging` and `main` branches). Its one permission
(`bootstrap/iam/policy-check-permissions.json`, attached as
`<PREFIX>-terraform-policy-check-permissions`) is
`access-analyzer:ValidatePolicy`, which sends policy text to IAM Access
Analyzer and reads nothing in the account. The job runs
`bootstrap/validate.sh` and fails on any ERROR, SECURITY_WARNING or finding
not in `bootstrap/access-analyzer-allowlist.json` (each entry says why it is
accepted). It is not a required check; it skips with a warning on a fork's
pull request (no OIDC token, no secrets) and when staging.yml or
production.yml run ci.yml (they pass no secrets), and it fails until the
role exists.

**Run it** from `infra/terraform`, signed in as an administrator of the
account (`aws sts get-caller-identity`). Initialise the state, one of:

```bash
BUCKET=<PREFIX>-tfstate-<ACCOUNT_ID>

# The state bucket exists (aws s3api head-bucket --bucket "$BUCKET"):
terraform -chdir=bootstrap init -backend-config="bucket=$BUCKET"

# It does not exist yet: the first apply runs on local state and creates it,
# then the state moves into it.
printf 'terraform {\n  backend "local" {}\n}\n' > bootstrap/backend_override.tf
terraform -chdir=bootstrap init
#   ... plan and apply as below, then:
rm bootstrap/backend_override.tf
terraform -chdir=bootstrap init -migrate-state -backend-config="bucket=$BUCKET"
terraform -chdir=bootstrap state list   # the same resources, now read from the bucket
rm bootstrap/terraform.tfstate bootstrap/terraform.tfstate.backup   # a stale second copy
```

A local `bootstrap/terraform.tfstate` from an earlier run (setup.sh) moves
the same way: `init -migrate-state -backend-config="bucket=$BUCKET"`, then
remove the local files. If the
bucket exists but is in no bootstrap state (an older workflow created it),
adopt it before the first plan:

```bash
for r in aws_s3_bucket aws_s3_bucket_versioning aws_s3_bucket_server_side_encryption_configuration aws_s3_bucket_public_access_block; do
  terraform -chdir=bootstrap import -var-file=bootstrap.tfvars "$r.terraform_state" "$BUCKET"
done
```

Then **validate the policies with IAM Access Analyzer**, plan, **read the
plan**, and apply exactly that plan. CreatePolicy refuses some malformed
policies only at apply time and accepts others that grant less than they say
(a Deny whose condition never applies, an action that does not exist);
`validate.sh` renders every `bootstrap/iam/` file as bootstrap does, calls
`aws accessanalyzer validate-policy` (any credentials allowed that action;
it reads nothing in the account) and fails on a failed call, any ERROR or
SECURITY_WARNING, and any finding not in
`bootstrap/access-analyzer-allowlist.json`. Do not plan until it passes:

```bash
bash bootstrap/validate.sh bootstrap/bootstrap.tfvars
terraform -chdir=bootstrap plan -var-file=bootstrap.tfvars -out=bootstrap.tfplan
terraform -chdir=bootstrap apply bootstrap.tfplan
```

A first run adds 11 policies, 3 roles and 9 attachments (and the bucket and
`backend.hcl`, if new). It must not destroy or replace anything: stop if it
does. **Re-run plan and apply after any change to `bootstrap/iam/` or
`bootstrap/*.tf`** (once it is merged): CI checks the files, but only this
step changes the roles. A changed policy shows as an in-place update (IAM
keeps it as a new default version).

**Finishing the first apply (November 2026).** The first apply ran on local
state in the owner's `.claude/worktrees/bootstrap-run` checkout and stopped
part way: AWS refused four policies (MalformedPolicyDocument: both
boundaries and both guardrails). Its `bootstrap/terraform.tfstate` holds 15
entries: 6 policies (`permissions`, `abac` and `secrets` for each
environment), the 2 apply roles, the state bucket and its 3 settings,
`backend.hcl`, and the 2 data sources. Once the fix is merged, from that same
checkout (the state, `bootstrap.tfvars` and `backend_override.tf` are
untracked and stay where they are), with administrator credentials:

```bash
cd .claude/worktrees/bootstrap-run          # from the main checkout
git status --short                           # no tracked changes, or stop
git fetch origin && git switch --detach origin/staging
cd infra/terraform
cp bootstrap/terraform.tfstate bootstrap/terraform.tfstate.before-fix   # a spare copy
terraform -chdir=bootstrap init              # still the local backend (backend_override.tf)
terraform -chdir=bootstrap state list        # the 15 entries above
bash bootstrap/validate.sh bootstrap/bootstrap.tfvars
terraform -chdir=bootstrap plan -var-file=bootstrap.tfvars -out=bootstrap.tfplan
```

The plan must read **15 to add, 4 to change, 0 to destroy**: create the 4
refused policies (`boundary-<env>`, `apply-<env>-guardrails`), the
`<PREFIX>-iam-policy-check` role and its policy, and the 8 apply-role
attachments plus the policy check's; update in place `apply-<env>-abac` and
`apply-<env>-permissions` (IAM keeps each as a new default version). Nothing
else changes, nothing is replaced or destroyed: otherwise stop. Then apply
it, and move the state into the bucket:

```bash
terraform -chdir=bootstrap apply bootstrap.tfplan
BUCKET=<PREFIX>-tfstate-<ACCOUNT_ID>
rm bootstrap/backend_override.tf
terraform -chdir=bootstrap init -migrate-state -backend-config="bucket=$BUCKET"
terraform -chdir=bootstrap state list        # 30 entries, now read from the bucket
terraform -chdir=bootstrap plan -var-file=bootstrap.tfvars   # No changes.
rm bootstrap/terraform.tfstate bootstrap/terraform.tfstate.backup bootstrap/terraform.tfstate.before-fix bootstrap/bootstrap.tfplan
```

Then re-run the "IAM policy check" job of any open pull request: it now
assumes the role and passes.

**A role or policy already made by hand** (the old CLI steps): import it,
then plan; expect only in-place updates (tags, session length, policy text).
A replacement means the name differs: stop.

```bash
P=<PREFIX>; A=<ACCOUNT_ID>; E=test   # then E=production
terraform -chdir=bootstrap import -var-file=bootstrap.tfvars "aws_iam_role.apply[\"$E\"]" "$P-terraform-apply-$E"
terraform -chdir=bootstrap import -var-file=bootstrap.tfvars "aws_iam_policy.this[\"boundary-$E\"]" "arn:aws:iam::$A:policy/$P-terraform-boundary-$E"
for part in permissions abac guardrails secrets; do
  arn="arn:aws:iam::$A:policy/$P-terraform-apply-$E-$part"
  terraform -chdir=bootstrap import -var-file=bootstrap.tfvars "aws_iam_policy.this[\"apply-$E-$part\"]" "$arn"
  terraform -chdir=bootstrap import -var-file=bootstrap.tfvars "aws_iam_role_policy_attachment.apply[\"apply-$E-$part\"]" "$P-terraform-apply-$E/$arn"
done
```

**Rollback.** A policy change that breaks a deploy: revert the commit, then
plan and apply again (to undo at once, `aws iam list-policy-versions` and
`aws iam set-default-policy-version` on the previous version, and let the
next apply catch up). To stop managing the roles here without touching them
in AWS: `terraform -chdir=bootstrap state rm aws_iam_role_policy_attachment.apply aws_iam_role.apply aws_iam_policy.this`.
To cut CI off, decline its runs in the GitHub Environments. Do not run
`terraform destroy` here: the state bucket has `prevent_destroy`, and the
boundaries cap the stacks' roles.

In GitHub (**Settings**):

4. **Environments**:
   - `production`: **Required reviewers**: the owner and one senior
     colleague; **Prevent self-review**: off (the owner approves their own
     runs); **Deployment branches**: `main` only.
   - `test`: **Required reviewers**: the owner; **Deployment branches**: `main` and `test/*`
     (the same refs `apply-test-trust.json` accepts).
   Without required reviewers, anyone who can run workflows can apply.
5. **Environment secrets**: in `test`, `ADMIN_PANEL_PASSWORD` (production
   creates no admin at boot). The application's secrets are not GitHub
   secrets: an administrator creates `<PREFIX>-production/app` and
   `<PREFIX>-test/app` in Secrets Manager (technical reference, "Secrets"),
   and the apply roles may only look them up. The test stack uses its own
   `SECRET_KEY` and LLM API keys, scoped to it (a separate project or key with
   a low spending limit), never production's. Delete the old `DB_PASSWORD`,
   `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` and `SURVEY_INGEST_TOKEN` Environment
   secrets: nothing reads them. In `production` only: `GH_PAT`, if
   you use `write_deploy_secrets` (it can write repository secrets, so keep
   it out of the repository secrets, where any workflow run could read it).
6. **Repository secrets**: `TF_PROJECT_PREFIX`, `TF_AWS_ACCOUNT_ID` (the
   one account, 12 digits).
7. **Delete what is left of the old setup**: the Environments
   `plan-staging` and `plan-production`, the secrets `TF_PLAN_ROLE_ARN`,
   `TF_APPLY_ROLE_ARN`, `TF_PROD_ACCOUNT_ID` and `TF_TEST_ACCOUNT_ID`
   (wherever they were set), a repository-level `GH_PAT`, and, in AWS, the role
   `<PREFIX>-terraform-plan-staging` and any `<PREFIX>-terraform-apply-staging`
   role or `<PREFIX>-terraform-boundary-staging` policy. Keep the plain
   `AWS_*` repository secrets: `staging.yml` still deploys the hand-built dev
   site with them.

Then run the workflow from `main` or a `test/*` branch: environment `test`, action `apply`. The
test role cannot create the shared state bucket; `bootstrap/` created it
(or adopted it) above.

### The audit trail (CloudTrail)

`bootstrap/cloudtrail.tf` creates one trail, `<PREFIX>-management-events`,
for the whole account. A person applies it with the rest of `bootstrap/`.

- **It records** management events, read and write, in every region: who
  called which AWS API, when, from which address, and the error if AWS
  refused the call. Global services (IAM, STS, CloudFront) are included.
- **It does not record** data events: reads and writes of S3 objects, and
  Lambda invocations. It sends nothing to CloudWatch Logs, so there are no
  alarms and no Logs Insights queries.
- **The account is shared.** The trail records every team's API calls, not
  only ChatbotLab's.
- **The logs** are in the bucket `<PREFIX>-cloudtrail-<ACCOUNT_ID>`, as
  gzipped JSON under `AWSLogs/<account id>/CloudTrail/<region>/<yyyy>/<mm>/<dd>/`
  (`aws s3 ls --recursive s3://<PREFIX>-cloudtrail-<ACCOUNT_ID>/` lists
  them). A file arrives about five minutes after the call. S3
  deletes each file after 90 days.
- **Who can read them:** any user or role in the account whose own policy
  allows reading every S3 bucket (the administrators, for one). The bucket
  policy grants nobody else anything. It refuses the roles GitHub Actions and
  the application use (`<PREFIX>-*` and `github-actions-service-acc`).
- **Who can stop it:** an administrator. No apply role can: they have no
  CloudTrail write action and no grant on the bucket.

To look something up you do not need the bucket. `lookup-events` reads the
last 90 days of management events for one region (global services are in
`us-east-1`):

```bash
# Every refused call since a time:
aws cloudtrail lookup-events --region us-east-1 --start-time 2026-12-09T00:00:00Z \
  --query 'Events[].CloudTrailEvent' --output json \
  | jq -c '.[] | fromjson | select(.errorCode) | {eventTime, eventName, errorCode, errorMessage, who: .userIdentity.arn}'

# One API call by name, or everything one role session did:
aws cloudtrail lookup-events --lookup-attributes AttributeKey=EventName,AttributeValue=UpdateEnvironment --max-results 20
aws cloudtrail lookup-events --lookup-attributes AttributeKey=Username,AttributeValue=<role session name> --max-results 50
```

Read the files in the bucket when you need all regions at once, or proof
that nobody changed the logs:

```bash
aws cloudtrail get-trail-status --name <PREFIX>-management-events --query '[IsLogging,LatestDeliveryTime,LatestDeliveryError]'
aws cloudtrail validate-logs --trail-arn arn:aws:cloudtrail:us-east-1:<ACCOUNT_ID>:trail/<PREFIX>-management-events --start-time 2026-12-09T00:00:00Z
```

### Secrets in the state file

No application secret is in the state: RDS keeps the database password and
the application's keys are in `<PREFIX>-<env>/app`, which the apply roles may
look up but never read, write, restore or delete (`DenySecretValueCalls` in
the guardrails). The one value left is the test stack's throwaway
`admin_panel_password`. Older state versions in the versioned state bucket
still hold the previous database password, generated `SECRET_KEY` and API
keys: after the first apply with Secrets Manager, rotate the API keys that
were passed as variables (technical reference, "Secrets"). Every run still
needs an approval in its GitHub Environment, and pull requests get no AWS
access.

## Offline checks

`terraform test` checks the plan against a mocked AWS provider, so it needs no
account or credentials. CI runs it on every pull request:

```bash
terraform fmt -check -recursive
terraform init -backend=false && terraform validate && terraform test
```

`tests/check_workflows.py` reads the workflows, the IAM policies and the
settings files as text and fails if a known hazard comes back (destroy on
failure, a hardcoded environment, a shared state key, a missing state lock,
AWS access on a pull request, a role reaching the other environment, a
relaxed production setting). CI runs it in the same job:

```bash
python3 infra/terraform/tests/check_workflows.py   # from the repository root
```

## The test stack by hand

Prefer the workflow. By hand, Terraform runs with your own credentials, not
the test role (it trusts only GitHub), so none of its Denies apply, in the
account that also holds production and the live deployment. If you must,
run `setup.sh` with `environment = "test"` in `terraform.tfvars`, and read
the plan: every resource must be named `<PREFIX>-test-*`.

```bash
bash setup.sh
terraform destroy -var-file=terraform.tfvars -var-file=environments/test.tfvars
```

`environments/test.tfvars` turns deletion protection off and lets the
buckets be force-destroyed, so the destroy needs no extra steps. Use the
Destroy Infrastructure workflow for a stack the workflow built.

---

## Email (staff invites and password resets)

The application sends invites and password resets through Amazon SES, using
the instance role. Three variables control it:

| Variable | Sets | Value |
|---|---|---|
| `site_url` | `SITE_URL` | The public URL, e.g. `https://chatbot.mylab.org`. Empty: `https://<domain_name>` if a custom domain is set, otherwise unset (invites then fail with a warning in the admin). Production: `https://bot.wwbp.org` in `environments/production.tfvars` |
| `email_backend` | `EMAIL_BACKEND` | Empty for the default: `chatbot.email_backend.SESBackend` on production; on the test stack `django.core.mail.backends.console.EmailBackend` (emails go to the log), the only backend the test stack accepts, so a rehearsal never writes to real participants |
| `default_from_email` | `DEFAULT_FROM_EMAIL` | The sender. Empty for the default: `ChatbotLab <no-reply@bot.wwbp.org>` on production, none on the test stack |

With the SES backend, Terraform also gives the instance role one permission:
`ses:SendEmail` / `ses:SendRawEmail` on the sender's address and domain
identities only (on production `identity/no-reply@bot.wwbp.org` and
`identity/bot.wwbp.org`), only when the From address equals the sender.
Otherwise the role gets no SES permission.

**Terraform does not verify the sender or leave the SES sandbox. Do both by
hand, once per AWS account and region, before the first production apply.**
`bot.wwbp.org` is already verified (Easy DKIM, MAIL FROM `mail.bot.wwbp.org`)
and the production account is out of the sandbox; a new account needs:

1. In the SES console (same region as `aws_region`), open **Identities →
   Create identity**. Choose the domain of the sender (e.g. `mylab.org`), or
   the single address.
2. For a domain, add the DKIM CNAME records SES shows to the domain's DNS and
   wait for the status **Verified**. For an address, click the link in the
   confirmation email.
3. A new account is in the SES sandbox and can send only to verified
   addresses. In **Account dashboard → Request production access**, ask AWS to
   lift it. Until then, invites to other people are rejected.
4. Send a test: in the admin, invite a user, or use **Send set-password
   email** on an existing one.

These steps are manual because each needs a person: a DNS change or a click in
a mailbox, and a support request that AWS reviews.

---

## Ongoing development

### Deploying application changes

No Terraform involvement. Push to the branch:

```bash
git push origin staging     # → the hand-built dev site (dev.bot.wwbp.org)
git push origin main        # → production
```

GitHub Actions builds, syncs, and deploys automatically.

### Changing infrastructure

Edit the relevant `.tf` file, then preview and apply:

```bash
cd terraform
terraform plan -var-file=terraform.tfvars    # review what will change
terraform apply -var-file=terraform.tfvars   # apply it
```

Common changes:

**Scale up the application server:**
```hcl
# terraform.tfvars
eb_instance_type = "t3.medium"   # was t3.small
```

**Scale up the database:**
```hcl
# terraform.tfvars
db_instance_class = "db.t3.small"   # was db.t3.micro
```

**Rotate an API key:** change it in the `<project_name>-<environment>/app`
secret and restart the app (no Terraform run): see "Secrets" in
docs/deployment/technical-reference.rst.

**The edge (CloudFront, WAF, DNS):**
- CloudFront has the web ACL in `waf.tf`, matched to live production's: AWS
  anti-DDoS (live's settings), a 300-requests-per-IP-in-5-minutes rule that
  only counts, then IP reputation, common (8 KB body limit counted, not
  blocked), known bad inputs and SQLi. `waf_enabled` must stay true for
  production; `environments/test.tfvars` turns it off (about $11 a month).
- CloudFront reaches the load balancer https-only (TLS 1.2+) at
  `<prefix>-origin.<dns_zone_name>`, a CNAME Terraform writes in the existing
  Route 53 zone (`dns.tf`, default `wwbp.org`). The load balancer listens on
  443 only, with an ACM certificate for that name (DNS-validated by
  Terraform), and its security group admits only CloudFront. CloudFront sends
  the origin name as `Host` (AllViewerExceptHostHeader): the certificate is
  checked against it, and Django builds links from `SITE_URL`.
- Terraform reads the zone and writes only this stack's names; the apply
  roles may change no other record (see "One account, two roles").
- Known gap, as on live: the security group admits every CloudFront
  distribution (the managed prefix list), so someone else's distribution
  pointed at `<prefix>-origin.<zone>` reaches the load balancer without this
  web ACL. Follow-up: CloudFront adds a secret origin header and an ALB
  listener rule rejects requests without it.

**Add a custom domain** (a name in `dns_zone_name`):
1. Set `domain_name` in `environments/<env>.tfvars` and apply. Terraform
   creates the certificate in us-east-1, writes its validation record and
   attaches it to the distribution. The distribution does not claim the name
   yet and the name's DNS is untouched.
2. Set `cutover_dns = true` and apply: the distribution claims the name as an
   alias and Terraform points its A/AAAA records here (replacing what is
   there). A CloudFront alias can be on one distribution at a time, so if
   another distribution has the name, move it first. For production
   (`bot.wwbp.org`, held by the hand-built distribution) that is step 11 of
   `docs/deployment/data-migration.rst`.

### Viewing Terraform state

```bash
terraform state list                              # all resources
terraform state show aws_db_instance.main         # one resource in detail
terraform output                                  # all outputs
terraform output -raw redis_url                   # one sensitive output
```

### If something goes wrong mid-apply

Terraform stores what it completed in the state file. Re-running apply is safe —
it only creates or updates what is missing or changed.

```bash
terraform apply -var-file=terraform.tfvars   # picks up from where it left off
```

---

## Manual deployment

After `setup.sh` completes and the infrastructure is up, deploy the app manually:

### Backend (Django on Elastic Beanstalk)

```bash
cd api
pip install awsebcli
eb init <project-prefix> --platform docker --region us-east-1
eb use <project-prefix>-test-env
eb deploy
```

On first deploy, set the FRONTEND_URL env var (CloudFront domain from `terraform output frontend_url`):

```bash
CF_DOMAIN=$(cd terraform && terraform output -raw frontend_url)
aws elasticbeanstalk update-environment \
  --environment-name <project-prefix>-test-env \
  --option-settings Namespace=aws:elasticbeanstalk:application:environment,OptionName=FRONTEND_URL,Value="https://${CF_DOMAIN}"
```

To create a Django admin superuser on first deploy, set these env vars before `eb deploy`:

```bash
aws elasticbeanstalk update-environment \
  --environment-name <project-prefix>-test-env \
  --option-settings \
    Namespace=aws:elasticbeanstalk:application:environment,OptionName=DJANGO_SUPERUSER_PASSWORD,Value="YourPassword" \
    Namespace=aws:elasticbeanstalk:application:environment,OptionName=DJANGO_SUPERUSER_USERNAME,Value="admin" \
    Namespace=aws:elasticbeanstalk:application:environment,OptionName=DJANGO_SUPERUSER_EMAIL,Value="admin@example.com"
# Wait for env to be Ready, then deploy
eb deploy
# Remove the password var after the user is created
aws elasticbeanstalk update-environment \
  --environment-name <project-prefix>-test-env \
  --options-to-remove Namespace=aws:elasticbeanstalk:application:environment,OptionName=DJANGO_SUPERUSER_PASSWORD
```

### Frontend (React on S3 + CloudFront)

```bash
cd react-frontend    # or wherever the React app lives
npm ci
npm run build
# Sync to S3
aws s3 sync build/ s3://$(cd ../terraform && terraform output -raw frontend_bucket_name) --delete
# Invalidate CloudFront cache
aws cloudfront create-invalidation \
  --distribution-id $(cd ../terraform && terraform output -raw cloudfront_distribution_id) \
  --paths "/*"
```

### Access

| URL | What |
|---|---|
| `https://<cloudfront-domain>/` | React frontend |
| `https://<cloudfront-domain>/api/` | Django REST API |
| `https://<cloudfront-domain>/api/admin/` | Django admin (login with superuser credentials above) |
| `https://<cloudfront-domain>/api/health/ready/` | Readiness check (database + cache) |

---

## Pending

### Performance testing

Not yet done. Suggested baseline before any load test:

1. **Health endpoint** — `curl https://<cf-domain>/api/health/ready/` should return 200 in < 200 ms
2. **API under load** — use `ab` or `k6` against `/api/` endpoints; watch EB CPU and RDS connections
3. **WebSocket** — verify the `/ws/` path stays open under concurrent connections
4. **CloudFront cache hit rate** — check CloudFront metrics in the AWS console after serving real traffic

---

## Migration window

`migration_window = true` (default `false`) adds what the cutover copy needs
inside AWS (`migration.tf`): this attempt's snapshot
(`migration_source_snapshot`, `<prefix>-<env>-migration-source-YYYYMMDD-HHMM`;
the plan refuses one that is unencrypted or older than
`migration_freeze_time`) restored privately into the database subnets, security groups that let only
the copy task reach it, a log group, and an ECS execution role that reads
exactly the two databases' RDS-managed secrets. The task definition is an
output; an administrator registers and runs it (runbook, "The in-AWS
runner"). While the window is open the Elastic Beanstalk environment is held
at 0 instances. Everything is named in the apply roles' existing scope, so it needs
**no IAM change and no bootstrap re-apply**.

Known limits:

- The apply roles get no ECS permissions on purpose: Terraform would need
  `ecs:DescribeTaskDefinition` and `ecs:DeregisterTaskDefinition`, which take
  no resource, on every project's task definitions in the shared account.
  The cost is three administrator commands (create cluster, register,
  deregister) per window.
- The task pulls a public image (pinned by digest) and installs the MariaDB
  client from Debian at start (pinned by version, over HTTPS); a Debian
  security update that replaces that version makes the task fail until the
  pin is updated. Follow-up: a prebuilt image in a private ECR repository.
- The stack has no VPC endpoints, so the task (public subnet, public address,
  no ingress) reaches Secrets Manager, CloudWatch, Debian and GitHub over 443.
- The task's log is CloudWatch. The runner prints no query rows, dbcopy hashes
  non-integer keys, but a database server's own error text (a duplicate-key
  message during a restore) can quote a value.
- While the window is open, a principal in the shared account with broad
  `iam:PassRole` and `ecs:RunTask` could run a task with the runner's
  execution role and so read both databases' master secrets. Such a principal
  is an administrator in practice; the role exists only for the window, so
  keep the window short and close it as soon as the copy is proven.
- `manage_master_user_password` on a snapshot restore is applied by the
  provider after the restore; the test-stack rehearsal is the first real
  proof of it (the offline tests mock AWS).

---

## File reference

| File | What it does |
|---|---|
| `bootstrap/main.tf` | Creates the S3 bucket for Terraform state. Run once per AWS account. |
| `bootstrap/cloudtrail.tf` | The account's CloudTrail trail (management events) and its log bucket |
| `main.tf` | AWS provider (v6.4) and empty S3 backend declaration |
| `variables.tf` | All input variables with descriptions |
| `locals.tf` | Shared naming convention and common tags |
| `vpc.tf` | VPC, subnets, internet gateway, route tables, subnet groups |
| `security_groups.tf` | Firewall rules — ALB → instances → database/cache chain |
| `iam.tf` | EB instance profile, EB service role, GitHub OIDC role |
| `rds.tf` | MySQL 8.4 database |
| `elasticache.tf` | Redis Serverless cache |
| `s3.tf` | Frontend assets bucket and application data bucket |
| `cloudfront.tf` | CloudFront distribution with OAC and SPA routing |
| `elasticbeanstalk.tf` | EB application and environment — all env vars wired here |
| `migration.tf` | Cutover copy, `migration_window` only: the restored old database and the one-off copy task (runbook: `docs/deployment/data-migration.rst`) |
| `outputs.tf` | Printed after apply: URLs, GitHub secrets, debug values |
| `terraform.tfvars.example` | Copy to `terraform.tfvars` and fill in secrets |
| `setup.sh` | One-command deploy: bootstrap → init → plan → apply → print secrets |
