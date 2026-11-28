# Runs offline: `terraform init -backend=false && terraform test`.
# The cutover copy runs inside AWS (migration.tf; runbook: docs/deployment/
# data-migration.rst): the final snapshot of the old database is restored into
# this stack's VPC and a one-off Fargate task copies it into the stack's
# database. All of it exists only while migration_window is true.

mock_provider "aws" {
  mock_data "aws_ec2_managed_prefix_list" {
    defaults = {
      id = "pl-cloudfront"
    }
  }
  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{}"
    }
  }
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "123456789012"
    }
  }
  # Taken after the freeze (below), encrypted.
  mock_data "aws_db_snapshot" {
    defaults = {
      snapshot_create_time          = "2026-12-01T10:15:00Z"
      original_snapshot_create_time = "2026-12-01T10:05:00Z"
      encrypted                     = true
    }
  }
}

mock_provider "aws" {
  alias = "us_east_1"
}

mock_provider "random" {}

variables {
  project_name         = "chatbotlab"
  environment          = "production"
  admin_panel_password = "test-password-not-real"
  # Only read with migration_window = true.
  migration_source_snapshot = "chatbotlab-production-migration-source-20261201-1005"
  migration_freeze_time     = "2026-12-01T10:00:00Z"
}

# Known at plan, so the policies and the task definition can be read.
override_resource {
  target          = aws_db_instance.main
  override_during = plan
  values = {
    address            = "chatbotlab-production-database.x.us-east-1.rds.amazonaws.com"
    port               = 3306
    master_user_secret = [{ secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:rds!db-target-AbCdEf", kms_key_id = "", secret_status = "active" }]
  }
}
override_resource {
  target          = aws_db_instance.migration_source
  override_during = plan
  values = {
    address            = "chatbotlab-production-migration-source.x.us-east-1.rds.amazonaws.com"
    port               = 3306
    master_user_secret = [{ secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:rds!db-source-AbCdEf", kms_key_id = "", secret_status = "active" }]
  }
}
override_resource {
  target          = aws_security_group.migration_runner
  override_during = plan
  values          = { id = "sg-runner" }
}
override_resource {
  target          = aws_security_group.migration_source
  override_during = plan
  values          = { id = "sg-source" }
}
override_resource {
  target          = aws_subnet.public
  override_during = plan
  values          = { id = "subnet-public" }
}
override_resource {
  target          = aws_security_group.app_instances
  override_during = plan
  values          = { id = "sg-app" }
}
override_resource {
  target          = aws_security_group.database
  override_during = plan
  values          = { id = "sg-database" }
}
override_resource {
  target          = aws_cloudwatch_log_group.migration_runner
  override_during = plan
  values          = { arn = "arn:aws:logs:us-east-1:123456789012:log-group:/aws/elasticbeanstalk/chatbotlab-production-migration-runner" }
}
override_resource {
  target          = aws_iam_role.migration_runner_execution
  override_during = plan
  values          = { arn = "arn:aws:iam::123456789012:role/chatbotlab-production-migration-runner-execution" }
}

run "window_closed_creates_nothing" {
  command = plan

  assert {
    condition = alltrue([
      length(aws_db_instance.migration_source) == 0,
      length(data.aws_db_snapshot.migration_source) == 0,
      length(aws_db_parameter_group.migration_source) == 0,
      length(aws_security_group.migration_runner) == 0,
      length(aws_security_group.migration_source) == 0,
      length(aws_security_group_rule.migration_source_from_runner) == 0,
      length(aws_security_group_rule.migration_runner_egress) == 0,
      length(aws_cloudwatch_log_group.migration_runner) == 0,
      length(aws_iam_role.migration_runner_execution) == 0,
      length(aws_iam_role_policy.migration_runner_execution) == 0,
      output.migration_runner == null,
    ])
    error_message = "With migration_window = false (the default) nothing migration-related may exist."
  }

  assert {
    condition     = length(aws_security_group.database.ingress) == 1
    error_message = "Outside the window the database admits the application instances only."
  }
}

run "window_open_restores_the_source_privately" {
  command = plan

  variables {
    migration_window = true
  }

  assert {
    condition = alltrue([
      aws_db_instance.migration_source[0].identifier == "chatbotlab-production-migration-source",
      aws_db_instance.migration_source[0].snapshot_identifier == "chatbotlab-production-migration-source-20261201-1005",
      aws_db_instance.migration_source[0].db_subnet_group_name == aws_db_subnet_group.database.name,
      toset(aws_db_instance.migration_source[0].vpc_security_group_ids) == toset(["sg-source"]),
    ])
    error_message = "The source is the snapshot named by migration_source_snapshot restored into this stack's private subnets, behind its own security group only."
  }

  assert {
    condition     = !aws_db_instance.migration_source[0].publicly_accessible && aws_db_instance.migration_source[0].storage_encrypted
    error_message = "The restored source holds study data: never publicly accessible, always encrypted."
  }

  # RDS keeps its (new) master password in a secret the runner reads; no
  # password passes through Terraform or the operator.
  assert {
    condition     = aws_db_instance.migration_source[0].manage_master_user_password
    error_message = "The restored source's password must be managed by RDS in Secrets Manager."
  }

  # The same engine as the old database during the copy, and disposable.
  assert {
    condition = alltrue([
      !aws_db_instance.migration_source[0].auto_minor_version_upgrade,
      aws_db_instance.migration_source[0].skip_final_snapshot,
      !aws_db_instance.migration_source[0].deletion_protection,
      aws_db_parameter_group.migration_source[0].family == "mysql8.0",
      aws_db_instance.migration_source[0].parameter_group_name == aws_db_parameter_group.migration_source[0].name,
    ])
    error_message = "The source keeps the snapshot's MySQL 8.0 minor version, a mysql8.0 parameter group of its own, and is deleted without a final snapshot (the original snapshot is kept)."
  }
}

run "source_admits_only_the_runner" {
  command = plan

  variables {
    migration_window = true
  }

  assert {
    condition = alltrue([
      aws_security_group_rule.migration_source_from_runner[0].type == "ingress",
      aws_security_group_rule.migration_source_from_runner[0].security_group_id == "sg-source",
      aws_security_group_rule.migration_source_from_runner[0].source_security_group_id == "sg-runner",
      aws_security_group_rule.migration_source_from_runner[0].from_port == 3306,
      aws_security_group_rule.migration_source_from_runner[0].to_port == 3306,
      aws_security_group_rule.migration_source_from_runner[0].cidr_blocks == null,
    ])
    error_message = "The restored source admits MySQL from the runner's security group only."
  }

  assert {
    condition     = length(aws_security_group.migration_source[0].ingress) == 0 && length(aws_security_group.migration_runner[0].ingress) == 0
    error_message = "No inline ingress on the source or runner groups: the one rule above is all."
  }

  assert {
    condition = toset([
      for rule in aws_security_group.database.ingress :
      "${rule.from_port}-${rule.to_port}:${join(",", sort(rule.security_groups))}:${length(coalesce(rule.cidr_blocks, []))}"
    ]) == toset(["3306-3306:sg-app:0", "3306-3306:sg-runner:0"])
    error_message = "In the window the database admits the application instances and the runner, nothing else."
  }
}

# The runner reaches the two databases on 3306 and the internet on 443 only
# (Secrets Manager and CloudWatch for ECS, Debian's packages over HTTPS, the
# two scripts from GitHub); nothing can reach it.
run "runner_network_is_minimal" {
  command = plan

  variables {
    migration_window = true
  }

  assert {
    condition = alltrue([
      for k, rule in aws_security_group_rule.migration_runner_egress :
      rule.type == "egress" && rule.security_group_id == "sg-runner" && rule.protocol == "tcp" && rule.from_port == rule.to_port
    ])
    error_message = "Runner rules are tcp egress on single ports."
  }

  assert {
    condition = toset([
      for k, rule in aws_security_group_rule.migration_runner_egress :
      "${rule.from_port}:${contains(["http", "https"], k) ? join(",", rule.cidr_blocks) : rule.source_security_group_id}"
      ]) == toset([
      "3306:sg-database", "3306:sg-source", "443:0.0.0.0/0",
    ])
    error_message = "Runner egress: 3306 to the two database groups, 443 to the internet (the stack has no VPC endpoints: ECS reaches Secrets Manager and CloudWatch, the task Debian and GitHub, over HTTPS); nothing else."
  }

  assert {
    condition     = jsondecode(output.migration_runner.network_configuration).awsvpcConfiguration.securityGroups == ["sg-runner"]
    error_message = "The task runs in the runner's security group only."
  }
}

# The execution role is the task's only role: it reads the two database
# secrets (injected as environment variables) and writes its log group.
# There is no task role, so code in the container holds no AWS credentials.
run "execution_role_is_least_privilege" {
  command = plan

  variables {
    migration_window = true
  }

  assert {
    condition = alltrue([
      aws_iam_role.migration_runner_execution[0].name == "chatbotlab-production-migration-runner-execution",
      aws_iam_role.migration_runner_execution[0].permissions_boundary == "arn:aws:iam::123456789012:policy/chatbotlab-terraform-boundary-production",
    ])
    error_message = "The runner's role is named in the apply role's scope and carries the boundary."
  }

  assert {
    condition = alltrue([
      for st in jsondecode(aws_iam_role.migration_runner_execution[0].assume_role_policy).Statement :
      st.Principal == { Service = "ecs-tasks.amazonaws.com" } && st.Action == "sts:AssumeRole"
      && st.Condition.StringEquals["aws:SourceAccount"] == "123456789012"
    ])
    error_message = "Only ECS tasks in this account may assume the runner's role."
  }

  assert {
    condition = toset([
      for st in jsondecode(aws_iam_role_policy.migration_runner_execution[0].policy).Statement :
      jsonencode({ e = st.Effect, a = sort(flatten([st.Action])), r = sort(flatten([st.Resource])), c = try(st.Condition, null) })
      ]) == toset([
      jsonencode({ e = "Allow", a = ["secretsmanager:GetSecretValue"], r = sort([
        "arn:aws:secretsmanager:us-east-1:123456789012:secret:rds!db-source-AbCdEf",
        "arn:aws:secretsmanager:us-east-1:123456789012:secret:rds!db-target-AbCdEf",
      ]), c = null }),
      jsonencode({ e = "Allow", a = ["logs:CreateLogStream", "logs:PutLogEvents"], r = [
        "arn:aws:logs:us-east-1:123456789012:log-group:/aws/elasticbeanstalk/chatbotlab-production-migration-runner:*",
      ], c = null }),
    ])
    error_message = "The runner may read exactly the two database secrets and write its own log group; nothing else."
  }

  assert {
    condition     = !can(jsondecode(output.migration_runner.task_definition).taskRoleArn)
    error_message = "The task has no task role: nothing inside the container can call AWS."
  }
}

run "task_definition_keeps_secrets_out_of_args_and_logs" {
  command = plan

  variables {
    migration_window = true
  }

  assert {
    condition = alltrue([
      for c in jsondecode(output.migration_runner.task_definition).containerDefinitions : alltrue([
        for e in c.environment : !strcontains(upper(e.name), "PASSWORD") && !strcontains(upper(e.name), "USER")
      ])
    ])
    error_message = "No user or password in the task's plain environment."
  }

  assert {
    condition = toset(flatten([
      for c in jsondecode(output.migration_runner.task_definition).containerDefinitions : [
        for s in c.secrets : "${s.name}=${s.valueFrom}"
      ]
      ])) == toset([
      "MIG_SOURCE_USER=arn:aws:secretsmanager:us-east-1:123456789012:secret:rds!db-source-AbCdEf:username::",
      "MIG_SOURCE_PASSWORD=arn:aws:secretsmanager:us-east-1:123456789012:secret:rds!db-source-AbCdEf:password::",
      "MIG_TARGET_USER=arn:aws:secretsmanager:us-east-1:123456789012:secret:rds!db-target-AbCdEf:username::",
      "MIG_TARGET_PASSWORD=arn:aws:secretsmanager:us-east-1:123456789012:secret:rds!db-target-AbCdEf:password::",
    ])
    error_message = "Credentials come only from the two RDS-managed secrets, injected by ECS."
  }

  assert {
    condition = alltrue([
      for c in jsondecode(output.migration_runner.task_definition).containerDefinitions :
      c.logConfiguration.logDriver == "awslogs" && c.logConfiguration.options["awslogs-group"] == "/aws/elasticbeanstalk/chatbotlab-production-migration-runner"
    ])
    error_message = "The task logs to its CloudWatch log group."
  }

  # The code that runs is byte-identical to this checkout's: the task
  # refuses scripts whose SHA-256 differs.
  assert {
    condition = alltrue([
      for c in jsondecode(output.migration_runner.task_definition).containerDefinitions :
      strcontains(c.entryPoint[2], filesha256("${path.module}/../../scripts/migration/dbcopy.py"))
      && strcontains(c.entryPoint[2], filesha256("${path.module}/../../scripts/migration/runner.py"))
      && strcontains(c.entryPoint[2], "sha256sum -c")
    ])
    error_message = "The task must check both scripts against this checkout's SHA-256."
  }

  assert {
    condition = alltrue([
      for t in [{ key = "Project", value = "chatbotlab" }, { key = "Environment", value = "production" }] :
      contains(jsondecode(output.migration_runner.task_definition).tags, t)
    ])
    error_message = "The task definition carries the Project and Environment tags."
  }
}

# The task holds both databases' credentials: what it runs is pinned. The
# image by digest, the MariaDB client by exact Debian version (fetched over
# HTTPS; apt checks Debian's signatures), the scripts by SHA-256 (above).
run "task_runs_pinned_software_only" {
  command = plan

  variables {
    migration_window = true
  }

  assert {
    condition = alltrue([
      for c in jsondecode(output.migration_runner.task_definition).containerDefinitions :
      can(regex("^[a-z0-9./-]+@sha256:[0-9a-f]{64}$", c.image))
    ])
    error_message = "The image must be pinned by digest (name@sha256:<64 hex>), never by a tag."
  }

  assert {
    condition = alltrue([
      for c in jsondecode(output.migration_runner.task_definition).containerDefinitions :
      can(regex("apt-get install [^\\n]*mariadb-client=[0-9]+:[^ ]+", c.entryPoint[2]))
      && strcontains(c.entryPoint[2], "https://deb.debian.org")
    ])
    error_message = "The MariaDB client must be installed at an exact version, from Debian over HTTPS."
  }
}

run "window_names_and_tags_fit_the_apply_role_scope" {
  command = plan

  variables {
    migration_window          = true
    environment               = "test"
    migration_source_snapshot = "chatbotlab-test-migration-source-20261201-1005"
  }

  assert {
    condition = alltrue([
      for name in [
        aws_db_instance.migration_source[0].identifier,
        aws_db_instance.migration_source[0].snapshot_identifier,
        aws_db_parameter_group.migration_source[0].name,
        aws_security_group.migration_runner[0].name,
        aws_security_group.migration_source[0].name,
        aws_iam_role.migration_runner_execution[0].name,
        jsondecode(output.migration_runner.task_definition).family,
      ] : startswith(name, "chatbotlab-test-")
    ]) && startswith(aws_cloudwatch_log_group.migration_runner[0].name, "/aws/elasticbeanstalk/chatbotlab-test-")
    error_message = "Every migration resource is named <project>-<environment>-* (the log group under /aws/elasticbeanstalk/), which the apply role and the boundary already cover."
  }
}

# A running app writes to the database it is attached to (and its entrypoint
# runs `migrate`): while the window is open, the stack keeps it at 0
# instances, so an apply in the window cannot start it mid-copy.
run "window_keeps_the_new_app_at_zero_instances" {
  command = plan

  variables {
    migration_window = true
  }

  assert {
    condition = toset([
      for s in aws_elastic_beanstalk_environment.chatbot_api.setting :
      "${s.name}=${s.value}" if s.namespace == "aws:autoscaling:asg"
    ]) == toset(["MinSize=0", "MaxSize=0"])
    error_message = "With migration_window = true the environment's Auto Scaling group must be MinSize 0, MaxSize 0."
  }
}

run "window_closed_runs_the_app" {
  command = plan

  assert {
    condition = toset([
      for s in aws_elastic_beanstalk_environment.chatbot_api.setting :
      "${s.name}=${s.value}" if s.namespace == "aws:autoscaling:asg"
    ]) == toset(["MinSize=1", "MaxSize=1"])
    error_message = "Outside the window the environment runs 1 to eb_max_instances instances."
  }
}

# A retried window must not restore the snapshot of an earlier attempt: the
# snapshot is named per attempt and must be taken after this attempt's freeze
# (step 4), or writes made since the earlier attempt are silently lost.
run "window_needs_a_timestamped_snapshot" {
  command = plan

  variables {
    migration_window          = true
    migration_source_snapshot = "chatbotlab-production-migration-source"
  }

  expect_failures = [var.migration_source_snapshot]
}

run "window_refuses_another_environments_snapshot" {
  command = plan

  variables {
    migration_window          = true
    migration_source_snapshot = "chatbotlab-test-migration-source-20261201-1005"
  }

  expect_failures = [var.migration_source_snapshot]
}

run "window_needs_a_freeze_time" {
  command = plan

  variables {
    migration_window      = true
    migration_freeze_time = ""
  }

  expect_failures = [var.migration_freeze_time]
}

run "window_refuses_a_snapshot_older_than_the_freeze" {
  command = plan

  variables {
    migration_window = true
  }

  override_data {
    target = data.aws_db_snapshot.migration_source
    values = { snapshot_create_time = "2026-12-01T09:59:00Z", original_snapshot_create_time = "2026-12-01T09:59:00Z", encrypted = true }
  }

  expect_failures = [aws_db_instance.migration_source]
}

# The provider does not send StorageEncrypted on a snapshot restore: an
# unencrypted snapshot would restore unencrypted. Refused before the restore.
run "window_refuses_an_unencrypted_snapshot" {
  command = plan

  variables {
    migration_window = true
  }

  override_data {
    target = data.aws_db_snapshot.migration_source
    values = { snapshot_create_time = "2026-12-01T10:15:00Z", original_snapshot_create_time = "2026-12-01T10:05:00Z", encrypted = false }
  }

  expect_failures = [aws_db_instance.migration_source]
}

# The integrity check must stop the task: the script runs under set -eu, a
# SHA-256 mismatch exits non-zero, and nothing swallows a failure.
run "task_stops_on_a_failed_integrity_check" {
  command = plan

  variables {
    migration_window = true
  }

  assert {
    condition = alltrue([
      for c in jsondecode(output.migration_runner.task_definition).containerDefinitions :
      startswith(c.entryPoint[2], "set -eu\n")
      && can(regex("\\| sha256sum -c - \\|\\| exit [1-9]\n", c.entryPoint[2]))
      && !strcontains(c.entryPoint[2], "|| true")
      && !strcontains(c.entryPoint[2], "set +e")
    ])
    error_message = "The task script must start with set -eu and exit non-zero when the scripts' SHA-256 does not match."
  }
}

# copy-db-snapshot gives the copy its own create time: an old snapshot copied
# after the freeze looks fresh unless the original's time is checked.
run "window_refuses_a_fresh_copy_of_an_old_snapshot" {
  command = plan

  variables {
    migration_window = true
  }

  override_data {
    target = data.aws_db_snapshot.migration_source
    values = { snapshot_create_time = "2026-12-01T10:15:00Z", original_snapshot_create_time = "2026-11-25T08:00:00Z", encrypted = true }
  }

  expect_failures = [aws_db_instance.migration_source]
}
