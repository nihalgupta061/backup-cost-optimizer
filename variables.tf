variable "aws_region" {
  description = "AWS region used for the schedule, functions, and backup bucket. Source buckets must be in this region for this example."
  type        = string
  default     = "us-east-1"
}

variable "project_name" {
  description = "Lowercase prefix used for named resources."
  type        = string
  default     = "backup-cost-optimizer"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,34}$", var.project_name))
    error_message = "project_name must start with a lowercase letter and contain 3-35 lowercase letters, digits, or hyphens."
  }
}

variable "environment" {
  description = "Environment label attached to resources."
  type        = string
  default     = "portfolio"
}

variable "backup_bucket_name" {
  description = "Globally unique name for the destination S3 backup bucket."
  type        = string
}

variable "source_bucket_prefixes" {
  description = "Explicit source bucket allowlist and object prefixes to copy. An empty prefix list backs up the full bucket."
  type        = map(list(string))
  default     = {}

  validation {
    condition = alltrue(flatten([
      for prefixes in values(var.source_bucket_prefixes) : [
        for prefix in prefixes : prefix == "" || endswith(prefix, "/")
      ]
    ]))
    error_message = "Each source prefix must be empty (whole bucket) or end in '/'."
  }
}

variable "snapshot_schedule" {
  description = "EventBridge schedule for tagged EBS snapshots and retention cleanup (UTC)."
  type        = string
  default     = "cron(0 2 * * ? *)"
}

variable "s3_backup_schedule" {
  description = "EventBridge schedule for selected S3 object copies (UTC)."
  type        = string
  default     = "cron(0 3 ? * SUN *)"
}

variable "idle_scan_schedule" {
  description = "EventBridge schedule for idle instance scans (UTC)."
  type        = string
  default     = "rate(1 hour)"
}

variable "snapshot_retention_days" {
  description = "Age after which snapshots created by this tool are deleted."
  type        = number
  default     = 30

  validation {
    condition     = var.snapshot_retention_days >= 1 && var.snapshot_retention_days <= 3650 && floor(var.snapshot_retention_days) == var.snapshot_retention_days
    error_message = "snapshot_retention_days must be between 1 and 3650."
  }
}

variable "min_snapshots_per_volume" {
  description = "Newest completed snapshots of each volume that expiry never deletes."
  type        = number
  default     = 3

  validation {
    condition     = var.min_snapshots_per_volume >= 1 && var.min_snapshots_per_volume <= 100 && floor(var.min_snapshots_per_volume) == var.min_snapshots_per_volume
    error_message = "min_snapshots_per_volume must be between 1 and 100."
  }
}

variable "object_retention_days" {
  description = "Days to keep superseded versions of backup objects. The current copy does not expire."
  type        = number
  default     = 90

  validation {
    condition     = var.object_retention_days >= 1 && var.object_retention_days <= 3650 && floor(var.object_retention_days) == var.object_retention_days
    error_message = "object_retention_days must be between 1 and 3650."
  }
}

variable "max_objects_per_run" {
  description = "Upper bound on objects copied by one S3 backup invocation. The Lambda reports an error while objects remain; the next run continues."
  type        = number
  default     = 500

  validation {
    condition     = var.max_objects_per_run >= 1 && var.max_objects_per_run <= 10000 && floor(var.max_objects_per_run) == var.max_objects_per_run
    error_message = "max_objects_per_run must be between 1 and 10000."
  }
}

variable "idle_cpu_threshold_percent" {
  description = "An opted-in instance must remain at or below this average CPU value throughout the full idle window."
  type        = number
  default     = 5

  validation {
    condition     = var.idle_cpu_threshold_percent >= 0 && var.idle_cpu_threshold_percent <= 100
    error_message = "idle_cpu_threshold_percent must be between 0 and 100."
  }
}

variable "idle_window_minutes" {
  description = "CPU observation window; must be a multiple of five and between 15 and 1440 minutes."
  type        = number
  default     = 60

  validation {
    condition     = var.idle_window_minutes >= 15 && var.idle_window_minutes <= 1440 && floor(var.idle_window_minutes) == var.idle_window_minutes && var.idle_window_minutes % 5 == 0
    error_message = "idle_window_minutes must be a multiple of five between 15 and 1440."
  }
}

variable "minimum_instance_age_minutes" {
  description = "Minimum age before an instance can be considered idle."
  type        = number
  default     = 30

  validation {
    condition     = var.minimum_instance_age_minutes >= 15 && var.minimum_instance_age_minutes <= 1440 && floor(var.minimum_instance_age_minutes) == var.minimum_instance_age_minutes
    error_message = "minimum_instance_age_minutes must be between 15 and 1440."
  }
}

variable "enable_idle_stopping" {
  description = "Set true only after reviewing the opt-in tag and protection rules. Defaults to observe-only mode."
  type        = bool
  default     = false
}

variable "max_instances_to_stop_per_run" {
  description = "Maximum number of opted-in instances that one invocation can stop."
  type        = number
  default     = 10

  validation {
    condition     = var.max_instances_to_stop_per_run >= 1 && var.max_instances_to_stop_per_run <= 100 && floor(var.max_instances_to_stop_per_run) == var.max_instances_to_stop_per_run
    error_message = "max_instances_to_stop_per_run must be between 1 and 100."
  }
}

variable "lambda_timeout_seconds" {
  description = "Timeout for scheduled functions (up to AWS Lambda's 900 second maximum)."
  type        = number
  default     = 900

  validation {
    condition     = var.lambda_timeout_seconds >= 30 && var.lambda_timeout_seconds <= 900 && floor(var.lambda_timeout_seconds) == var.lambda_timeout_seconds
    error_message = "lambda_timeout_seconds must be between 30 and 900."
  }
}

variable "lambda_memory_mb" {
  description = "Memory allocated to each scheduled function."
  type        = number
  default     = 512

  validation {
    condition     = var.lambda_memory_mb >= 128 && var.lambda_memory_mb <= 10240 && floor(var.lambda_memory_mb) == var.lambda_memory_mb
    error_message = "lambda_memory_mb must be between 128 and 10240."
  }
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention for the three functions."
  type        = number
  default     = 30

  validation {
    condition     = contains([1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1827, 3653], var.log_retention_days)
    error_message = "log_retention_days must be an AWS CloudWatch Logs retention value."
  }
}

variable "alarm_email" {
  description = "Optional email address subscribed to the alerts topic. Leave empty to create the topic without a subscription."
  type        = string
  default     = ""
  nullable    = false
}

variable "alarm_actions" {
  description = "Additional SNS topic ARNs to notify when a scheduled Lambda reports an error."
  type        = list(string)
  default     = []
}
