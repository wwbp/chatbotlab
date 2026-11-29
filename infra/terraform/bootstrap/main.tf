# -----------------------------------------------------------------------------
# Bootstrap — run this ONCE before anything else.
#
# I create an S3 bucket to store Terraform state remotely so every deploy
# reads and writes the same source of truth.
#
# The bucket is named <project_name>-tfstate-<account id>, the same name the
# Deploy Infrastructure workflow creates and looks for, so a local run and the
# workflow always share one bucket.
#
# After `terraform apply` here, a file called backend.hcl is written to the
# terraform/ directory above. It names the bucket and region. The state key is
# not in it: it contains the environment, so setup.sh passes it at init time.
# You never commit backend.hcl to git.
#
# I also create the roles GitHub Actions assumes, <project_name>-terraform-
# apply-<env>, with their policies from the committed iam/*.json (the files
# tests/check_workflows.py checks). A person applies this, never CI: an apply
# role must not be able to create or widen itself. See ../README.md,
# "One-time setup (the owner)".
#
# My own state is in the state bucket under bootstrap/, outside the
# <project_name>/<env>/ keys the apply roles can reach.
# -----------------------------------------------------------------------------

terraform {
  required_version = ">= 1.11"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.4"
    }
    local = {
      source  = "hashicorp/local"
      version = "~> 2.5"
    }
  }
  # bucket comes from -backend-config (README); a first run, before the bucket
  # exists, uses a local backend_override.tf and then -migrate-state.
  backend "s3" {
    key          = "bootstrap/terraform.tfstate"
    region       = "us-east-1"
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region = var.aws_region
  # Checked again when a saved plan is applied, whatever credentials are set then.
  allowed_account_ids = [var.account_id]
}

variable "aws_region" {
  type    = string
  default = "us-east-1"
}

# No default on purpose: this prefixes the Terraform state bucket, which names
# live AWS infrastructure. setup.sh passes the value from terraform.tfvars and
# the CI workflows pass it from the TF_PROJECT_PREFIX secret.
variable "project_name" {
  type = string
  # 16 characters at most (it is chatbotlab): tests/check_workflows.py checks
  # that every policy fits IAM's 6144 characters with a prefix this long, and
  # the boundaries repeat it in every Deny, so a longer one would not fit.
  # Lowercase: the state bucket's name.
  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{0,15}$", var.project_name))
    error_message = "project_name: lowercase letters, digits and -, 16 characters at most."
  }
}

# The 12-digit account the roles are for (TF_AWS_ACCOUNT_ID). Credentials for
# any other account are refused before anything is planned.
variable "account_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id is the 12-digit AWS account ID."
  }
}

# The remaining placeholders in iam/*.json.
variable "ses_from_domain" {
  type = string
  validation {
    condition     = trimspace(var.ses_from_domain) != ""
    error_message = "ses_from_domain must be set."
  }
}
variable "site_domain" {
  type = string
  validation {
    condition     = trimspace(var.site_domain) != ""
    error_message = "site_domain must be set."
  }
}
variable "zone_name" {
  type = string
  validation {
    condition     = trimspace(var.zone_name) != ""
    error_message = "zone_name must be set."
  }
}
variable "zone_id" {
  type = string
  validation {
    condition     = trimspace(var.zone_id) != ""
    error_message = "zone_id must be set."
  }
}

data "aws_caller_identity" "current" {
  lifecycle {
    postcondition {
      condition     = self.account_id == var.account_id
      error_message = "These credentials are for account ${self.account_id}, not ${var.account_id}."
    }
  }
}

resource "aws_s3_bucket" "terraform_state" {
  bucket = "${var.project_name}-tfstate-${data.aws_caller_identity.current.account_id}"

  lifecycle {
    prevent_destroy = true
  }

  tags = {
    Project   = var.project_name
    Purpose   = "terraform-state"
    ManagedBy = "terraform-bootstrap"
  }
}

resource "aws_s3_bucket_versioning" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id

  # Destroying this would quietly unprotect the bucket (versioning: suspend it).
  lifecycle {
    prevent_destroy = true
  }

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id

  # Destroying this would quietly unprotect the bucket (versioning: suspend it).
  lifecycle {
    prevent_destroy = true
  }

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_public_access_block" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id

  # Destroying this would quietly unprotect the bucket (versioning: suspend it).
  lifecycle {
    prevent_destroy = true
  }

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "local_file" "backend_config" {
  filename        = "${path.module}/../backend.hcl"
  file_permission = "0600"

  content = <<-EOT
    # Generated by terraform/bootstrap — do not edit by hand.
    bucket  = "${aws_s3_bucket.terraform_state.bucket}"
    region  = "${var.aws_region}"
    encrypt = true
  EOT
}

# --- The apply roles ---------------------------------------------------------

# Shared with MeetLab and other lab projects: referenced, never managed here.
data "aws_iam_openid_connect_provider" "github" {
  url = "https://token.actions.githubusercontent.com"
  lifecycle {
    postcondition {
      condition     = contains(self.client_id_list, "sts.amazonaws.com")
      error_message = "The GitHub OIDC provider must list the audience sts.amazonaws.com."
    }
  }
}

