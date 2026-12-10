# -----------------------------------------------------------------------------
# outputs.tf — values printed after `terraform apply` completes
#
# After a successful apply, Terraform prints everything defined here.
# I use this file to surface the six deploy secret values (see below for
# which secret names each environment uses), the two URLs you can open in a
# browser, and a few values useful for debugging.
#
# You can re-print outputs at any time with:
#   terraform output
# Or read a single value with:
#   terraform output -raw cloudfront_url
# -----------------------------------------------------------------------------

# -----------------------------------------------------------------------------
# URLs — open these in a browser after the first `eb deploy`
# -----------------------------------------------------------------------------

output "frontend_url" {
  description = "The CloudFront URL where the React application is served. This is your public frontend address."
  # The custom domain serves this stack only from the cutover (cutover_dns).
  value = var.cutover_dns ? "https://${var.domain_name}" : "https://${aws_cloudfront_distribution.frontend.domain_name}"
}

output "backend_api_url" {
  description = "The load balancer, under the name CloudFront reaches it at (HTTPS only). Its security group admits only CloudFront, so check health through the site: scripts/smoke.sh <frontend_url>."
  value       = "https://${local.origin_domain_name}"
}

# -----------------------------------------------------------------------------
# Deploy secret values
# For a production stack, each value goes into the GitHub secret that
# production.yml reads (AWS_PROD_* / AWS_S3_PROD_*); setup.sh prints them and
# the Deploy Infrastructure workflow writes them when asked. The test stack
# has no app deploy workflow. Never copy these into the plain AWS_* names
# staging.yml reads: it deploys the hand-built dev site and empties its
# frontend bucket first.
# -----------------------------------------------------------------------------

output "github_secret_AWS_ACCOUNT_ID" {
  description = "AWS account ID. Production deploy secret: AWS_PROD_ACCOUNT_ID."
  value       = data.aws_caller_identity.current.account_id
}

output "github_secret_AWS_ROLE_NAME" {
  description = "IAM role GitHub Actions assumes via OIDC. Production deploy secret: AWS_PROD_ROLE_NAME."
  value       = aws_iam_role.github_actions_deployment.name
}

output "github_secret_AWS_S3_BUCKET_NAME_FRONTEND" {
  description = "Frontend bucket. Holds the compiled React app. Production deploy secret: AWS_S3_PROD_BUCKET_NAME_FRONTEND."
  value       = aws_s3_bucket.frontend_assets.id
}

output "github_secret_AWS_CLOUDFRONT_DISTRIBUTION_ID" {
  description = "CloudFront distribution invalidated after each frontend deploy. Production deploy secret: AWS_PROD_CLOUDFRONT_DISTRIBUTION_ID."
  value       = aws_cloudfront_distribution.frontend.id
}

output "github_secret_AWS_BACKEND_APPLICATION_NAME" {
  description = "Elastic Beanstalk application. Production deploy secret: AWS_PROD_BACKEND_APPLICATION_NAME."
  value       = aws_elastic_beanstalk_application.chatbot_api.name
}

output "github_secret_AWS_BACKEND_ENVIRONMENT_NAME" {
  description = "Elastic Beanstalk environment. Production deploy secret: AWS_PROD_BACKEND_ENVIRONMENT_NAME."
  value       = aws_elastic_beanstalk_environment.chatbot_api.name
}

# -----------------------------------------------------------------------------
# Infrastructure details — useful for debugging and manual verification
# -----------------------------------------------------------------------------

output "rds_endpoint" {
  description = "The RDS MySQL hostname. Use this to connect with a MySQL client for debugging: mysql -h <endpoint> -u chatbot_user -p chatbot_db"
  value       = aws_db_instance.main.address
}

output "data_bucket_name" {
  description = "The S3 bucket where the application stores avatars, uploads, and voice audio. Check it with: aws s3 ls s3://<bucket>/avatar/"
  value       = aws_s3_bucket.application_data.id
}

output "redis_url" {
  description = "The ElastiCache Redis connection URL injected into the application. Marked sensitive — use `terraform output -raw redis_url` to display it."
  value       = local.redis_url
  sensitive   = true
}

output "eb_solution_stack" {
  description = "The exact Docker platform version EB is running. Useful to know if you need to check for platform updates."
  value       = data.aws_elastic_beanstalk_solution_stack.docker_al2023.name
}

output "cloudfront_domain_name" {
  description = "The raw CloudFront domain name (e.g. d1abc123.cloudfront.net). With cutover_dns, Terraform points the custom domain's A/AAAA alias records here."
  value       = aws_cloudfront_distribution.frontend.domain_name
}

output "acm_validation_cname_name" {
  description = "The custom domain certificate's DNS validation record name (Terraform writes it in the Route 53 zone). Empty when no custom domain is configured."
  value       = var.domain_name != "" ? tolist(aws_acm_certificate.custom_domain[0].domain_validation_options)[0].resource_record_name : ""
}

output "acm_validation_cname_value" {
  description = "The custom domain certificate's DNS validation record value (Terraform writes it in the Route 53 zone). Empty when no custom domain is configured."
  value       = var.domain_name != "" ? tolist(aws_acm_certificate.custom_domain[0].domain_validation_options)[0].resource_record_value : ""
}

# In the migration window only (migration.tf): what the runbook's commands
# take. Null outside it.
output "migration_runner" {
  description = "The migration task: its definition (register-task-definition --cli-input-json), its network configuration (run-task --network-configuration) and its log group."
  value       = local.migration_runner
}

output "database_bastion_host" {
  description = "The bastion's public address: the SSH host in a researcher's SQL tool (user: tunnel). Null when no bastion exists."
  value       = one(aws_eip.bastion[*].public_ip)
}
