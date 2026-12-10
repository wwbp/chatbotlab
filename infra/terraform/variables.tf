# -----------------------------------------------------------------------------
# variables.tf — every input this configuration accepts
#
# Sensitive variables (marked sensitive = true) are never printed in plan
# output, but their values are stored in state in clear text (the bucket is
# encrypted at rest; anyone who can read it can read them). So the only one
# left is the test stack's throwaway admin password; the application's
# secrets are in Secrets Manager (secrets.tf).
#
# Fill in actual values in terraform.tfvars (copy from terraform.tfvars.example).
# -----------------------------------------------------------------------------

# -----------------------------------------------------------------------
# Core deployment settings
# -----------------------------------------------------------------------

variable "aws_region" {
  description = "The AWS region where I deploy all infrastructure. I default to us-east-1 because that is where the existing ElastiCache cluster and EB environment live."
  type        = string
  default     = "us-east-1"
}

variable "project_name" {
  description = "A short identifier prepended to every resource name I create. It is chatbotlab, the project's one name (docs/naming.md), and also becomes the Project tag every resource carries. Once a stack exists, changing it recreates every resource of that stack, the database included, so set it once and leave it. Deliberately has no default — the CI workflows pass it via TF_VAR_project_name from the TF_PROJECT_PREFIX secret, and a wrong or empty value here would rename every resource, so I fail loudly instead of guessing."
  type        = string

  validation {
    condition     = length(var.project_name) > 0
    error_message = "project_name must not be empty — set TF_PROJECT_PREFIX (CI) or project_name in terraform.tfvars (local)."
  }
}

variable "environment" {
  description = "Which deployment environment I am provisioning: production (study data, in the production AWS account) or test (the on-demand stack, applied and destroyed when needed; it shares the production account, with every resource named <project>-test)."
  type        = string
  validation {
    condition     = contains(["test", "production"], var.environment)
    error_message = "I only accept 'test' or 'production' as valid environments."
  }
}

# -----------------------------------------------------------------------
# Data safety. The defaults are production's; only the test stack may relax
# them (environments/test.tfvars). Production refuses any relaxation.
# -----------------------------------------------------------------------

variable "deletion_protection" {
  description = "RDS deletion protection. Must stay true for production; the test stack turns it off so it can be destroyed on demand."
  type        = bool
  default     = true
  validation {
    condition     = var.deletion_protection || var.environment == "test"
    error_message = "Only the test stack may turn deletion_protection off."
  }
}

variable "backup_retention_period" {
  description = "Days of RDS automated backups (point-in-time restore window). At least 7 for production; the test stack may keep fewer."
  type        = number
  default     = 7
  validation {
    condition     = var.backup_retention_period >= 7 || var.environment == "test"
    error_message = "Production must keep at least 7 days of backups; only the test stack may keep fewer."
  }
}

variable "force_destroy_buckets" {
  description = "Let terraform destroy delete the S3 buckets with their objects. Only for the test stack: production's data bucket holds participant uploads."
  type        = bool
  default     = false
  validation {
    condition     = !var.force_destroy_buckets || var.environment == "test"
    error_message = "Only the test stack may force-destroy its buckets."
  }
}

# -----------------------------------------------------------------------
# Secrets. The application's (Django's SECRET_KEY, the OpenAI and Anthropic
# keys, the survey token) are not variables: they live in the Secrets
# Manager secret <project>-<environment>/app, which a person fills once
# (secrets.tf), and RDS keeps the database password. None of them is in
# Terraform state.
# -----------------------------------------------------------------------

variable "admin_panel_password" {
  description = "Test stack only: the password of the 'admin' superuser that api/entrypoint.sh creates in the empty database (DJANGO_SUPERUSER_PASSWORD). Production ignores it: its database has the real admins, and it creates no account at boot."
  type        = string
  sensitive   = true
  default     = ""

  validation {
    condition     = var.environment != "test" || var.admin_panel_password != ""
    error_message = "The test stack needs admin_panel_password: its database starts empty, and the admin account is the only way into /api/admin/."
  }
}

# -----------------------------------------------------------------------
# Email — staff invites and password resets
# -----------------------------------------------------------------------

variable "site_url" {
  description = "The public URL of the site, e.g. https://chatbot.mylab.org, with no trailing slash. The application builds invite and password-reset links from it (SITE_URL). Leave empty to use https://<domain_name> when a custom domain is set. With neither set, invites fail with a warning in the admin."
  type        = string
  default     = ""
}

