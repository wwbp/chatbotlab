# Non-secret settings for the production stack.
#
# The Deploy Infrastructure workflow reads this file. A change here is
# reviewed in a pull request and applied only by a manual run from main.
#
# Not here, on purpose:
#   environment, project_name   set by the workflow together with the state
#                               key; setting them here could cross the
#                               environments
#   passwords, API keys, tokens GitHub secrets (see the workflow header)

eb_instance_type  = "t3.small"
eb_max_instances  = 3
db_instance_class = "db.t3.small"

# Production holds study data. These are also the defaults, written out so a
# change to them shows in review; variables.tf refuses any relaxation here.
deletion_protection     = true
backup_retention_period = 7
force_destroy_buckets   = false

# The web ACL in waf.tf (live production's rules). variables.tf refuses false.
waf_enabled = true

# Custom domain, e.g. "chatbot.mylab.org", a name in the Route 53 zone
# (dns_zone_name). Empty: the CloudFront URL is used. Setting it makes the
# next apply create and validate the certificate; the name moves to this
# stack only with cutover_dns = true (docs/deployment/data-migration.rst,
# step 11: the old distribution must give up the alias first).
domain_name = "bot.wwbp.org"
cutover_dns = true

# Where invite and password-reset links point, and an allowed CORS/CSRF origin.
# Set apart from domain_name: moving the bot.wwbp.org alias to this stack's
# CloudFront is a cutover step, and the alias cannot be on two distributions.
site_url = "https://bot.wwbp.org"

# The migration window (docs/deployment/data-migration.rst, steps 5 to 10).
# Was open on 2026-12-08: the final snapshot's encrypted copy is restored privately into this
# stack and the new app is held at 0 instances. Closed again in step 10.
migration_window          = false
migration_source_snapshot = "chatbotlab-production-migration-source-20261208-2102"
migration_freeze_time     = "2026-12-08T21:00:27Z"

# The SSH tunnel server for the "Database access" admin page
# (docs/deployment/technical-reference.rst, "Database access with a SQL tool").
database_bastion_enabled = true

# The Elastic Beanstalk platform, named exactly so it changes only through a
# pull request. To take a platform update: change this line, plan, apply.
# The newest version is listed by:
#   aws elasticbeanstalk list-available-solution-stacks --query "SolutionStacks[?contains(@, 'Amazon Linux 2023') && contains(@, 'running Docker')] | [0]"
eb_solution_stack_name = "64bit Amazon Linux 2023 v4.15.1 running Docker"
