# Runs offline: `terraform -chdir=bootstrap init -backend=false && terraform -chdir=bootstrap test`.
# The apply roles GitHub Actions assumes, built from the committed bootstrap/iam/*.json
# (the same files tests/check_workflows.py checks). A person applies this; CI never does.
# Every run is a plan: an applied run's teardown would destroy the state bucket,
# which prevent_destroy refuses (Terraform 1.11, CI's pin).

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_iam_openid_connect_provider" {
    defaults = {
      arn            = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com"
      client_id_list = ["sts.amazonaws.com"]
    }
  }
  # The provider validates policy_arn even when mocked.
  mock_resource "aws_iam_policy" {
    override_during = plan
    defaults        = { arn = "arn:aws:iam::123456789012:policy/mock" }
  }
}

mock_provider "local" {}

variables {
  project_name    = "chatbotlab"
  account_id      = "123456789012"
  ses_from_domain = "bot.example.org"
  site_domain     = "site.example.org" # not ses_from_domain: a swap must show
  zone_name       = "example.org"
  zone_id         = "Z0123456789ABCDEFGHIJ"
}

run "names_are_exact" {
  command = plan

  assert {
    condition = { for e, r in aws_iam_role.apply : e => r.name } == {
      production = "chatbotlab-terraform-apply-production"
      test       = "chatbotlab-terraform-apply-test"
    }
    error_message = "the workflow builds the role ARN from <prefix>-terraform-apply-<env>"
  }

  assert {
    condition = toset([for p in aws_iam_policy.this : p.name]) == toset([
      "chatbotlab-terraform-boundary-production",
      "chatbotlab-terraform-boundary-test",
      "chatbotlab-terraform-apply-production-permissions",
      "chatbotlab-terraform-apply-production-abac",
      "chatbotlab-terraform-apply-production-guardrails",
      "chatbotlab-terraform-apply-production-secrets",
      "chatbotlab-terraform-apply-production-edge",
      "chatbotlab-terraform-apply-test-permissions",
      "chatbotlab-terraform-apply-test-abac",
      "chatbotlab-terraform-apply-test-guardrails",
      "chatbotlab-terraform-apply-test-secrets",
      "chatbotlab-terraform-apply-test-edge",
      "chatbotlab-terraform-policy-check-permissions",
    ])
    error_message = "exactly the two boundaries, the ten apply policies and the policy check's, by these names"
  }

  assert {
    condition     = aws_iam_role.policy_check.name == "chatbotlab-iam-policy-check"
    error_message = "ci.yml's IAM policy check builds the role ARN from <prefix>-iam-policy-check"
  }
}

run "policy_check_role_only_validates_policies" {
  command = plan

  assert {
    condition     = jsondecode(aws_iam_role.policy_check.assume_role_policy) == jsondecode(replace(file("iam/policy-check-trust.json"), "<ACCOUNT_ID>", "123456789012"))
    error_message = "trust content comes from bootstrap/iam/policy-check-trust.json"
  }

  assert {
    condition     = aws_iam_role_policy_attachment.policy_check.role == "chatbotlab-iam-policy-check" && aws_iam_role_policy_attachment.policy_check.policy_arn == aws_iam_policy.this["policy-check-permissions"].arn
    error_message = "the role carries exactly its one policy"
  }

  assert {
    condition     = jsondecode(aws_iam_policy.this["policy-check-permissions"].policy).Statement[0] == { Effect = "Allow", Action = "access-analyzer:ValidatePolicy", Resource = "*" }
    error_message = "its only permission is access-analyzer:ValidatePolicy"
  }

  assert {
    condition     = aws_iam_role.policy_check.max_session_duration == 3600 && tomap(aws_iam_role.policy_check.tags) == tomap({ Project = "chatbotlab", Purpose = "iam-policy-check", ManagedBy = "bootstrap" })
    error_message = "one-hour sessions; tagged Project, Purpose and ManagedBy=bootstrap"
  }
}

run "each_role_has_exactly_its_five_policies" {
  command = plan

  assert {
    condition = { for k, a in aws_iam_role_policy_attachment.apply : k => a.role } == merge([for e in ["production", "test"] : {
      for part in ["permissions", "abac", "guardrails", "secrets", "edge"] : "apply-${e}-${part}" => "chatbotlab-terraform-apply-${e}"
    }]...)
    error_message = "each apply role carries its own environment's five policies and nothing else"
  }

  assert {
    condition     = alltrue([for k, a in aws_iam_role_policy_attachment.apply : a.policy_arn == aws_iam_policy.this[k].arn])
    error_message = "attachment apply-<env>-<part> attaches the policy <prefix>-terraform-apply-<env>-<part>"
  }

  assert {
    condition     = length(aws_iam_role_policy_attachment.apply) == 10
    error_message = "ten attachments: five per role"
  }
}

