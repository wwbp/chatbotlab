# -----------------------------------------------------------------------------
# migration.tf — the cutover copy, run inside AWS (migration_window only)
#
# The copy (scripts/migration/dbcopy.py) used to run from a laptop through an
# SSM port-forward, which stalled mid-stream in a rehearsal. In the window it
# runs here instead, with no cross-VPC networking:
#
#   old database ──snapshot──▶ encrypted copy migration_source_snapshot
#                                   │ restored by this file, private, into
#                                   ▼ this stack's database subnets
#   migration source (MySQL 8.0) ◀──3306── runner (Fargate task) ──3306──▶ database
#
# The runner is a one-off ECS Fargate task (image: Debian's python 3.12,
# pinned by digest, with MariaDB's client installed at an exact version at
# start, the client CI's tests use). It runs
# scripts/migration/runner.py, which gives every dbcopy step a time limit and
# retries only timeouts. ECS injects both databases' credentials from their
# RDS-managed secrets through the execution role; the task has no task role,
# so nothing in the container can call AWS. Logs go to CloudWatch.
#
# Terraform defines the task but does not register or run it: an
# administrator registers the definition from `terraform output
# migration_runner`, runs it and deregisters it (runbook). So the apply roles
# get no ECS permissions (they would need ecs:DescribeTaskDefinition on "*",
# which reads every project's task definitions in the shared account), and a
# workflow can never start a task that reads study data.
#
# Everything here exists only while migration_window is true; turning it off
# again (an apply with allow_destroy) deletes the restored source, the log
# group, the role and the security groups. The original snapshot is not
# Terraform's and stays.
#
# Names: everything is <prefix>-<env>-*, and the log group sits under
# /aws/elasticbeanstalk/<prefix>-<env>-*, which the apply roles and the
# boundary already cover (bootstrap/iam/); no IAM change was needed.
# -----------------------------------------------------------------------------

locals {
  migration      = var.migration_window ? 1 : 0
  migration_name = "${local.name_prefix}-migration-runner"
  # The scripts the task downloads; it refuses any whose SHA-256 is not this
  # checkout's, so a moved ref can only make it fail, never run other code.
  # Pinned: this task holds both databases' credentials. The image by digest
  # (python:3.12-slim-bookworm on 2026-11-28; Debian 12 has MariaDB 10.11, the
  # client CI's tests use). The client by exact version: when Debian replaces
  # it (a security update), apt fails and the task exits non-zero before
  # touching a database; update the version here, re-run the tests, re-apply.
  # ponytail: runtime install; a prebuilt private ECR image would remove the
  # Debian dependency from the window.
  migration_image          = "public.ecr.aws/docker/library/python@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64"
  migration_mariadb_client = "1:10.11.18-0+deb12u1"
  migration_code_url       = "https://raw.githubusercontent.com/${var.github_org}/${var.github_repo}/${var.migration_code_ref}/scripts/migration"
  migration_script         = <<-EOT
    set -eu
    sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources
    apt-get update -qq
    apt-get install -y -qq --no-install-recommends mariadb-client=${local.migration_mariadb_client} >/dev/null
    mkdir -p /work && cd /work
    for f in dbcopy.py runner.py; do
      python3 -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' "${local.migration_code_url}/$f" "$f"
    done
    printf '%s  dbcopy.py\n%s  runner.py\n' ${filesha256("${path.module}/../../scripts/migration/dbcopy.py")} ${filesha256("${path.module}/../../scripts/migration/runner.py")} | sha256sum -c - || exit 2
    exec python3 runner.py --run-dir /work/run "$@"
  EOT
}

# This attempt's snapshot, checked before it is restored.
data "aws_db_snapshot" "migration_source" {
  count = local.migration

  db_snapshot_identifier = var.migration_source_snapshot
}

# The old database runs the default parameter group; this one is that (no
# parameters set), named in the apply role's scope.
resource "aws_db_parameter_group" "migration_source" {
  count = local.migration

  name        = "${local.name_prefix}-migration-source-mysql80"
  description = "Defaults for the restored copy of the old MySQL 8.0 database (migration window only)."
  family      = "mysql8.0"
}

