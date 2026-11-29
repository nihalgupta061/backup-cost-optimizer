output "backup_bucket_name" {
  description = "Private S3 destination bucket for dated object copies."
  value       = aws_s3_bucket.backups.bucket
}

output "lambda_function_names" {
  description = "Scheduled functions for snapshot, S3 copy, and idle-instance jobs."
  value       = { for job, function in aws_lambda_function.job : job => function.function_name }
}

output "alerts_topic_arn" {
  description = "SNS topic that receives scheduled-job error alarms."
  value       = aws_sns_topic.alerts.arn
}

output "lambda_error_alarms" {
  description = "CloudWatch alarms for scheduled Lambda invocation errors."
  value       = { for job, alarm in aws_cloudwatch_metric_alarm.lambda_errors : job => alarm.alarm_name }
}
