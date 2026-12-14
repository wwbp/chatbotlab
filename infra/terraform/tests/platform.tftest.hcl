# Runs offline: `terraform init -backend=false && terraform test`.
# The Elastic Beanstalk platform version. Left to "the newest", a plan made for
# some other change also restarts the app servers on a new platform whenever
# AWS has released one. Production names its version, so the platform changes
# only when a pull request changes that line.

mock_provider "aws" {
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
  # What AWS would call the newest platform on the day of the plan.
  mock_data "aws_elastic_beanstalk_solution_stack" {
    defaults = {
      name = "64bit Amazon Linux 2023 v9.9.9 running Docker"
    }
  }
}

mock_provider "aws" {
  alias = "us_east_1"
}

mock_provider "random" {}

variables {
  project_name         = "chatbotlab"
  admin_panel_password = "test-password-not-real"
}

run "a_named_platform_is_used_exactly" {
  command = plan

  variables {
    environment            = "production"
    eb_solution_stack_name = "64bit Amazon Linux 2023 v4.15.1 running Docker"
  }

  assert {
    condition     = aws_elastic_beanstalk_environment.chatbot_api.solution_stack_name == "64bit Amazon Linux 2023 v4.15.1 running Docker"
    error_message = "A named platform version must be used as written, not replaced by the newest."
  }

  assert {
    condition     = output.eb_solution_stack == "64bit Amazon Linux 2023 v4.15.1 running Docker"
    error_message = "The eb_solution_stack output must report the platform the environment actually uses."
  }
}

run "with_no_name_the_newest_is_used" {
  command = plan

  variables {
    environment = "test"
  }

  assert {
    condition     = aws_elastic_beanstalk_environment.chatbot_api.solution_stack_name == "64bit Amazon Linux 2023 v9.9.9 running Docker"
    error_message = "With no platform named (the on-demand test stack), the newest Docker platform is used."
  }
}

run "production_names_its_platform" {
  command = plan

  variables {
    environment = "test"
  }

  assert {
    # An assert must read something from the run, hence the output.
    condition     = output.eb_solution_stack != "" && can(regex("(?m)^eb_solution_stack_name\\s*=\\s*\"64bit Amazon Linux 2023 v[0-9]+\\.[0-9]+\\.[0-9]+ running Docker\"", file("environments/production.tfvars")))
    error_message = "environments/production.tfvars must set eb_solution_stack_name to an exact platform version."
  }
}
