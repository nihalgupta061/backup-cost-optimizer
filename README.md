# Automated AWS Backup and Cost Optimizer

[![ci](https://github.com/nihalgupta061/backup-cost-optimizer/actions/workflows/ci.yml/badge.svg)](https://github.com/nihalgupta061/backup-cost-optimizer/actions/workflows/ci.yml)

Three scheduled Python Lambdas that snapshot tagged EC2 volumes, copy chosen S3 data to a versioned backup bucket and stop idle instances, each with its own least-privilege IAM role.

**Stack:** Python (boto3), Bash, Lambda, EventBridge schedules, EC2/EBS, S3, IAM, CloudWatch, SNS, Terraform.

```mermaid
flowchart LR
    S1[daily 02:00 UTC] --> L1[snapshot Lambda]
    S2[Sundays 03:00 UTC] --> L2[S3 backup Lambda]
    S3S[hourly] --> L3[idle scan Lambda]
    L1 -->|volumes tagged Backup=true| EBS[(EBS snapshots<br/>30-day retention)]
    L2 -->|new and changed objects| B[(S3 backup bucket<br/>versioned, private)]
    Src[(allowlisted source prefixes)] --> L2
    CW[CloudWatch CPU] --> L3
    L3 -->|AutoStop=true and idle| EC2[stop instance]
    L1 & L2 & L3 -.->|errors| A[CloudWatch alarms] --> SNS[SNS topic]
```

## Try it without an AWS account

```bash
pip install -r requirements-dev.txt
python scripts/demo.py
```

The real Lambda handler runs all three jobs against [moto](https://github.com/getmoto/moto), an in-memory stand-in for AWS:

```text
1. EBS snapshots (one attached volume tagged Backup=true, 5 expired snapshots)
   first run:  created 1, deleted 2
   second run: created 0, deleted 1
   kept:       2020-01-04, 2020-01-05, 2026-12-30 (never fewer than the newest 3)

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

*Output from one local run; the newest snapshot date is the day you run it. IAM, schedules and real AWS behaviour are not exercised.*

## Safety rules

Deleting snapshots and stopping servers are the dangerous parts, so both are fenced in.

| Risk | Protection |
| --- | --- |
| Deleting someone else's snapshot | Code and IAM only touch snapshots tagged `ManagedBy` this project. |
| Losing the last good backup | The newest 3 completed snapshots of each volume are never expired. |
| Deleting a snapshot an AMI needs | AWS refuses; the job keeps it and carries on. |
| Missing a day's backup | A snapshot that errored does not count, so a later run takes it again. |
| Stopping the wrong instance | Only `AutoStop=true`; never `DoNotStop=true` or Auto Scaling members. Observe-only until `enable_idle_stopping = true`. |
| Stopping on bad data | Needs at least 80% of the CPU samples in the window, every one at or below the threshold. New instances are skipped. |
| A tagging mistake stopping everything | At most 10 stops per scheduled run, with automatic retries off for this job. |
| One failure blocking the rest | Volumes, objects and instances are processed one at a time; unexpected errors fail the run at the end and raise an alarm. |

## Design decisions

- **One role per job.** The S3 copier cannot delete snapshots and the idle scanner cannot read your data. IAM also enforces the tag conditions, so a code bug cannot go past them.
- **Stable object keys plus versioning.** Unchanged files are skipped, and an overwritten copy stays as an old version for 90 days.
- **Own Lambdas instead of AWS Backup or Data Lifecycle Manager.** This project is about showing the automation and its permissions. In production, prefer those managed services.

## Deploy

You need Terraform 1.6+, AWS CLI and credentials that can create these resources. Use a non-production account first.

```bash
cp terraform.tfvars.example terraform.tfvars
# set aws_region, backup_bucket_name and source_bucket_prefixes ({} for none)
terraform init
terraform plan      # review the IAM policies and lifecycle rules
terraform apply
```

1. Tag volumes to back up with `Backup=true`, and disposable instances with `AutoStop=true`.
2. Set `alarm_email` and confirm the SNS message to hear about failures.
3. Read the idle scan's logs for a few days. Only then set `enable_idle_stopping = true` and apply again.

Run a deployed job on demand (this acts for real):

```bash
scripts/invoke.sh idle-scan            # or snapshots, s3-backup
scripts/invoke.sh s3-backup my-project # if you changed project_name
```

## Restore

A volume, as a new one beside the original:

```bash
aws ec2 describe-snapshots --owner-ids self --filters Name=tag:SourceVolumeId,Values=vol-REPLACE \
  --query "sort_by(Snapshots,&StartTime)[].[SnapshotId,StartTime,State]" --output table
aws ec2 create-volume --snapshot-id snap-REPLACE --availability-zone us-east-1a
```

Attach the new volume to an instance in that zone and mount it.

An object:

```bash
aws s3 cp s3://BACKUP_BUCKET/scheduled-backups/SOURCE_BUCKET/path/file s3://SOURCE_BUCKET/path/file
# An older copy: list the versions, then fetch one.
aws s3api list-object-versions --bucket BACKUP_BUCKET --prefix scheduled-backups/SOURCE_BUCKET/path/file
aws s3api get-object --bucket BACKUP_BUCKET --key scheduled-backups/SOURCE_BUCKET/path/file --version-id VERSION file
```

The tests cover the snapshot lookup and the object copy against moto. None of these commands has been run against AWS.

## Cost and teardown

Snapshots, S3 storage and requests, Lambda, CloudWatch Logs and alarms can charge you. A stopped instance still pays for its disks and any Elastic IP.

`terraform destroy` removes the stack. The backup bucket has `force_destroy = false`, so empty it (all versions) first. Snapshots created by the Lambda are not managed by Terraform and remain until you delete them.

## Known limits

- The newest 3 snapshots of a deleted or untagged volume stay, and keep costing money, until you delete them.
- Volumes are snapshotted one by one, so a multi-volume instance does not get one consistent point in time.
- Idle means low CPU only; a busy disk or network does not count. Do not tag workloads that can be idle on CPU but in use.
- S3: deletions are not propagated, ACLs and old versions are not copied, and objects of 8 MB or more lose their tags. An object overwritten while it is being copied can be missed until it changes again.
- Archived (Glacier) objects need a restore first and are reported as failures.
- One run copies at most `max_objects_per_run` objects, then reports an error; the next run continues.
- Customer-managed KMS keys (on volumes or source objects) need extra permissions that are not granted here.

## Tests

```bash
python -m pytest -q
```

The jobs run against moto, and `tests/test_least_privilege.py` fails if `main.tf` widens a role beyond what is described here. GitHub Actions also runs `shellcheck`, `terraform fmt -check` and `terraform validate`.

**Not deployed:** nothing has been applied to a real AWS account, and no savings have been measured.
