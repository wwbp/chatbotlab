# -----------------------------------------------------------------------------
# elasticbeanstalk.tf — the application server that runs the Django backend
#
# Elastic Beanstalk manages the EC2 instances, load balancer, auto-scaling
# group, and health monitoring for me. I give it a Docker platform so it runs
# the existing Dockerfile from the api/ directory.
#
# I inject every environment variable the application needs directly into the
# EB environment configuration. Terraform resolves all the values (database
# endpoint, Redis URL, S3 bucket name) from the other resources in this
# configuration, so there is nothing to copy and paste manually. Secrets are
# the exception: the environment gets only the NAMES of their Secrets Manager
# secrets (APP_SECRET_ID, DATABASE_SECRET_ID), and the application reads the
# values at start. An EB setting is readable by anyone who can describe the
# environment and is kept in Terraform state.
#
# Important: Terraform provisions the infrastructure here. The application
# code is deployed separately by the GitHub Actions workflow
# (.github/workflows/production.yml; by hand on the test stack). On first apply, EB will
# be in a "No Data" health state until the first `eb deploy` runs — that is
# expected and not an error.
#
# Key launch template note (October 2024 change):
#   AWS no longer allows new launch configurations. I set DisableIMDSv1=true
#   which signals EB to use a launch template instead. Without this flag,
#   EB silently tries to create a launch configuration and fails on new accounts.
# -----------------------------------------------------------------------------

# The newest Docker platform, used when no version is named
# (var.eb_solution_stack_name): the on-demand test stack always starts fresh.
# Production names its version, so a plan made for some other change never
# also restarts the app servers on a new platform.
data "aws_elastic_beanstalk_solution_stack" "docker_al2023" {
  most_recent = true
  name_regex  = "^64bit Amazon Linux 2023 .* running Docker$"
}

locals {
  eb_solution_stack_name = var.eb_solution_stack_name != "" ? var.eb_solution_stack_name : data.aws_elastic_beanstalk_solution_stack.docker_al2023.name
}

# -----------------------------------------------------------------------------
# EB Application — the logical container for all deployments
# -----------------------------------------------------------------------------

resource "aws_elastic_beanstalk_application" "chatbot_api" {
  name        = local.name_prefix
  description = "I hold all deployed versions of the ChatbotLab Django API. The Elastic Beanstalk environment below runs the active version."
}

# -----------------------------------------------------------------------------
# EB Environment — the running infrastructure (EC2, ALB, auto-scaling)
# -----------------------------------------------------------------------------

