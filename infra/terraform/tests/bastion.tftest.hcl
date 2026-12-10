# Runs offline: `terraform init -backend=false && terraform test`.
# The AWS provider is mocked, so this checks the plan only, with no account.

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
  # A real-looking account ID: the IAM roles' permissions boundary ARN embeds it.
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "123456789012"
    }
  }
}

# main.tf also declares an aliased aws provider for us-east-1 (CloudFront).
mock_provider "aws" {
  alias = "us_east_1"
}

mock_provider "random" {}

variables {
  project_name         = "chatbotlab"
  environment          = "test"
  admin_panel_password = "test-password-not-real"
}

# The bastion (bastion.tf): a small public server whose only job is to carry
# an SSH tunnel to the private database, so a researcher can use any SQL tool.

run "no_bastion_by_default" {
  command = plan

  assert {
    condition     = length(aws_instance.bastion) == 0 && length(aws_security_group.bastion) == 0 && length(aws_eip.bastion) == 0
    error_message = "With no keys listed, nothing of the bastion may exist."
  }

  assert {
    condition     = length(aws_security_group.database.ingress) == 1
    error_message = "Without a bastion the database accepts the application instances only."
  }
}

run "bastion_opens_ssh_to_the_listed_addresses_only" {
  command = plan

  # The database's address is in the key file; known at plan so it is readable.
  override_resource {
    target          = aws_db_instance.main
    override_during = plan
    values = {
      address            = "db.example.internal"
      master_user_secret = [{ secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:rds!db-target-AbCdEf", kms_key_id = "", secret_status = "active" }]
    }
  }

  variables {
    bastion_public_keys   = ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTheTestOnly researcher@laptop"]
    bastion_allowed_cidrs = ["203.0.113.7/32", "198.51.100.20/32"]
  }

  assert {
    condition = length(aws_security_group.bastion[0].ingress) == 1 && alltrue([
      for r in aws_security_group.bastion[0].ingress :
      r.from_port == 22 && r.to_port == 22 && r.protocol == "tcp" &&
      toset(r.cidr_blocks) == toset(["203.0.113.7/32", "198.51.100.20/32"]) && length(coalesce(r.ipv6_cidr_blocks, [])) == 0
    ])
    error_message = "The bastion accepts SSH from the listed addresses and nothing else."
  }

  assert {
    condition = length([
      for r in aws_security_group.database.ingress : r
      if r.from_port == 3306 && r.to_port == 3306 && length(coalesce(r.cidr_blocks, [])) == 0
    ]) == 2 && aws_db_instance.main.publicly_accessible == false
    error_message = "The database stays private: MySQL from two security groups (app, bastion), never from an address."
  }

  assert {
    condition     = aws_instance.bastion[0].metadata_options[0].http_tokens == "required" && aws_instance.bastion[0].user_data_replace_on_change
    error_message = "The bastion requires IMDSv2 and is rebuilt when its key list changes."
  }

  assert {
    condition = alltrue([
      for s in ["nologin", "restrict,port-forwarding,permitopen=", ":3306\" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTheTestOnly"] :
      strcontains(aws_instance.bastion[0].user_data, s)
    ])
    error_message = "Each key may forward to the database port only: no shell, no other destination."
  }

  assert {
    condition     = startswith(aws_security_group.bastion[0].name, "chatbotlab-test-") && aws_instance.bastion[0].tags["Name"] == "chatbotlab-test-bastion"
    error_message = "Bastion names must fit <project>-<environment>-*."
  }
}

run "bastion_refuses_the_whole_internet" {
  command = plan

  variables {
    bastion_public_keys   = ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTheTestOnly researcher@laptop"]
    bastion_allowed_cidrs = ["0.0.0.0/0"]
  }

  expect_failures = [var.bastion_allowed_cidrs]
}

run "bastion_refuses_a_private_key_or_junk" {
  command = plan

  variables {
    bastion_public_keys   = ["-----BEGIN OPENSSH PRIVATE KEY-----"]
    bastion_allowed_cidrs = ["203.0.113.7/32"]
  }

  expect_failures = [var.bastion_public_keys]
}