resource "aws_security_group" "migration_source" {
  count = local.migration

  name        = "${local.name_prefix}-migration-source"
  description = "The restored old database: MySQL from the migration runner only."
  vpc_id      = aws_vpc.main.id

  tags = {
    Name = "${local.name_prefix}-migration-source-sg"
  }
}

resource "aws_security_group" "migration_runner" {
  count = local.migration

  name        = "${local.name_prefix}-migration-runner"
  description = "The migration task: nothing in; out to the two databases and HTTPS only."
  vpc_id      = aws_vpc.main.id

  tags = {
    Name = "${local.name_prefix}-migration-runner-sg"
  }

  # The database's group names this one in an inline rule
  # (security_groups.tf). When the window closes, this makes Terraform remove
  # that rule first and delete this group after; without it the delete comes
  # first and AWS refuses it (DependencyViolation, 2026-12-01 rehearsal).
  # Must be applied while the window is open: Terraform reads it from state.
  # Do not edit this group's description while a window is open: the name is
  # fixed, so the replacement would be created first and collide.
  lifecycle {
    create_before_destroy = true
  }
}

# Separate rule resources (the two groups refer to each other), untagged like
# the inline rules elsewhere.
resource "aws_security_group_rule" "migration_source_from_runner" {
  count = local.migration

  description              = "MySQL from the migration runner only"
  type                     = "ingress"
  security_group_id        = aws_security_group.migration_source[0].id
  source_security_group_id = aws_security_group.migration_runner[0].id
  protocol                 = "tcp"
  from_port                = 3306
  to_port                  = 3306
}

resource "aws_security_group_rule" "migration_runner_egress" {
  for_each = var.migration_window ? {
    database = { port = 3306, group = aws_security_group.database.id, cidr = [] }
    source   = { port = 3306, group = aws_security_group.migration_source[0].id, cidr = [] }
    # The stack has no VPC endpoints: ECS fetches the secrets and ships the
    # log over HTTPS, as the task fetches Debian's packages and the scripts.
    https = { port = 443, group = "", cidr = ["0.0.0.0/0"] }
  } : {}

  description              = "Migration runner to ${each.key}"
  type                     = "egress"
  security_group_id        = aws_security_group.migration_runner[0].id
  source_security_group_id = each.value.group != "" ? each.value.group : null
  cidr_blocks              = length(each.value.cidr) > 0 ? each.value.cidr : null
  protocol                 = "tcp"
  from_port                = each.value.port
  to_port                  = each.value.port
}

# The final snapshot, restored. The operator makes the encrypted copy in the
# window (runbook step 5) under a name per attempt; a restore keeps the
# snapshot's encryption (the provider sends no StorageEncrypted on a restore,
# hence the check). RDS then replaces the master password with one it
# keeps in Secrets Manager (the old database's own password never enters the
# copy's use). Same engine version as the snapshot: no minor upgrade.
resource "aws_db_instance" "migration_source" {
  count = local.migration

  identifier                  = "${local.name_prefix}-migration-source"
  snapshot_identifier         = var.migration_source_snapshot
  instance_class              = var.db_instance_class
  storage_encrypted           = true
  auto_minor_version_upgrade  = false
  manage_master_user_password = true
  parameter_group_name        = aws_db_parameter_group.migration_source[0].name

  db_subnet_group_name   = aws_db_subnet_group.database.name
  vpc_security_group_ids = [aws_security_group.migration_source[0].id]
  publicly_accessible    = false

  backup_retention_period = 0
  skip_final_snapshot     = true
  deletion_protection     = false
  apply_immediately       = true

  tags = {
    Name = "${local.name_prefix}-migration-source"
  }

  lifecycle {
    precondition {
      condition     = data.aws_db_snapshot.migration_source[0].encrypted
      error_message = "The migration snapshot is not encrypted: restore from an encrypted copy (copy-db-snapshot --kms-key-id alias/aws/rds)."
    }
    precondition {
      condition = timecmp(data.aws_db_snapshot.migration_source[0].original_snapshot_create_time, var.migration_freeze_time) > 0
      # The original's time: a copy (copy-db-snapshot) gets its own.
      error_message = "The migration snapshot was taken before migration_freeze_time (the old app went offline): it can miss writes. Take a new snapshot for this attempt."
    }
  }
}