resource "aws_elastic_beanstalk_environment" "chatbot_api" {
  name                = "${local.name_prefix}-env"
  application         = aws_elastic_beanstalk_application.chatbot_api.name
  solution_stack_name = local.eb_solution_stack_name
  tier                = "WebServer"

  # ----- VPC placement -------------------------------------------------------
  # I put the load balancer and instances in the public subnets so they can
  # reach the internet (to pull Docker images, call OpenAI/Anthropic, etc.)
  # without paying for a NAT Gateway. The database and cache are in private
  # subnets and reachable only via security group rules.

  setting {
    namespace = "aws:ec2:vpc"
    name      = "VPCId"
    value     = aws_vpc.main.id
  }
  setting {
    namespace = "aws:ec2:vpc"
    name      = "Subnets"
    value     = join(",", aws_subnet.public[*].id)
  }
  setting {
    namespace = "aws:ec2:vpc"
    name      = "ELBSubnets"
    value     = join(",", aws_subnet.public[*].id)
  }
  setting {
    namespace = "aws:ec2:vpc"
    name      = "AssociatePublicIpAddress"
    value     = "true"
  }

  # ----- Load balancer -------------------------------------------------------
  setting {
    namespace = "aws:elasticbeanstalk:environment"
    name      = "LoadBalancerType"
    value     = "application"
  }
  setting {
    namespace = "aws:elasticbeanstalk:environment"
    name      = "ServiceRole"
    value     = aws_iam_role.eb_service_role.arn
  }
  # Assign the load_balancer security group to the ALB so only the ports I
  # defined in security_groups.tf are open to the internet.
  setting {
    namespace = "aws:elbv2:loadbalancer"
    name      = "SecurityGroups"
    value     = aws_security_group.load_balancer.id
  }
  # HTTPS only, as live production: CloudFront connects https-only to the
  # origin name (dns.tf) and checks this certificate against it. The port 80
  # listener is off, so nothing reaches the app in clear text; the load
  # balancer still forwards to the instances on port 80 inside the VPC.
  setting {
    namespace = "aws:elbv2:listener:443"
    name      = "Protocol"
    value     = "HTTPS"
  }
  setting {
    namespace = "aws:elbv2:listener:443"
    name      = "SSLCertificateArns"
    value     = aws_acm_certificate_validation.origin.certificate_arn
  }
  setting {
    namespace = "aws:elbv2:listener:443"
    name      = "SSLPolicy"
    value     = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  }
  setting {
    namespace = "aws:elbv2:listener:default"
    name      = "ListenerEnabled"
    value     = "false"
  }

  # ----- Instances -----------------------------------------------------------
  # DisableIMDSv1=true is the flag that tells EB to use a launch template
  # instead of a launch configuration. Required on all accounts created after
  # October 2024 (and best practice on older accounts too).
  setting {
    namespace = "aws:autoscaling:launchconfiguration"
    name      = "DisableIMDSv1"
    value     = "true"
  }
  setting {
    namespace = "aws:ec2:instances"
    name      = "InstanceTypes"
    value     = var.eb_instance_type
  }
  setting {
    namespace = "aws:autoscaling:launchconfiguration"
    name      = "IamInstanceProfile"
    value     = aws_iam_instance_profile.eb_instance_profile.name
  }
  setting {
    namespace = "aws:autoscaling:launchconfiguration"
    name      = "SecurityGroups"
    value     = aws_security_group.app_instances.id
  }

  # ----- Auto scaling --------------------------------------------------------
  # 0 instances while the migration window is open (migration.tf): a running
  # app writes to the database (and its entrypoint runs migrate) while the
  # copy empties, loads and verifies it. Closing the window starts it again.
  setting {
    namespace = "aws:autoscaling:asg"
    name      = "MinSize"
    value     = var.migration_window ? "0" : "1"
  }
  setting {
    namespace = "aws:autoscaling:asg"
    name      = "MaxSize"
    # Caller-controlled: 1 is plenty for most studies, raise it if hundreds of
    # conversations run at once.
    value = var.migration_window ? "0" : tostring(var.eb_max_instances)
  }

  # ----- Health check --------------------------------------------------------
  # /health/ is a lightweight endpoint in chatbot/urls.py that returns 200
  # without touching the database. EB uses it to decide if an instance is
  # ready to receive traffic.
  setting {
    namespace = "aws:elasticbeanstalk:application"
    name      = "Application Healthcheck URL"
    value     = "/health/"
  }

  # The setting above is the legacy one, and on a load-balanced environment it
  # does not reach the load balancer: the target group reads its health check
  # from this namespace instead, and left unset it defaults to "/". Django
  # serves no route at "/" — the React app is served from S3, and Django only
  # answers /api/, /health/ and /static/admin/ — so the target group health
  # checked a path that always 404s and every instance sat permanently
  # unhealthy with Target.ResponseCodeMismatch.
  #
  # This is easy to miss because the environment still serves traffic: an ALB
  # falls open and routes to all targets when none are healthy. With a single
  # instance everything looks fine while the environment reports Severe; the
  # moment there is more than one instance, or an instance is replaced, the
  # load balancer has no healthy target to shift traffic to.
  setting {
    namespace = "aws:elasticbeanstalk:environment:process:default"
    name      = "HealthCheckPath"
    value     = "/health/"
  }
  setting {
    namespace = "aws:elasticbeanstalk:environment:process:default"
    name      = "MatcherHTTPCode"
    value     = "200"
  }
  setting {
    namespace = "aws:elasticbeanstalk:healthreporting:system"
    name      = "SystemType"
    value     = "enhanced"
  }

  # Logs go to CloudWatch (/aws/elasticbeanstalk/<environment>/...). The
  # instances may not upload log bundles to Elastic Beanstalk's shared bucket
  # (permissions boundary), so this is the only way to read eb-engine.log and
  # the container's output. The test stack's log groups go with it.
  dynamic "setting" {
    for_each = {
      StreamLogs        = "true"
      RetentionInDays   = "30"
      DeleteOnTerminate = var.environment == "test" ? "true" : "false"
    }
    content {
      namespace = "aws:elasticbeanstalk:cloudwatch:logs"
      name      = setting.key
      value     = setting.value
    }
  }

  # ===========================================================================
  # Application environment variables
  # Endpoints and the names of the secrets are injected here, so the
  # application code never needs to know where it is running.
  # tests/secrets.tftest.hcl refuses a setting that carries a secret value.
  # ===========================================================================

  # ----- Django core ---------------------------------------------------------
  setting {
    namespace = "aws:elasticbeanstalk:application:environment"
    name      = "DEBUG"
    value     = "False"
  }
  setting {
    namespace = "aws:elasticbeanstalk:application:environment"
    name      = "BACKEND_ENVIRONMENT"
    value     = var.environment
  }
  # SECRET_KEY, OPENAI_API_KEY, ANTHROPIC_API_KEY and SURVEY_INGEST_TOKEN,
  # from the secret an administrator fills (secrets.tf). The name, not the ARN: it
  # survives the secret being recreated.
  setting {
    namespace = "aws:elasticbeanstalk:application:environment"
    name      = "APP_SECRET_ID"
    value     = data.aws_secretsmanager_secret.app.name
  }
  setting {
    namespace = "aws:elasticbeanstalk:application:environment"
    name      = "ALLOWED_HOSTS"
    # Wildcard lets the EB health checker reach the app without knowing the
    # exact hostname. Tighten this to your domain after DNS is configured.
    value = "*"
  }

  # Browsers send Origin on every admin POST. Django compares it against the
  # request's own origin, which here is http://<prefix>-origin.<zone> — the
  # Host CloudFront sends, and Django sees plain HTTP from the load balancer —
  # while the browser sends https://<cloudfront-domain>. Without the real
  # front-end origin listed, every admin login fails with
  # "CSRF verification failed" and settings.py falls back to the wwbp domains,
  # which no other deployment is served from.
  #
  # This cannot name the distribution directly: CloudFront's origin is this
  # environment, so referencing aws_cloudfront_distribution here would make
  # the two resources depend on each other. The wildcard form Django supports
  # covers the generated *.cloudfront.net name without creating that cycle.
  # It only relaxes the origin check — the CSRF token itself is still required
  # and is unreadable cross-origin, so the protection still holds.
  setting {
    namespace = "aws:elasticbeanstalk:application:environment"
    name      = "CSRF_TRUSTED_ORIGINS"
    value     = local.frontend_origins
  }
  setting {
    namespace = "aws:elasticbeanstalk:application:environment"
    name      = "CORS_ALLOWED_ORIGINS"
    value     = local.frontend_origins
  }

  # ----- Database ------------------------------------------------------------
  setting {
    namespace = "aws:elasticbeanstalk:application:environment"
    name      = "DATABASE_HOST"
    value     = aws_db_instance.main.address
  }
  setting {
    namespace = "aws:elasticbeanstalk:application:environment"
    name      = "DATABASE_PORT"
    value     = "3306"
  }
  setting {
    namespace = "aws:elasticbeanstalk:application:environment"
    name      = "DATABASE_NAME"
    value     = "chatbot_db"
  }
  # The master user's name and password, from the secret RDS keeps (rds.tf).
  setting {
    namespace = "aws:elasticbeanstalk:application:environment"
    name      = "DATABASE_SECRET_ID"
    value     = aws_db_instance.main.master_user_secret[0].secret_arn
  }
  # Django under ASGI must open a connection per request: a kept connection
  # is shared across threads and breaks under load (technical reference,
  # "Known gotchas"). Set explicitly so a hand-set value cannot linger.
  setting {
    namespace = "aws:elasticbeanstalk:application:environment"
    name      = "CONN_MAX_AGE"
    value     = "0"
  }

  # ----- Server --------------------------------------------------------------
  # Read by the Dockerfile CMD. Uvicorn workers are async, so two per vCPU of
  # a t3.small (2 vCPU, 2 GB) is enough and fits in memory. With ASGI and
  # CONN_MAX_AGE=0 each in-flight request holds its own database connection,
  # so connections follow concurrent requests across all instances (1 to 3
  # in production), not the worker count; watch RDS DatabaseConnections
  # against max_connections when scaling out.
  setting {
    namespace = "aws:elasticbeanstalk:application:environment"
    name      = "GUNICORN_WORKERS"
    value     = "4"
  }
  # Load-test switch: on, participants get canned replies. Pinned off so a
  # value set by hand during a load test cannot survive into a study.
  setting {
    namespace = "aws:elasticbeanstalk:application:environment"
    name      = "MOCK_LLM"
    value     = "false"
  }

  # ----- Cache ---------------------------------------------------------------
  setting {
    namespace = "aws:elasticbeanstalk:application:environment"
    name      = "REDIS_URL"
    # The rediss:// prefix (double-s) enables TLS. ElastiCache Serverless
    # requires TLS and rejects plaintext connections.
    value = local.redis_url
  }

  # ----- AWS / S3 ------------------------------------------------------------
  setting {
    namespace = "aws:elasticbeanstalk:application:environment"
    name      = "AWS_BUCKET_NAME"
    value     = aws_s3_bucket.application_data.id
  }
  setting {
    namespace = "aws:elasticbeanstalk:application:environment"
    name      = "AWS_REGION"
    value     = var.aws_region
  }

  # ----- Email ---------------------------------------------------------------
  # Staff invites and password resets (api/chatbot/staff_auth.py). Production
  # sends through SES and the test stack prints to its log unless the
  # variables say otherwise (locals.tf). An unset value is left out rather
  # than sent empty: settings.py reads these with os.getenv(name, default),
  # and an empty string would replace the default. The matching SES
  # permission is in iam.tf.
  dynamic "setting" {
    for_each = {
      for name, value in {
        SITE_URL           = local.site_url
        EMAIL_BACKEND      = local.email_backend
        DEFAULT_FROM_EMAIL = local.default_from_email
      } : name => value if value != ""
    }
    content {
      namespace = "aws:elasticbeanstalk:application:environment"
      name      = setting.key
      value     = setting.value
    }
  }

  # ----- Database access page ------------------------------------------------
  # Only where a bastion exists (bastion.tf): the group whose inbound rules
  # the app manages, the address the page shows as the SSH host, and the
  # private address the database sees the bastion at (personal logins work
  # from it alone). Without them the page says database access is not set up.
  dynamic "setting" {
    for_each = var.database_bastion_enabled ? {
      DB_BASTION_SECURITY_GROUP_ID = aws_security_group.bastion[0].id
      DB_BASTION_HOST              = aws_eip.bastion[0].public_ip
      DB_BASTION_PRIVATE_IP        = aws_instance.bastion[0].private_ip
    } : {}
    content {
      namespace = "aws:elasticbeanstalk:application:environment"
      name      = setting.key
      value     = setting.value
    }
  }

  # ----- Admin panel ---------------------------------------------------------
  # api/entrypoint.sh runs `manage.py createsuperuser --noinput` on every
  # container start while DJANGO_SUPERUSER_PASSWORD is set (an existing user
  # makes it fail harmlessly). Only the test stack, whose database starts
  # empty, gets these. Production's database is copied from the live one with
  # its real admins: creating accounts at boot there would add an 'admin'
  # superuser whose password sits in Terraform state. If production ever needs
  # one, run `manage.py createsuperuser` once by hand.
  dynamic "setting" {
    for_each = var.environment == "test" ? {
      DJANGO_SUPERUSER_USERNAME = "admin"
      DJANGO_SUPERUSER_EMAIL    = "admin@example.com"
      DJANGO_SUPERUSER_PASSWORD = var.admin_panel_password
    } : {}
    content {
      namespace = "aws:elasticbeanstalk:application:environment"
      name      = setting.key
      value     = setting.value
    }
  }
}
