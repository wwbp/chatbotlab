# Non-secret settings for the on-demand test stack. It lives in the same AWS
# account as production (and the hand-built live deployment); the workflow
# tags everything Environment=test, and the test role may touch only that.
# Applied for a rehearsal or a risky change, tested, then destroyed with the
# Destroy Infrastructure workflow.
#
# email_backend stays unset: the test stack's email goes to the application
# log. It must not send through the account's SES identities (the test
# boundary denies ses:Send* as well).
#
# Not here, on purpose:
#   environment, project_name   set by the workflow together with the state
#                               key
#   passwords, API keys, tokens GitHub secrets (see the workflow header)

eb_instance_type  = "t3.small"
eb_max_instances  = 1
db_instance_class = "db.t3.micro"

# Disposable: no deletion protection, one day of backups, and terraform
# destroy may delete the buckets with their objects. Only the test stack may
# set these (variables.tf); it holds no study data.
deletion_protection     = false
backup_retention_period = 1
force_destroy_buckets   = true

domain_name = ""

# The web ACL (waf.tf) costs about $11 a month; the test stack goes without
# it. Set true to rehearse with production's rules.
waf_enabled = false

# Data-move rehearsal (docs/deployment/data-migration.rst, "Rehearsal
# source"), on the test/rehearsal-1 branch only. The snapshot is an encrypted
# copy of the old database's automated snapshot of 2026-12-01 10:41 UTC;
# nothing is frozen in a rehearsal, so the freeze time is just before it.
# The scripts come from the commit this branch was cut from (main does not
# have them yet); the task refuses them unless they match this checkout.
migration_window          = false
migration_source_snapshot = "chatbotlab-test-migration-source-20261201-2218"
migration_freeze_time     = "2026-12-01T10:00:00Z"
migration_code_ref        = "f3a9fe119661ffcddcf02a2ae5d9361a4109ea16"
