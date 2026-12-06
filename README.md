# Automated AWS Backup and Cost Optimizer

Terraform provisions three scheduled Python Lambda functions with separate IAM roles:

1. **EBS snapshots** for attached volumes explicitly tagged `Backup=true`, with snapshot ownership, source, date, and expiration tags. The same daily job removes only expired snapshots tagged as managed by this project.
2. **S3 object copies** for explicitly allowlisted buckets and prefixes. Each run copies new and changed objects to stable keys in a private, versioned destination bucket.
3. **Idle EC2 scan** that reviews opted-in instances and stops a bounded number only when CloudWatch has a nearly complete low-CPU window. It runs in observe-only mode until `enable_idle_stopping = true`.

The source data shape is explicit: Terraform receives a map of source bucket names to allowed key prefixes; each Lambda has one job and one role. That keeps S3 read permissions separate from snapshot deletion and EC2 stop permissions.

## See it work

No AWS account is needed. With Python 3.12:

```bash
pip install -r requirements-dev.txt
python scripts/demo.py
```

The real Lambda handler runs all three jobs against [moto](https://github.com/getmoto/moto), an in-memory stand-in for AWS:

```text
1. EBS snapshots (one attached volume tagged Backup=true, 5 expired snapshots)
   first run:  created 1, deleted 2
   second run: created 0, deleted 1
   kept:       2020-01-04, 2020-01-05, 2026-11-30 (never fewer than the newest 3)

2. S3 backup (3 objects)
   first run:          copied 3
   after changing one: copied 1, unchanged 2

3. Idle instances
   observe only:     1 idle candidate, 0 stopped
   stopping enabled: 1 stopped
     batch-idle    CPU    1%  [AutoStop]  -> stopped
     web-busy      CPU   60%  [AutoStop]  -> running
     db-protected  CPU    1%  [AutoStop, DoNotStop]  -> running
     not-opted-in  CPU    1%  [no tags]  -> running
```

*Output from one local run; the date of the newest snapshot changes each day. The second snapshot run creates nothing, because today's snapshot exists, and can expire one more old one now that three newer snapshots are complete. IAM, schedules and real AWS behaviour are not exercised, so this is not evidence of a deployment.*

## Layout

```text
.
├── lambda/lambda_function.py     # Job dispatcher and three scheduled handlers
├── scripts/demo.py               # Run all three jobs locally, without AWS
├── scripts/invoke.sh             # Run one job on demand (Bash, AWS CLI)
├── tests/                        # pytest with moto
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
6. Set `alarm_email` to receive job failures, and confirm the SNS message. Review CloudWatch logs and Lambda error alarms. The idle scanner will log candidates while observe-only mode is active. Set `enable_idle_stopping = true` and apply again only after checking the candidates.

The example file has a deliberately invalid source bucket placeholder. Replace or remove it before planning. If no S3 source bucket is needed, use `source_bucket_prefixes = {}`.

## Run a job on demand

```bash
scripts/invoke.sh idle-scan            # or snapshots, s3-backup
scripts/invoke.sh s3-backup my-project # when project_name differs from the default
```

This runs the deployed job for real with its configured settings. The script exits non-zero if the function reports an error.

## Safety and retention

- The snapshot handler discovers **volumes**, not instances, and only snapshots attached volumes with the explicit `Backup=true` tag. It does not snapshot every volume in the account.
- Snapshots are EBS-managed recovery points. AWS does not expose EBS snapshots as ordinary objects to copy into this project's S3 bucket. The S3 job separately copies selected S3 data.
- Snapshot deletion is limited by IAM to snapshots carrying this project's `ManagedBy` tag. The code retains snapshots without a valid `ExpiresAt` tag and logs them for review.
- Expiry never deletes the newest `min_snapshots_per_volume` (default 3) completed snapshots of a volume. This also means the last snapshots of a deleted or untagged volume stay, and keep costing money, until you delete them.
- A snapshot used by a registered AMI is retained and logged. Any other failed snapshot or deletion lets the remaining volumes finish, then fails the job.
- S3 copies are stored as `scheduled-backups/<source-bucket>/<source-key>`. An object is skipped when its copy is newer than the source. A source object overwritten while it is being copied can be missed until it changes again.
- Deleting a source object does not delete its copy. Overwritten copies become old versions and expire after `object_retention_days` as noncurrent versions; current copies do not expire.
- This is not S3 replication and does not copy ACLs or historical versions. Objects of 8 MB or more are copied in parts: their tags are not copied, and metadata preservation depends on the boto3 version in the Lambda runtime. Archived (Glacier) objects cannot be copied without a restore and are reported as failures. Large datasets and strict RPO/RTO needs call for AWS Backup, S3 Replication or DataSync.
- One S3 invocation copies at most `max_objects_per_run` objects. While objects remain, the run reports an error and the next run, including Lambda's automatic retries, continues where it stopped.
- Destination bucket versioning, AES-256 server-side encryption, public access blocking, bucket-owner ownership, TLS-only access, and a lifecycle rule for old versions are enabled. Lifecycle processing is asynchronous.
- Idle decisions require at least 80% of the expected five-minute CloudWatch CPU samples and every returned average must be at or below the threshold. Missing telemetry, young instances, Auto Scaling instances, and `DoNotStop=true` instances are skipped. Stop calls are capped by `max_instances_to_stop_per_run` and are disabled by default.
- The scanner never terminates instances. A stopped instance may still incur EBS, Elastic IP, or other attached-resource charges. This is not a general-purpose scheduler and should not be enabled on production workloads without workload-owner approval.
- EBS snapshots, S3 storage/requests, Lambda invocations, CloudWatch Logs, and alarms can incur charges. Retention limits storage but does not guarantee a specific bill reduction.
- Customer-managed KMS keys on encrypted EBS volumes may need additional key-policy and `kms:CreateGrant` permissions for the snapshot job. This project leaves those key ARNs as an account-specific review item rather than granting broad KMS access.

## What remains account-specific

- [ ] AWS account and target region
- [ ] Globally unique backup bucket name
- [ ] Source bucket allowlist and prefixes
- [ ] KMS permissions for customer-managed encrypted EBS volumes, if used
- [ ] Alarm email address or extra SNS topic ARNs, if desired
- [ ] KMS permissions for KMS-encrypted source objects, if used
- [ ] Chosen retention, schedules, CPU threshold, and opt-in resource tags
- [ ] IAM review, plan review, deployment, and observed run evidence

No AWS credentials, account IDs, source buckets, notifications, apply, or deployment evidence are included in this repository.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

The tests run the jobs against [moto](https://github.com/getmoto/moto), an in-memory AWS stand-in that does not enforce IAM. `tests/test_least_privilege.py` reads `main.tf` and fails if a role gains a permission this README does not describe, if deleting snapshots or stopping instances loses its tag condition, if idle stopping is on by default, or if the backup bucket stops being private, encrypted and versioned. It checks the policy text, not what AWS enforces. The GitHub Actions workflow also runs `shellcheck`, `terraform fmt -check` and `terraform validate`.

## Tear down

After exporting anything needed, run `terraform destroy`. The destination bucket uses `force_destroy = false`; empty it (including object versions and delete markers) before destroy. EBS snapshots are retained after deleting the Terraform stack because snapshots are data resources created by the Lambda. Review and delete them separately if desired.
