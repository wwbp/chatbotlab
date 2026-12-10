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

# The database relay (relay.tf): a small public server that forwards the MySQL
# port to the private database. Who may reach it is decided by the app's
# "Database access" admin page, which adds and removes single addresses on the
# relay's security group.

run "no_relay_by_default" {
  command = plan

  assert {
    condition     = length(aws_instance.relay) == 0 && length(aws_security_group.relay) == 0 && length(aws_eip.relay) == 0 && length(aws_iam_role_policy.eb_instance_relay_firewall) == 0
    error_message = "With database_relay_enabled off, nothing of the relay may exist."
  }

  assert {
    condition     = length(aws_security_group.database.ingress) == 1
    error_message = "Without a relay the database accepts the application instances only."
  }
}

run "relay_starts_closed_and_the_app_owns_its_firewall" {
  command = plan

  # The database's address is in the relay's start script; known at plan so it is readable.
  override_resource {
    target          = aws_db_instance.main
    override_during = plan
    values = {
      address            = "db.example.internal"
      master_user_secret = [{ secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:rds!db-target-AbCdEf", kms_key_id = "", secret_status = "active" }]
    }
  }
  override_resource {
    target          = aws_security_group.relay
    override_during = plan
    values          = { id = "sg-0relay", arn = "arn:aws:ec2:us-east-1:123456789012:security-group/sg-0relay" }
  }

  variables {
    database_relay_enabled = true
  }

  # Terraform declares no inbound rule, so an apply never removes the
  # addresses the app added, and a new relay is reachable by nobody.
  assert {
    condition     = length(aws_security_group.relay) == 1 && !strcontains(file("relay.tf"), "ingress")
    error_message = "relay.tf must declare no inbound rule: the app manages them."
  }

  assert {
    condition = length([
      for r in aws_security_group.database.ingress : r
      if r.from_port == 3306 && r.to_port == 3306 && length(coalesce(r.cidr_blocks, [])) == 0
    ]) == 2 && aws_db_instance.main.publicly_accessible == false
    error_message = "The database stays private: MySQL from two security groups (app, relay), never from an address."
  }

  assert {
    condition     = aws_instance.relay[0].metadata_options[0].http_tokens == "required" && aws_instance.relay[0].user_data_replace_on_change
    error_message = "The relay requires IMDSv2 and is rebuilt when its start script changes."
  }

  assert {
    condition = alltrue([
      for s in ["ListenStream=3306", "systemd-socket-proxyd db.example.internal:3306", "systemctl disable --now sshd"] :
      strcontains(aws_instance.relay[0].user_data, s)
    ])
    error_message = "The relay forwards port 3306 to the database and runs no SSH."
  }

  # The app servers may add and remove rules on the relay's group, and nothing else.
  assert {
    condition = alltrue([
      for st in jsondecode(aws_iam_role_policy.eb_instance_relay_firewall[0].policy).Statement :
      st.Resource == "arn:aws:ec2:us-east-1:123456789012:security-group/sg-0relay"
      if length(setintersection(flatten([st.Action]), ["ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress"])) > 0
      ]) && toset(flatten([
        for st in jsondecode(aws_iam_role_policy.eb_instance_relay_firewall[0].policy).Statement : flatten([st.Action])
      ])) == toset([
      "ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress",
      "ec2:DescribeSecurityGroupRules", "ec2:DescribeSecurityGroups",
    ])
    error_message = "The instance role may change inbound rules on the relay's security group only, plus read security groups."
  }

  assert {
    condition     = startswith(aws_security_group.relay[0].name, "chatbotlab-test-") && aws_instance.relay[0].tags["Name"] == "chatbotlab-test-db-relay"
    error_message = "Relay names must fit <project>-<environment>-*."
  }
}
