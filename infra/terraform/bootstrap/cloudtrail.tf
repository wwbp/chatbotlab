# -----------------------------------------------------------------------------
# One CloudTrail trail for the whole account: who called which AWS API, when,
# from where, and why it was refused. It records management events only (read
# and write), in every region. It does not record data events (S3 object
# reads and writes, Lambda invocations).
#
# The account is shared, so the trail records every team's API calls, not only
# ChatbotLab's. See ../README.md, "The audit trail (CloudTrail)".
#
# Kept simple on purpose: no CloudWatch Logs delivery, no KMS key of our own,
# no Insights. The first copy of management events is free; we pay for S3
# storage only.
#
# A person applies this with the rest of bootstrap. No apply role can stop the
# trail or change its bucket: they have no CloudTrail write action, the bucket
# name is outside <project_name>-<env>-*, and neither resource carries an
# Environment tag (tests/bootstrap.tftest.hcl checks all three).
# -----------------------------------------------------------------------------

locals {
  trail_name   = "${var.project_name}-management-events"
  trail_bucket = "${var.project_name}-cloudtrail-${var.account_id}"
  # Written out, not read from the resources: the bucket policy must exist
  # before the trail does.
  trail_arn        = "arn:aws:cloudtrail:${var.aws_region}:${var.account_id}:trail/${local.trail_name}"
  trail_bucket_arn = "arn:aws:s3:::${local.trail_bucket}"
  # No Environment tag: the apply roles' tag-based grants must not match.
  trail_tags = { Project = var.project_name, Purpose = "cloudtrail", ManagedBy = "bootstrap" }
}

resource "aws_s3_bucket" "cloudtrail" {
  bucket = local.trail_bucket
  tags   = local.trail_tags

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_public_access_block" "cloudtrail" {
  bucket = aws_s3_bucket.cloudtrail.bucket

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# S3's own keys. A KMS key of our own would cost $1 a month plus requests, and
# would let us say who may decrypt the logs. The bucket policy does that job.
resource "aws_s3_bucket_server_side_encryption_configuration" "cloudtrail" {
  bucket = aws_s3_bucket.cloudtrail.bucket

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# Logs older than 90 days are deleted. `aws cloudtrail lookup-events` also
# reaches back 90 days.
resource "aws_s3_bucket_lifecycle_configuration" "cloudtrail" {
  bucket = aws_s3_bucket.cloudtrail.bucket

  rule {
    id     = "expire-after-90-days"
    status = "Enabled"
    filter {
      prefix = ""
    }
    expiration {
      days = 90
    }
  }
}

resource "aws_s3_bucket_policy" "cloudtrail" {
  bucket = aws_s3_bucket.cloudtrail.bucket
  # Both change the bucket's settings: one at a time.
  depends_on = [aws_s3_bucket_public_access_block.cloudtrail]

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      # The two grants CloudTrail needs, for this trail only (aws:SourceArn):
      # no other trail, in this account or another, can write here.
      {
        Sid       = "CloudTrailChecksTheBucket"
        Effect    = "Allow"
        Principal = { Service = "cloudtrail.amazonaws.com" }
        Action    = "s3:GetBucketAcl"
        Resource  = local.trail_bucket_arn
        Condition = { StringEquals = { "aws:SourceArn" = local.trail_arn } }
      },
      {
        Sid       = "CloudTrailWritesLogs"
        Effect    = "Allow"
        Principal = { Service = "cloudtrail.amazonaws.com" }
        Action    = "s3:PutObject"
        Resource  = "${local.trail_bucket_arn}/AWSLogs/${var.account_id}/*"
        Condition = { StringEquals = {
          "aws:SourceArn" = local.trail_arn
          "s3:x-amz-acl"  = "bucket-owner-full-control"
        } }
      },
      {
        Sid       = "DenyWithoutTls"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [local.trail_bucket_arn, "${local.trail_bucket_arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      # The roles that GitHub Actions and the application use may not read,
      # change or delete the logs. Ours hold no grant on this bucket anyway.
      # github-actions-service-acc is the older deploy role: it holds
      # AmazonS3FullAccess, and workflows in several repositories can assume it.
      {
        Sid       = "DenyAutomationRoles"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [local.trail_bucket_arn, "${local.trail_bucket_arn}/*"]
        Condition = { ArnLike = { "aws:PrincipalArn" = [
          "arn:aws:iam::${var.account_id}:role/${var.project_name}-*",
          "arn:aws:iam::${var.account_id}:role/github-actions-service-acc",
        ] } }
      },
    ]
  })
}

resource "aws_cloudtrail" "management" {
  name           = local.trail_name
  s3_bucket_name = aws_s3_bucket.cloudtrail.bucket
  tags           = local.trail_tags

  enable_logging                = true
  is_multi_region_trail         = true
  include_global_service_events = true # IAM, STS, CloudFront
  enable_log_file_validation    = true # a changed or deleted log file can be detected

  # Management events, read and write. No data_resource block: no data events.
  event_selector {
    read_write_type           = "All"
    include_management_events = true
  }

  # CloudTrail checks at creation that it can write to the bucket.
  depends_on = [aws_s3_bucket_policy.cloudtrail]

  lifecycle {
    prevent_destroy = true
  }
}

output "cloudtrail_bucket_name" {
  value = aws_s3_bucket.cloudtrail.bucket
}
