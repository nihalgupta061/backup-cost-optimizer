data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}
data "archive_file" "lambda" {
  type        = "zip"
  source_dir  = "${path.module}/lambda"
  output_path = "${path.module}/build/backup_optimizer.zip"
  excludes    = ["__pycache__/**", "*.pyc"]
}

locals {
  backup_prefix = "scheduled-backups"

  function_names = {
    snapshots = "${var.project_name}-snapshots"
    s3_backup = "${var.project_name}-s3-backup"
    idle_scan = "${var.project_name}-idle-scan"
  }

  schedule_expressions = {
    snapshots = var.snapshot_schedule
    s3_backup = var.s3_backup_schedule
    idle_scan = var.idle_scan_schedule
  }

  statements = {
    snapshots = [
      {
        Effect   = "Allow"
        Action   = ["ec2:DescribeVolumes", "ec2:DescribeSnapshots"]
        Resource = "*"
      },
      {
        Effect   = "Allow"
        Action   = ["ec2:CreateSnapshot"]
        Resource = "arn:${data.aws_partition.current.partition}:ec2:${var.aws_region}:${data.aws_caller_identity.current.account_id}:volume/*"
        Condition = {
          StringEquals = { "ec2:ResourceTag/Backup" = "true" }
        }
      },
      # CreateSnapshot is checked against the new snapshot as well as the volume.
      # Snapshot ARNs have no account ID.
      {
        Effect   = "Allow"
        Action   = ["ec2:CreateSnapshot"]
        Resource = "arn:${data.aws_partition.current.partition}:ec2:${var.aws_region}::snapshot/*"
        Condition = {
          StringEquals = { "aws:RequestTag/ManagedBy" = var.project_name }
        }
      },
      {
        Effect   = "Allow"
        Action   = ["ec2:CreateTags"]
        Resource = "arn:${data.aws_partition.current.partition}:ec2:${var.aws_region}::snapshot/*"
        Condition = {
          StringEquals = {
            "ec2:CreateAction"         = "CreateSnapshot"
            "aws:RequestTag/ManagedBy" = var.project_name
          }
        }
      },
      {
        Effect   = "Allow"
        Action   = ["ec2:DeleteSnapshot"]
        Resource = "arn:${data.aws_partition.current.partition}:ec2:${var.aws_region}::snapshot/*"
        Condition = {
          StringEquals = { "ec2:ResourceTag/ManagedBy" = var.project_name }
        }
      }
    ]

    s3_backup = [
      {
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:PutObjectTagging", "s3:AbortMultipartUpload"]
        Resource = "arn:${data.aws_partition.current.partition}:s3:::${var.backup_bucket_name}/*"
      },
      {
        # Listing the copies is how unchanged objects are skipped.
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = "arn:${data.aws_partition.current.partition}:s3:::${var.backup_bucket_name}"
        Condition = {
          StringLike = { "s3:prefix" = ["${local.backup_prefix}/*"] }
        }
      }
    ]

    idle_scan = [
      {
        Effect   = "Allow"
        Action   = ["ec2:DescribeInstances"]
        Resource = "*"
      },
      {
        Effect   = "Allow"
        Action   = ["cloudwatch:GetMetricStatistics"]
        Resource = "*"
      },
      {
        Effect   = "Allow"
        Action   = ["ec2:StopInstances"]
        Resource = "arn:${data.aws_partition.current.partition}:ec2:${var.aws_region}:${data.aws_caller_identity.current.account_id}:instance/*"
        Condition = {
          StringEquals            = { "ec2:ResourceTag/AutoStop" = "true" }
          StringNotEqualsIfExists = { "ec2:ResourceTag/DoNotStop" = "true" }
          StringNotLikeIfExists   = { "ec2:ResourceTag/aws:autoscaling:groupName" = "*" }
        }
      }
    ]
  }

  jobs = {
    snapshots = {
      description = "Create tagged EBS volume snapshots and prune this project's expired snapshots."
      environment = {
        JOB                      = "snapshots"
        PROJECT_NAME             = var.project_name
        SNAPSHOT_RETENTION_DAYS  = tostring(var.snapshot_retention_days)
        MIN_SNAPSHOTS_PER_VOLUME = tostring(var.min_snapshots_per_volume)
      }
    }
    s3_backup = {
      description = "Copy new and changed objects from allowlisted S3 prefixes to the versioned backup bucket."
      environment = {
        JOB                    = "s3_backup"
        PROJECT_NAME           = var.project_name
        BACKUP_BUCKET          = var.backup_bucket_name
        BACKUP_PREFIX          = local.backup_prefix
        SOURCE_BUCKET_PREFIXES = jsonencode(var.source_bucket_prefixes)
        MAX_OBJECTS_PER_RUN    = tostring(var.max_objects_per_run)
      }
    }
    idle_scan = {
      description = "Observe CPU on opted-in EC2 instances and stop only approved idle instances."
      environment = {
        JOB                           = "idle_scan"
        ENABLE_IDLE_STOPPING          = tostring(var.enable_idle_stopping)
        IDLE_CPU_THRESHOLD_PERCENT    = tostring(var.idle_cpu_threshold_percent)
        IDLE_WINDOW_MINUTES           = tostring(var.idle_window_minutes)
        MINIMUM_INSTANCE_AGE_MINUTES  = tostring(var.minimum_instance_age_minutes)
        MAX_INSTANCES_TO_STOP_PER_RUN = tostring(var.max_instances_to_stop_per_run)
      }
    }
  }
}