locals {
  envs  = ["production", "test"]
  parts = ["permissions", "abac", "guardrails", "secrets", "edge"]

  # iam/<stem>.json becomes the policy <project_name>-terraform-<stem>.
  attachments = { for p in setproduct(local.envs, local.parts) : "apply-${p[0]}-${p[1]}" => p[0] }
  # stem => its tag set (an environment, or the policy check's).
  policy_env = merge(local.attachments, { for e in local.envs : "boundary-${e}" => e },
  { "policy-check-permissions" = "policy-check" })

  docs = { for stem in concat(keys(local.policy_env), [for e in local.envs : "apply-${e}-trust"], ["policy-check-trust"]) :
    stem => replace(replace(replace(replace(replace(replace(file("${path.module}/iam/${stem}.json"),
      "<ACCOUNT_ID>", var.account_id),
      "<PREFIX>", var.project_name),
      "<SES_FROM_DOMAIN>", var.ses_from_domain),
      "<SITE_DOMAIN>", var.site_domain),
      "<ZONE_NAME>", var.zone_name),
    "<ZONE_ID>", var.zone_id)
  }
  # IAM's count: no whitespace. jsonencode escapes < > & as six characters, so
  # this errs high, never low.
  size = { for stem, doc in local.docs : stem => length(jsonencode(jsondecode(doc))) }

  tags = merge({ for e in local.envs : e => { Project = var.project_name, Environment = e, ManagedBy = "bootstrap" } },
  { policy-check = { Project = var.project_name, Purpose = "iam-policy-check", ManagedBy = "bootstrap" } })
}

resource "aws_iam_policy" "this" {
  for_each = local.policy_env
  name     = "${var.project_name}-terraform-${each.key}"
  policy   = local.docs[each.key]
  tags     = local.tags[each.value]

  lifecycle {
    precondition {
      condition     = !can(regex("<[A-Z_]+>", local.docs[each.key]))
      error_message = "iam/${each.key}.json still has a placeholder after rendering: set every variable."
    }
    precondition {
      condition     = local.size[each.key] <= 6144
      error_message = "iam/${each.key}.json renders to ${local.size[each.key]} characters; IAM allows 6144."
    }
  }
}

resource "aws_iam_role" "apply" {
  for_each           = toset(local.envs)
  name               = "${var.project_name}-terraform-apply-${each.key}"
  assume_role_policy = local.docs["apply-${each.key}-trust"]
  # Two hours: a first production apply creates RDS, Elastic Beanstalk and
  # CloudFront in sequence and can outlast one; credentials expiring mid-apply
  # leave the lock held and resources missing from the state. The workflows'
  # role-duration-seconds must not exceed this.
  max_session_duration = 7200
  # No permissions_boundary: the boundary caps the roles the stack creates.
  tags = local.tags[each.key]

  # Trust files hold only <ACCOUNT_ID> (12 digits), so their size is fixed:
  # tests/check_workflows.py checks it, and that they have no other placeholder.
  lifecycle {
    precondition {
      condition     = jsondecode(local.docs["apply-${each.key}-trust"]).Statement[0].Principal.Federated == data.aws_iam_openid_connect_provider.github.arn
      error_message = "iam/apply-${each.key}-trust.json must trust the account's GitHub OIDC provider."
    }
  }
}

resource "aws_iam_role_policy_attachment" "apply" {
  for_each   = local.attachments
  role       = aws_iam_role.apply[each.value].name
  policy_arn = aws_iam_policy.this[each.key].arn
}

# --- The IAM policy check (ci.yml) --------------------------------------------

# Assumed by ci.yml's "IAM policy check" job on this repository's pull
# requests and its staging and main branches (iam/policy-check-trust.json).
# Its one permission, access-analyzer:ValidatePolicy, sends policy text to
# IAM Access Analyzer and reads nothing in the account
# (iam/policy-check-permissions.json).
resource "aws_iam_role" "policy_check" {
  name                 = "${var.project_name}-iam-policy-check"
  assume_role_policy   = local.docs["policy-check-trust"]
  max_session_duration = 3600
  tags                 = local.tags["policy-check"]

  lifecycle {
    precondition {
      condition     = jsondecode(local.docs["policy-check-trust"]).Statement[0].Principal.Federated == data.aws_iam_openid_connect_provider.github.arn
      error_message = "iam/policy-check-trust.json must trust the account's GitHub OIDC provider."
    }
  }
}

resource "aws_iam_role_policy_attachment" "policy_check" {
  role       = aws_iam_role.policy_check.name
  policy_arn = aws_iam_policy.this["policy-check-permissions"].arn
}

output "policy_check_role_arn" {
  value = aws_iam_role.policy_check.arn
}

output "apply_role_arns" {
  value = { for e, r in aws_iam_role.apply : e => r.arn }
}

output "state_bucket_name" {
  value = aws_s3_bucket.terraform_state.bucket
}