variable "email_backend" {
  description = "The Django email backend (EMAIL_BACKEND). Leave empty for the default: chatbot.email_backend.SESBackend (Amazon SES) on production, django.core.mail.backends.console.EmailBackend (the log) on the test stack, which may use nothing else."
  type        = string
  default     = ""

  validation {
    condition     = var.environment != "test" || contains(["", "django.core.mail.backends.console.EmailBackend"], var.email_backend)
    error_message = "The test stack prints emails to its log, so a rehearsal never writes to real participants."
  }
}

variable "default_from_email" {
  description = "The sender of invites and password resets (DEFAULT_FROM_EMAIL), as an address or as 'Name <address>', e.g. \"ChatbotLab <no-reply@mylab.org>\". With the SES backend, the instance role may send from exactly that address. Leave empty for the default: ChatbotLab <no-reply@bot.wwbp.org> on production, the application's own default on the test stack."
  type        = string
  default     = ""

  validation {
    condition     = var.default_from_email == "" || can(regex("^[^@\\s<>]+@[^@\\s<>]+$", trimspace(try(regex("<([^<>]*)>\\s*$", var.default_from_email)[0], var.default_from_email))))
    error_message = "default_from_email must be an address (no-reply@mylab.org) or a name and an address (ChatbotLab <no-reply@mylab.org>)."
  }
}

# -----------------------------------------------------------------------
# GitHub — used to set up passwordless CI/CD via OIDC
# -----------------------------------------------------------------------

variable "github_org" {
  description = "The GitHub organization (or username) that owns this repository. I use this to restrict which GitHub Actions workflows can assume the deployment IAM role."
  type        = string
  default     = "wwbp"
}

variable "github_repo" {
  description = "The GitHub repository name (without the org prefix). I use this alongside github_org to scope OIDC trust to exactly this repo. It is the repository name, which happens to equal project_name (chatbotlab); the two are separate variables because OIDC trust must follow the repository even if it is renamed or forked."
  type        = string
  default     = "chatbotlab"
}

variable "github_org_id" {
  description = "Numeric GitHub organization ID, used for the immutable OIDC subject claim (repo:<org>@<org_id>/...). GitHub issues subjects carrying these IDs so a trust policy cannot be satisfied by re-creating a deleted org or repo under the same name; a policy matching only the name-based format stops working once they are issued. Leave empty to trust the name-based format alone. Find it with: gh api orgs/<org> --jq .id"
  type        = string
  default     = "42522115" # wwbp
}

variable "github_repo_id" {
  description = "Numeric GitHub repository ID, the counterpart to github_org_id for the immutable OIDC subject claim. Leave empty to trust the name-based format alone. Find it with: gh api repos/<org>/<repo> --jq .id"
  type        = string
  default     = "882137210" # wwbp/chatbotlab
}

# -----------------------------------------------------------------------
# Instance sizing
# -----------------------------------------------------------------------

variable "eb_instance_type" {
  description = "The EC2 instance type I use for the Elastic Beanstalk application servers. t3.small is a good starting point — upgrade to t3.medium if the app feels slow under load."
  type        = string
  default     = "t3.small"
}

variable "eb_max_instances" {
  description = "The maximum number of EC2 instances the auto-scaling group can launch. 1 suits most studies; increase it if you expect hundreds of simultaneous conversations."
  type        = number
  default     = 1
}

variable "db_instance_class" {
  description = "The RDS instance class for the MySQL database. db.t3.micro is free-tier eligible and sufficient for the test stack. Consider db.t3.small or db.t3.medium for production."
  type        = string
  default     = "db.t3.micro"
}

variable "domain_name" {
  description = "Optional custom domain to serve the chatbot from (e.g. chatbot.mylab.org), a name in dns_zone_name. Leave empty to use the auto-assigned CloudFront URL (https://xxxx.cloudfront.net). If set, I create a certificate in us-east-1, validate it with a record in the Route 53 zone and attach it to the distribution. The distribution claims the name and the public DNS record moves to it only with cutover_dns."
  type        = string
  default     = ""
  validation {
    condition     = var.domain_name == "" || endswith(var.domain_name, ".${var.dns_zone_name}")
    error_message = "domain_name must be a name in dns_zone_name: Terraform writes its certificate and alias records there."
  }
}

variable "create_github_oidc_provider" {
  description = "Set to false if a GitHub Actions OIDC provider already exists in this AWS account. Each account allows exactly one OIDC provider per URL — creating a second one for token.actions.githubusercontent.com will fail. Check with: aws iam list-open-id-connect-providers"
  type        = bool
  default     = true
}