resource "aws_s3_bucket" "backups" {
  bucket        = var.backup_bucket_name
  force_destroy = false
}

resource "aws_s3_bucket_public_access_block" "backups" {
  bucket                  = aws_s3_bucket.backups.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "backups" {
  bucket = aws_s3_bucket.backups.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "backups" {
  bucket = aws_s3_bucket.backups.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "backups" {
  bucket = aws_s3_bucket.backups.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "backups" {
  bucket     = aws_s3_bucket.backups.id
  depends_on = [aws_s3_bucket_versioning.backups]
  rule {
    id     = "expire-scheduled-backups"
    status = "Enabled"

    filter {}

    # Keys are stable, so the current version is the backup and must not expire.
    noncurrent_version_expiration {
      noncurrent_days = var.object_retention_days
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

resource "aws_s3_bucket_policy" "backups_tls_only" {
  bucket = aws_s3_bucket.backups.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "DenyInsecureTransport"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource = [
        aws_s3_bucket.backups.arn,
        "${aws_s3_bucket.backups.arn}/*"
      ]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
}

resource "aws_iam_role" "job" {
  for_each = local.jobs
  name     = local.function_names[each.key]

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "job" {
  for_each = local.jobs
  name     = "${local.function_names[each.key]}-permissions"
  role     = aws_iam_role.job[each.key].id

  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = local.statements[each.key]
  })
}

resource "aws_iam_role_policy" "logging" {
  for_each = local.jobs
  name     = "${local.function_names[each.key]}-logging"
  role     = aws_iam_role.job[each.key].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = "arn:${data.aws_partition.current.partition}:logs:${var.aws_region}:${data.aws_caller_identity.current.account_id}:log-group:/aws/lambda/${local.function_names[each.key]}:log-stream:*"
    }]
  })
}

resource "aws_iam_role_policy" "source_bucket_list" {
  for_each = var.source_bucket_prefixes
  name     = substr("${var.project_name}-src-list-${each.key}", 0, 128)
  role     = aws_iam_role.job["s3_backup"].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["s3:ListBucket"]
      Resource = "arn:${data.aws_partition.current.partition}:s3:::${each.key}"
      Condition = {
        StringLike = { "s3:prefix" = length(each.value) == 0 ? [""] : each.value }
      }
    }]
  })
}

resource "aws_iam_role_policy" "source_bucket_read" {
  for_each = var.source_bucket_prefixes
  name     = substr("${var.project_name}-src-read-${each.key}", 0, 128)
  role     = aws_iam_role.job["s3_backup"].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = ["s3:GetObject", "s3:GetObjectTagging"]
      Resource = [
        for prefix in(length(each.value) == 0 ? [""] : each.value) :
        "arn:${data.aws_partition.current.partition}:s3:::${each.key}/${prefix}*"
      ]
    }]
  })
}

resource "aws_cloudwatch_log_group" "job" {
  for_each          = local.jobs
  name              = "/aws/lambda/${local.function_names[each.key]}"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "job" {
  for_each         = local.jobs
  function_name    = local.function_names[each.key]
  description      = each.value.description
  role             = aws_iam_role.job[each.key].arn
  runtime          = "python3.12"
  handler          = "lambda_function.lambda_handler"
  filename         = data.archive_file.lambda.output_path
  source_code_hash = data.archive_file.lambda.output_base64sha256
  timeout          = var.lambda_timeout_seconds
  memory_size      = var.lambda_memory_mb

  environment {
    variables = each.value.environment
  }

  depends_on = [
    aws_iam_role_policy.job,
    aws_iam_role_policy.logging,
    aws_iam_role_policy.source_bucket_list,
    aws_iam_role_policy.source_bucket_read,
    aws_cloudwatch_log_group.job
  ]
}

# No automatic retry for the idle scan: a retry would get a fresh stop allowance, so one
# schedule tick could stop more than max_instances_to_stop_per_run. The next tick retries.
resource "aws_lambda_function_event_invoke_config" "idle_scan" {
  function_name          = aws_lambda_function.job["idle_scan"].function_name
  maximum_retry_attempts = 0
}

resource "aws_cloudwatch_event_rule" "job" {
  for_each            = local.jobs
  name                = local.function_names[each.key]
  description         = each.value.description
  schedule_expression = local.schedule_expressions[each.key]
}

resource "aws_cloudwatch_event_target" "job" {
  for_each  = local.jobs
  rule      = aws_cloudwatch_event_rule.job[each.key].name
  target_id = local.function_names[each.key]
  arn       = aws_lambda_function.job[each.key].arn

  depends_on = [aws_lambda_permission.eventbridge]
}

resource "aws_lambda_permission" "eventbridge" {
  for_each      = local.jobs
  statement_id  = "AllowEventBridge${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.job[each.key].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.job[each.key].arn
}

resource "aws_sns_topic" "alerts" {
  name = "${var.project_name}-alerts"
}

resource "aws_sns_topic_subscription" "alarm_email" {
  count     = var.alarm_email == "" ? 0 : 1
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alarm_email
}

resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  for_each            = local.jobs
  alarm_name          = "${local.function_names[each.key]}-errors"
  alarm_description   = "A scheduled ${each.key} Lambda invocation failed. Check the function log group."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = concat([aws_sns_topic.alerts.arn], var.alarm_actions)
  dimensions = {
    FunctionName = aws_lambda_function.job[each.key].function_name
  }
}
