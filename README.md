# Automated AWS Backup and Cost Optimizer

Terraform provisions three scheduled Python Lambda functions with separate IAM roles:

1. **EBS snapshots** for attached volumes explicitly tagged `Backup=true`, with snapshot ownership, source, date, and expiration tags. The same daily job removes only expired snapshots tagged as managed by this project.
2. **S3 object copies** for explicitly allowlisted buckets and prefixes. Each run copies the latest visible object versions under a dated prefix in a private, versioned destination bucket.
3. **Idle EC2 scan** that reviews opted-in instances and stops a bounded number only when CloudWatch has a nearly complete low-CPU window. It runs in observe-only mode until `enable_idle_stopping = true`.

The source data shape is explicit: Terraform receives a map of source bucket names to allowed key prefixes; each Lambda has one job and one role. That keeps S3 read permissions separate from snapshot deletion and EC2 stop permissions.

## Layout

```text
.
├── lambda/lambda_function.py     # Job dispatcher and three scheduled handlers
├── main.tf                       # S3 destination, roles, functions, schedules, alarms
├── variables.tf                  # Region, allowlists, schedules, retention, safety caps
├── outputs.tf
├── versions.tf
└── terraform.tfvars.example
```

## Deploy

Prerequisites: Terraform 1.6+, AWS CLI, an AWS identity allowed to create the listed services, and Python 3.12 in the Lambda runtime. Use a non-production account first.

1. Copy `terraform.tfvars.example` to `terraform.tfvars`.
2. Set `aws_region`, a globally unique `backup_bucket_name`, and the exact source bucket prefixes. Source buckets must be in this region and readable by the deploying account's Lambda role. For cross-account sources, add a source-bucket policy allowing the generated role; review that policy separately.
3. Keep `enable_idle_stopping = false` for the first apply. Configure the reviewable schedule and retention values.
4. Run `terraform init`, `terraform plan`, inspect the IAM policies and planned bucket lifecycle, then `terraform apply`.
5. Tag only intended EBS volumes with `Backup=true`. Tag only disposable EC2 instances that may be stopped with `AutoStop=true`; optional `DoNotStop=true` protects an instance. The function also skips any instance carrying the Auto Scaling group tag.
6. Review CloudWatch logs and Lambda error alarms. The idle scanner will log candidates while observe-only mode is active. Set `enable_idle_stopping = true` and apply again only after checking the candidates.

The example file has a deliberately invalid source bucket placeholder. Replace or remove it before planning. If no S3 source bucket is needed, use `source_bucket_prefixes = {}`.

## Safety and retention

- The snapshot handler discovers **volumes**, not instances, and only snapshots attached volumes with the explicit `Backup=true` tag. It does not snapshot every volume in the account.
- Snapshots are EBS-managed recovery points. AWS does not expose EBS snapshots as ordinary objects to copy into this project's S3 bucket. The S3 job separately copies selected S3 data.
- Snapshot deletion is limited by IAM to snapshots carrying `ManagedBy=backup-cost-optimizer`; the code also retains malformed/legacy snapshots without a valid `ExpiresAt` tag and logs them for review. A snapshot referenced by an AMI may not be deletable; that failure is logged without removing other snapshots.
- S3 copies contain the latest object data under `scheduled-backups/<source-bucket>/<UTC-date>/<source-key>`. This is not a version-aware S3 replication service and does not preserve source ACLs, object tags, or historical versions. Very large buckets, high object counts, objects over the single-copy limit, and strict RPO/RTO needs should use AWS Backup, S3 Replication, DataSync, or a multipart-copy workflow instead.
- One S3 invocation has a configurable object cap. If a run exceeds it, the function reports an error after copying up to the cap, making partial work visible in CloudWatch. Repeated copies for the same UTC date overwrite the same backup keys.
- Destination bucket versioning, AES-256 server-side encryption, public access blocking, bucket-owner ownership, TLS-only access, and lifecycle expiration are enabled. Current objects expire after `object_retention_days`; old object versions also expire after that many noncurrent days. Lifecycle processing is asynchronous.
- Idle decisions require at least 80% of the expected five-minute CloudWatch CPU samples and every returned average must be at or below the threshold. Missing telemetry, young instances, Auto Scaling instances, and `DoNotStop=true` instances are skipped. Stop calls are capped by `max_instances_to_stop_per_run` and are disabled by default.
- The scanner never terminates instances. A stopped instance may still incur EBS, Elastic IP, or other attached-resource charges. This is not a general-purpose scheduler and should not be enabled on production workloads without workload-owner approval.
- EBS snapshots, S3 storage/requests, Lambda invocations, CloudWatch Logs, and alarms can incur charges. Retention limits storage but does not guarantee a specific bill reduction.
- Customer-managed KMS keys on encrypted EBS volumes may need additional key-policy and `kms:CreateGrant` permissions for the snapshot job. This project leaves those key ARNs as an account-specific review item rather than granting broad KMS access.

## What remains account-specific

- [ ] AWS account and target region
- [ ] Globally unique backup bucket name
- [ ] Source bucket allowlist and prefixes
- [ ] KMS permissions for customer-managed encrypted EBS volumes, if used
- [ ] SNS topic ARN for alarm notifications, if desired
- [ ] Chosen retention, schedules, CPU threshold, and opt-in resource tags
- [ ] IAM review, plan review, deployment, and observed run evidence

No AWS credentials, account IDs, source buckets, notifications, apply, or deployment evidence are included in this repository.

## Tear down

After exporting anything needed, run `terraform destroy`. The destination bucket uses `force_destroy = false`; empty it (including object versions and delete markers) before destroy. EBS snapshots are retained after deleting the Terraform stack because snapshots are data resources created by the Lambda. Review and delete them separately if desired.