# Kept with the window; export it to the migration record before closing it.
resource "aws_cloudwatch_log_group" "migration_runner" {
  count = local.migration

  name              = "/aws/elasticbeanstalk/${local.migration_name}"
  retention_in_days = 30
}

resource "aws_iam_role" "migration_runner_execution" {
  count = local.migration

  name                 = "${local.migration_name}-execution"
  description          = "ECS execution role of the one-off migration task: reads the two database secrets, writes its log group."
  permissions_boundary = local.permissions_boundary_arn

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id } }
    }]
  })
}

resource "aws_iam_role_policy" "migration_runner_execution" {
  count = local.migration

  name = "${local.migration_name}-execution"
  role = aws_iam_role.migration_runner_execution[0].name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "ReadTheTwoDatabaseSecrets"
        Effect = "Allow"
        Action = ["secretsmanager:GetSecretValue"]
        Resource = [
          aws_db_instance.migration_source[0].master_user_secret[0].secret_arn,
          aws_db_instance.main.master_user_secret[0].secret_arn,
        ]
      },
      {
        Sid      = "WriteOwnLogGroup"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = ["${aws_cloudwatch_log_group.migration_runner[0].arn}:*"]
      },
    ]
  })
}

locals {
  migration_runner = var.migration_window ? {
    family = local.migration_name
    # For `aws ecs register-task-definition --cli-input-json`. No taskRoleArn.
    task_definition = jsonencode({
      family                  = local.migration_name
      requiresCompatibilities = ["FARGATE"]
      networkMode             = "awsvpc"
      cpu                     = "1024"
      memory                  = "4096"
      runtimePlatform         = { operatingSystemFamily = "LINUX", cpuArchitecture = "X86_64" }
      # dump.sql (the whole database) lives here until the task ends.
      ephemeralStorage = { sizeInGiB = 100 }
      executionRoleArn = aws_iam_role.migration_runner_execution[0].arn
      tags = [
        { key = "Project", value = var.project_name },
        { key = "Environment", value = var.environment },
      ]
      containerDefinitions = [{
        name        = "runner"
        image       = local.migration_image
        essential   = true
        stopTimeout = 120
        entryPoint  = ["sh", "-c", local.migration_script, "runner"]
        command     = ["check"]
        environment = [
          { name = "MIG_SOURCE_HOST", value = aws_db_instance.migration_source[0].address },
          { name = "MIG_SOURCE_PORT", value = tostring(aws_db_instance.migration_source[0].port) },
          { name = "MIG_SOURCE_DATABASE", value = var.migration_source_database },
          { name = "MIG_TARGET_HOST", value = aws_db_instance.main.address },
          { name = "MIG_TARGET_PORT", value = tostring(aws_db_instance.main.port) },
          { name = "MIG_TARGET_DATABASE", value = aws_db_instance.main.db_name },
          { name = "MIG_SNAPSHOT_ID", value = aws_db_instance.migration_source[0].snapshot_identifier },
        ]
        secrets = [
          { name = "MIG_SOURCE_USER", valueFrom = "${aws_db_instance.migration_source[0].master_user_secret[0].secret_arn}:username::" },
          { name = "MIG_SOURCE_PASSWORD", valueFrom = "${aws_db_instance.migration_source[0].master_user_secret[0].secret_arn}:password::" },
          { name = "MIG_TARGET_USER", valueFrom = "${aws_db_instance.main.master_user_secret[0].secret_arn}:username::" },
          { name = "MIG_TARGET_PASSWORD", valueFrom = "${aws_db_instance.main.master_user_secret[0].secret_arn}:password::" },
        ]
        logConfiguration = {
          logDriver = "awslogs"
          options = {
            "awslogs-group"         = aws_cloudwatch_log_group.migration_runner[0].name
            "awslogs-region"        = var.aws_region
            "awslogs-stream-prefix" = "runner"
          }
        }
      }]
    })
    # For `aws ecs run-task --network-configuration`. Public subnets with a
    # public address (the stack has no NAT); the group admits nothing.
    network_configuration = jsonencode({
      awsvpcConfiguration = {
        subnets        = aws_subnet.public[*].id
        securityGroups = [aws_security_group.migration_runner[0].id]
        assignPublicIp = "ENABLED"
      }
    })
    log_group = aws_cloudwatch_log_group.migration_runner[0].name
  } : null
}