# -----------------------------------------------------------------------
# Edge: CloudFront's web ACL and DNS
# -----------------------------------------------------------------------

variable "waf_enabled" {
  description = "Put the web ACL in waf.tf (the live production distribution's rules) in front of CloudFront. It costs about $11 a month plus $0.60 per million requests. Must stay true for production; the test stack may turn it off."
  type        = bool
  default     = true
  validation {
    condition     = var.waf_enabled || var.environment == "test"
    error_message = "Only the test stack may turn the web ACL off."
  }
}

variable "dns_zone_name" {
  description = "The public Route 53 hosted zone, already in this account, that holds this stack's DNS records: <prefix>-origin.<zone> (CloudFront's name for the load balancer) and, with domain_name, the certificate validation and alias records. Terraform reads the zone and adds only those names; it never manages the zone or its other records."
  type        = string
  default     = "wwbp.org"
}

variable "cutover_dns" {
  description = "Move domain_name to this stack: the distribution claims it as an alias, and its A/AAAA records in the zone point here (replacing what is there). Set only at the cutover, after the old distribution has given up the alias (docs/deployment/data-migration.rst, step 11)."
  type        = bool
  default     = false
  validation {
    condition     = !var.cutover_dns || var.domain_name != ""
    error_message = "cutover_dns needs domain_name: it moves that name to this stack."
  }
}

# -----------------------------------------------------------------------
# Database bastion (bastion.tf)
# -----------------------------------------------------------------------

variable "bastion_public_keys" {
  description = "SSH public keys (one line each, as in id_ed25519.pub) of the people who may tunnel to the database. Empty: no bastion exists."
  type        = list(string)
  default     = []

  validation {
    condition = alltrue([
      for k in var.bastion_public_keys :
      can(regex("^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)) [A-Za-z0-9+/=]+( [A-Za-z0-9@._-]+)?$", k))
    ])
    error_message = "Each entry must be one SSH PUBLIC key line: type, key, optional name (letters, digits, @ . _ -). Never a private key."
  }
}

variable "bastion_allowed_cidrs" {
  description = "The public addresses that may open SSH to the bastion, each as a single address: \"203.0.113.7/32\"."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for c in var.bastion_allowed_cidrs : can(cidrhost(c, 0)) && endswith(c, "/32")])
    error_message = "Each entry must be one IPv4 address ending in /32. A range, or 0.0.0.0/0, would open SSH to strangers."
  }
}

# -----------------------------------------------------------------------
# Data migration window (migration.tf; docs/deployment/data-migration.rst)
# -----------------------------------------------------------------------

variable "migration_window" {
  description = "Only during the cutover: restore the snapshot <prefix>-<environment>-migration-source into this stack's private subnets and define the one-off task that copies it into the database. Off, nothing of it exists."
  type        = bool
  default     = false
}

variable "migration_source_database" {
  description = "The database name inside the restored snapshot (the old environment's EB-managed RDS uses ebdb)."
  type        = string
  default     = "ebdb"
}

variable "migration_code_ref" {
  description = "The git ref the migration task downloads scripts/migration/ from. The task refuses scripts that differ from the checkout this stack was applied from, so this only has to name a ref holding the same files."
  type        = string
  default     = "main"
}

variable "migration_source_snapshot" {
  description = "With migration_window: the encrypted copy of this attempt's final snapshot of the old database, named <project>-<environment>-migration-source-YYYYMMDD-HHMM (UTC). A new name per attempt, so a retried window can never restore an earlier attempt's snapshot."
  type        = string
  default     = ""

  validation {
    condition     = !var.migration_window || can(regex("^${var.project_name}-${var.environment}-migration-source-[0-9]{8}-[0-9]{4}$", var.migration_source_snapshot))
    error_message = "With migration_window, migration_source_snapshot must be <project>-<environment>-migration-source-YYYYMMDD-HHMM."
  }
}

variable "migration_freeze_time" {
  description = "With migration_window: when the old app was taken offline (runbook step 4), RFC 3339 in UTC, e.g. 2026-12-01T10:00:00Z. The snapshot must have been taken after it."
  type        = string
  default     = ""

  validation {
    condition     = !var.migration_window || can(formatdate("YYYY", var.migration_freeze_time))
    error_message = "With migration_window, migration_freeze_time must be an RFC 3339 time (2026-12-01T10:00:00Z): when the old app went offline."
  }
}
