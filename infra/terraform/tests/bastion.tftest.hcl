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

# The database bastion (bastion.tf): a small public server that carries SSH
# tunnels to the private database, so a researcher can use their own SQL tool.
# Who may use it is decided in the app's "Database access" admin page: the app
# adds and removes single addresses on the bastion's security group, and the
# bastion asks the app for the current public keys at every sign-in.

run "no_bastion_by_default" {
  command = plan

  assert {
    condition     = length(aws_instance.bastion) == 0 && length(aws_security_group.bastion) == 0 && length(aws_eip.bastion) == 0 && length(aws_iam_role_policy.eb_instance_bastion_firewall) == 0
    error_message = "With database_bastion_enabled off, nothing of the bastion may exist."
  }

  assert {
    condition     = length(aws_security_group.database.ingress) == 1
    error_message = "Without a bastion the database accepts the application instances only."
  }
}

run "bastion_starts_closed_and_the_app_owns_its_firewall" {
  command = plan

  # The database's address is in the bastion's start script; known at plan so it is readable.
  override_resource {
    target          = aws_db_instance.main
    override_during = plan
    values = {
      address            = "db.example.internal"
      master_user_secret = [{ secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:rds!db-target-AbCdEf", kms_key_id = "", secret_status = "active" }]
    }
  }
  override_resource {
    target          = aws_security_group.bastion
    override_during = plan
    values          = { id = "sg-0bastion", arn = "arn:aws:ec2:us-east-1:123456789012:security-group/sg-0bastion" }
  }

  variables {
    database_bastion_enabled = true
    site_url                 = "https://lab.example.org"
  }

  # Terraform declares no inbound rule, so an apply never removes the
  # addresses the app added, and a new bastion is reachable by nobody.
  assert {
    condition     = length(aws_security_group.bastion) == 1 && !strcontains(file("bastion.tf"), "ingress")
    error_message = "bastion.tf must declare no inbound rule: the app manages them."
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
    error_message = "The bastion requires IMDSv2 and is rebuilt when its start script changes."
  }

  # sshd, not the key list, limits what a key can do: forward to the database
  # port and nothing else. So a wrong line from the app cannot widen access.
  assert {
    condition = alltrue([
      for s in [
        "Match User tunnel",
        "AllowTcpForwarding local",
        "PermitOpen db.example.internal:3306",
        "PermitTTY no",
        "AllowStreamLocalForwarding no",
        "PermitListen none",
        "PermitTunnel no",
        "GatewayPorts no",
        "ForceCommand /sbin/nologin",
        "AuthorizedKeysFile none",
        "AuthorizedKeysCommand /usr/local/bin/db-tunnel-keys",
        "AuthorizedKeysCommandUser nobody",
        "https://lab.example.org/api/db-access/keys/",
      ] : strcontains(aws_instance.bastion[0].user_data, s)
    ])
    error_message = "The tunnel user may only forward to the database port, with keys read from the app at each sign-in."
  }

  # The app servers may add and remove rules on the bastion's group, and nothing else.
  assert {
    condition = alltrue([
      for st in jsondecode(aws_iam_role_policy.eb_instance_bastion_firewall[0].policy).Statement :
      st.Resource == "arn:aws:ec2:us-east-1:123456789012:security-group/sg-0bastion"
      if length(setintersection(flatten([st.Action]), ["ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress"])) > 0
      ]) && toset(flatten([
        for st in jsondecode(aws_iam_role_policy.eb_instance_bastion_firewall[0].policy).Statement : flatten([st.Action])
      ])) == toset([
      "ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress",
      "ec2:DescribeSecurityGroupRules", "ec2:DescribeSecurityGroups",
    ])
    error_message = "The instance role may change inbound rules on the bastion's security group only, plus read security groups."
  }

  assert {
    condition     = startswith(aws_security_group.bastion[0].name, "chatbotlab-test-") && aws_instance.bastion[0].tags["Name"] == "chatbotlab-test-db-bastion"
    error_message = "Bastion names must fit <project>-<environment>-*."
  }
}

run "bastion_needs_the_site_url_to_read_keys" {
  command = plan

  variables {
    database_bastion_enabled = true
    site_url                 = ""
  }

  expect_failures = [aws_instance.bastion]
}