run "policies_are_the_committed_files_rendered" {
  command = plan

  assert {
    condition = alltrue([for stem, p in aws_iam_policy.this :
      jsondecode(p.policy) == jsondecode(replace(replace(replace(replace(replace(replace(
        file("iam/${stem}.json"),
        "<ACCOUNT_ID>", "123456789012"), "<PREFIX>", "chatbotlab"), "<SES_FROM_DOMAIN>", "bot.example.org"),
      "<SITE_DOMAIN>", "site.example.org"), "<ZONE_NAME>", "example.org"), "<ZONE_ID>", "Z0123456789ABCDEFGHIJ"))
    ])
    error_message = "policy content comes from bootstrap/iam/<stem>.json, placeholders replaced"
  }

  assert {
    condition     = alltrue([for p in aws_iam_policy.this : !strcontains(p.policy, "<")])
    error_message = "no placeholder left"
  }
}

run "trust_is_the_committed_file" {
  command = plan

  assert {
    condition = jsondecode(aws_iam_role.apply["test"].assume_role_policy).Statement[0].Condition.StringEquals["token.actions.githubusercontent.com:sub"] == [
      "repo:wwbp/chatbotlab:environment:test",
      "repo:wwbp@42522115/chatbotlab@882137210:environment:test",
    ]
    error_message = "test role trusts only the test GitHub Environment"
  }

  assert {
    condition = jsondecode(aws_iam_role.apply["production"].assume_role_policy).Statement[0].Condition.StringEquals["token.actions.githubusercontent.com:sub"] == [
      "repo:wwbp/chatbotlab:environment:production",
      "repo:wwbp@42522115/chatbotlab@882137210:environment:production",
    ]
    error_message = "production role trusts only the production GitHub Environment"
  }

  assert {
    condition = alltrue([for r in aws_iam_role.apply :
      jsondecode(r.assume_role_policy).Statement[0].Principal.Federated == "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com"
    ])
    error_message = "trust names the shared OIDC provider in this account"
  }

  assert {
    condition = alltrue([for e, r in aws_iam_role.apply :
      jsondecode(r.assume_role_policy) == jsondecode(replace(file("iam/apply-${e}-trust.json"), "<ACCOUNT_ID>", "123456789012"))
    ])
    error_message = "trust content comes from bootstrap/iam/apply-<env>-trust.json"
  }
}

run "apply_roles_have_no_boundary_and_a_two_hour_session" {
  command = plan

  assert {
    condition     = alltrue([for r in aws_iam_role.apply : r.permissions_boundary == null])
    error_message = "the boundary caps the roles the stack creates, not the apply role itself"
  }

  assert {
    condition     = alltrue([for r in aws_iam_role.apply : r.max_session_duration == 7200])
    error_message = "a first production apply (RDS, EB, CloudFront) can outlast one hour"
  }
}

run "tags" {
  command = plan

  assert {
    condition = alltrue(concat(
      [for e, r in aws_iam_role.apply : tomap(r.tags) == tomap({ Project = "chatbotlab", Environment = e, ManagedBy = "bootstrap" })],
      [for stem, p in aws_iam_policy.this : tomap(p.tags) == tomap({ Project = "chatbotlab", Environment = strcontains(stem, "test") ? "test" : "production", ManagedBy = "bootstrap" }) if stem != "policy-check-permissions"],
      [tomap(aws_iam_policy.this["policy-check-permissions"].tags) == tomap({ Project = "chatbotlab", Purpose = "iam-policy-check", ManagedBy = "bootstrap" })],
    ))
    error_message = "roles and policies carry Project, Environment and ManagedBy=bootstrap"
  }
}

run "refuses_another_account" {
  command = plan

  variables {
    account_id = "999999999999"
  }

  # The trust policies then name the other account's OIDC provider, so they fail too.
  expect_failures = [data.aws_caller_identity.current, aws_iam_role.apply, aws_iam_role.policy_check]
}

run "refuses_a_leftover_placeholder" {
  command = plan

  variables {
    zone_id = "<ZONE_ID>"
  }

  expect_failures = [aws_iam_policy.this]
}

run "refuses_a_policy_over_the_iam_size_limit" {
  command = plan

  variables {
    # Production's DNS conditions repeat it: far past 6144 characters.
    zone_name = "${join("", [for i in range(60) : "a-very-long-zone-label."])}example.org"
  }

  expect_failures = [aws_iam_policy.this]
}

run "refuses_a_prefix_longer_than_the_size_check_assumes" {
  command = plan

  variables {
    project_name = "a-17-char-prefix0"
  }

  expect_failures = [var.project_name]
}

run "refuses_an_oidc_provider_without_the_sts_audience" {
  command = plan

  override_data {
    target = data.aws_iam_openid_connect_provider.github
    values = {
      arn            = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com"
      client_id_list = ["something-else"]
    }
  }

  expect_failures = [data.aws_iam_openid_connect_provider.github]
}

run "refuses_a_prefix_that_cannot_name_the_bucket" {
  command = plan

  variables {
    project_name = "ChatbotLab" # bucket names are lowercase
  }

  expect_failures = [var.project_name]
}

run "refuses_an_empty_domain" {
  command = plan

  variables {
    site_domain = ""
  }

  expect_failures = [var.site_domain]
}

# An Elastic Beanstalk environment update reads its stack's template with the
# caller's credentials. Without this the deploy role's update-environment is
# refused ("no permissions boundary allows the cloudformation:GetTemplate action").
run "boundaries_allow_reading_the_environment_stack_template" {
  command = plan

  assert {
    condition = alltrue([
      for e in ["production", "test"] : anytrue([
        for st in jsondecode(aws_iam_policy.this["boundary-${e}"].policy).Statement :
        st.Effect == "Allow" && contains(flatten([st.Action]), "cloudformation:*") &&
        try(st.Condition.StringEquals["aws:ResourceTag/Environment"], "") == e
      ])
    ])
    error_message = "each boundary must allow cloudformation:* (GetTemplate among them) on its own environment's tagged stacks"
  }
}

# An Elastic Beanstalk environment update reads the access settings of the
# uploaded bundle with the caller's credentials. Without this the update is
# rolled back ("You do not have permission to perform the 's3:GetObjectAcl'
# action").
run "boundaries_allow_reading_the_bundle_access_settings" {
  command = plan

  assert {
    condition = alltrue([
      for e in ["production", "test"] : anytrue([
        for st in jsondecode(aws_iam_policy.this["boundary-${e}"].policy).Statement :
        st.Effect == "Allow" && contains(flatten([st.Action]), "s3:GetObject*") &&
        contains(flatten([st.Resource]), "arn:aws:s3:::elasticbeanstalk-*-123456789012/chatbotlab-${e}/*")
      ])
    ])
    error_message = "each boundary must allow s3:GetObject* on its own environment's Elastic Beanstalk bundles"
  }
}

# The same update then works in the shared elasticbeanstalk bucket with the
# caller's credentials: it reads the bucket policy and the bucket's marker
# file (.elasticbeanstalk), copies the bundle under resources/ and sets an
# access grant on the copy. The grant only through Elastic Beanstalk: the
# bucket has no public-access block. tests/check_workflows.py checks what must
# stay refused there.
run "boundaries_allow_a_version_deploy_in_the_shared_bucket" {
  command = plan

  assert {
    condition = alltrue([
      for e in ["production", "test"] : anytrue([
        for st in jsondecode(aws_iam_policy.this["boundary-${e}"].policy).Statement :
        st.Effect == "Allow" && st.Action == "s3:GetObject*" &&
        st.Resource == "arn:aws:s3:::elasticbeanstalk-*-123456789012/.elasticbeanstalk"
      ])
    ])
    error_message = "each boundary must allow reading the marker file of the shared bucket, and its access settings"
  }

  assert {
    condition = alltrue([
      for e in ["production", "test"] : anytrue([
        for st in jsondecode(aws_iam_policy.this["boundary-${e}"].policy).Statement :
        st.Effect == "Allow" && !can(st.Condition) && length(setsubtract(["s3:GetBucket*", "s3:PutObject"], flatten([st.Action]))) == 0 &&
        length(setsubtract([
          "arn:aws:s3:::elasticbeanstalk-*-123456789012",
          "arn:aws:s3:::elasticbeanstalk-*-123456789012/chatbotlab-${e}/*",
          "arn:aws:s3:::elasticbeanstalk-*-123456789012/resources/*/chatbotlab-${e}/*",
        ], flatten([st.Resource]))) == 0
      ])
    ])
    error_message = "each boundary must allow reading the shared bucket's settings and writing its own application's keys, in this account's bucket"
  }

  assert {
    condition = alltrue([
      for e in ["production", "test"] : [
        for st in jsondecode(aws_iam_policy.this["boundary-${e}"].policy).Statement : st
        if st.Effect == "Allow" && anytrue([for a in flatten([st.Action]) : startswith(lower(a), "s3:putobject") && a != "s3:PutObject"])
        ] == [{
          Effect    = "Allow"
          Action    = "s3:PutObjectAcl"
          Resource  = "arn:aws:s3:::elasticbeanstalk-*-123456789012/resources/*/chatbotlab-${e}/*"
          Condition = { "ForAnyValue:StringEquals" = { "aws:CalledVia" = "elasticbeanstalk.amazonaws.com" } }
      }]
    ])
    error_message = "each boundary must allow s3:PutObjectAcl only on its own application's keys under resources/, and only through Elastic Beanstalk"
  }

  assert {
    condition = anytrue([
      for st in jsondecode(aws_iam_policy.this["boundary-production"].policy).Statement :
      st.Effect == "Allow" && contains(flatten([st.Action]), "s3:PutObject") &&
      contains(flatten([st.Resource]), "arn:aws:s3:::elasticbeanstalk-*-123456789012/resources/environments/e-zkzmvdcb3g/*")
    ])
    error_message = "production's boundary must allow writing its own environment folder (the deployment manifest)"
  }
}
