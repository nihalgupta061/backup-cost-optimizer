"""Scheduled backup and idle-instance jobs. Each job runs with a separate IAM role."""

from __future__ import annotations

import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

import boto3

LOG = logging.getLogger()
LOG.setLevel(logging.INFO)

ec2 = boto3.client("ec2")
cloudwatch = boto3.client("cloudwatch")
s3 = boto3.client("s3")

MANAGED_BY = os.environ.get("PROJECT_NAME", "backup-cost-optimizer")


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Dispatch based on the function's job-specific environment setting."""
    job = os.environ.get("JOB")
    LOG.info("Starting job=%s request_id=%s", job, getattr(context, "aws_request_id", "local"))

    if job == "snapshots":
        result = run_snapshot_job()
    elif job == "s3_backup":
        result = run_s3_backup_job()
    elif job == "idle_scan":
        result = run_idle_scan_job()
    else:
        raise ValueError(f"Unsupported JOB value: {job!r}")

    LOG.info("Completed job=%s result=%s", job, json.dumps(result, sort_keys=True))
    return result


def run_snapshot_job(now: datetime | None = None) -> dict[str, int]:
    """Snapshot attached volumes tagged Backup=true; retain only our own snapshots."""
    now = now or datetime.now(timezone.utc)
    today = now.date().isoformat()
    retention_days = int(os.environ.get("SNAPSHOT_RETENTION_DAYS", "30"))
    delete_before = now - timedelta(days=retention_days)

    existing_by_volume: set[str] = set()
    snapshots_created = 0
    snapshots_deleted = 0
    snapshots_skipped = 0

    # Only this tool's snapshots are considered for idempotency or deletion.
    owned_snapshots = list(iter_snapshots())
    for snapshot in owned_snapshots:
        tags = _tags_to_dict(snapshot.get("Tags", []))
        volume_id = tags.get("SourceVolumeId")
        if tags.get("BackupDate") == today and volume_id:
            existing_by_volume.add(volume_id)

        expires_at = _parse_utc(tags.get("ExpiresAt"))
        if expires_at and expires_at <= now:
            try:
                ec2.delete_snapshot(SnapshotId=snapshot["SnapshotId"])
                snapshots_deleted += 1
                LOG.info("Deleted expired managed snapshot_id=%s", snapshot["SnapshotId"])
            except Exception:
                # A snapshot referenced by a registered AMI, for example, cannot be
                # deleted. Keep the invocation moving and leave the failure visible.
                LOG.exception("Could not delete expired snapshot_id=%s", snapshot["SnapshotId"])
        elif not expires_at:
            # Don't guess at ownership age for legacy/malformed snapshots.
            created = snapshot.get("StartTime")
            if created and created < delete_before:
                LOG.warning("Managed snapshot has no valid ExpiresAt; retaining snapshot_id=%s", snapshot["SnapshotId"])

    volumes = ec2.get_paginator("describe_volumes").paginate(
        Filters=[
            {"Name": "tag:Backup", "Values": ["true"]},
            {"Name": "attachment.status", "Values": ["attached"]},
        ]
    )

    for page in volumes:
        for volume in page.get("Volumes", []):
            volume_id = volume["VolumeId"]
            if volume_id in existing_by_volume:
                snapshots_skipped += 1
                continue

            attachments = volume.get("Attachments", [])
            source_instance_id = attachments[0].get("InstanceId", "unknown") if attachments else "unknown"
            expires_at = (now + timedelta(days=retention_days)).replace(microsecond=0).isoformat()
            ec2.create_snapshot(
                VolumeId=volume_id,
                Description=f"{MANAGED_BY} daily backup of {volume_id} on {today}",
                TagSpecifications=[
                    {
                        "ResourceType": "snapshot",
                        "Tags": [
                            {"Key": "ManagedBy", "Value": MANAGED_BY},
                            {"Key": "SourceVolumeId", "Value": volume_id},
                            {"Key": "SourceInstanceId", "Value": source_instance_id},
                            {"Key": "BackupDate", "Value": today},
                            {"Key": "ExpiresAt", "Value": expires_at},
                            {"Key": "Name", "Value": f"{MANAGED_BY}-{volume_id}-{today}"},
                        ],
                    }
                ],
            )
            existing_by_volume.add(volume_id)
            snapshots_created += 1
            LOG.info("Created snapshot for volume_id=%s source_instance_id=%s", volume_id, source_instance_id)

    return {
        "snapshots_created": snapshots_created,
        "snapshots_deleted": snapshots_deleted,
        "snapshots_skipped_existing": snapshots_skipped,
    }


def iter_snapshots() -> Iterator[dict[str, Any]]:
    """Yield only snapshots owned by this project in the current account/region."""
    paginator = ec2.get_paginator("describe_snapshots")
    for page in paginator.paginate(
        OwnerIds=["self"],
        Filters=[{"Name": "tag:ManagedBy", "Values": [MANAGED_BY]}],
    ):
        yield from page.get("Snapshots", [])


def run_s3_backup_job() -> dict[str, int]:
    """Copy allowlisted latest object versions into a dated destination prefix."""
    destination_bucket = os.environ["BACKUP_BUCKET"]
    backup_prefix = os.environ.get("BACKUP_PREFIX", "scheduled-backups").strip("/")
    source_bucket_prefixes: dict[str, list[str]] = json.loads(os.environ.get("SOURCE_BUCKET_PREFIXES", "{}"))
    max_objects = int(os.environ.get("MAX_OBJECTS_PER_RUN", "500"))
    run_date = datetime.now(timezone.utc).date().isoformat()
    copied = 0
    empty_prefixes = 0

    if not source_bucket_prefixes:
        LOG.warning("No source buckets configured; nothing to copy")
        return {"objects_copied": 0, "empty_prefixes": 0}
    if destination_bucket in source_bucket_prefixes:
        raise ValueError("The destination backup bucket cannot also be a source bucket")

    for source_bucket, prefixes in sorted(source_bucket_prefixes.items()):
        # An empty list intentionally means the entire bucket. Every source bucket
        # must be listed in Terraform's explicit IAM allowlist.
        effective_prefixes = prefixes or [""]
        for source_prefix in effective_prefixes:
            paginator = s3.get_paginator("list_objects_v2")
            found_in_prefix = False
            for page in paginator.paginate(Bucket=source_bucket, Prefix=source_prefix):
                for item in page.get("Contents", []):
                    found_in_prefix = True
                    if copied >= max_objects:
                        raise RuntimeError(
                            f"S3 copy reached MAX_OBJECTS_PER_RUN={max_objects}; increase the reviewed limit or use a bulk backup service"
                        )

                    source_key = item["Key"]
                    destination_key = "/".join(
                        part for part in [backup_prefix, source_bucket, run_date, source_key] if part
                    )
                    s3.copy_object(
                        Bucket=destination_bucket,
                        Key=destination_key,
                        CopySource={"Bucket": source_bucket, "Key": source_key},
                    )
                    copied += 1

            if not found_in_prefix:
                empty_prefixes += 1

    return {"objects_copied": copied, "empty_prefixes": empty_prefixes}


def run_idle_scan_job(now: datetime | None = None) -> dict[str, int]:
    """Fail closed unless a tagged instance has complete low-CPU telemetry."""
    now = now or datetime.now(timezone.utc)
    threshold = float(os.environ.get("IDLE_CPU_THRESHOLD_PERCENT", "5"))
    window_minutes = int(os.environ.get("IDLE_WINDOW_MINUTES", "60"))
    minimum_age_minutes = int(os.environ.get("MINIMUM_INSTANCE_AGE_MINUTES", "30"))
    max_stops = int(os.environ.get("MAX_INSTANCES_TO_STOP_PER_RUN", "10"))
    stopping_enabled = os.environ.get("ENABLE_IDLE_STOPPING", "false").lower() == "true"

    if window_minutes < 15 or window_minutes > 1440 or window_minutes % 5:
        raise ValueError("IDLE_WINDOW_MINUTES must be a multiple of five between 15 and 1440")

    candidates = ec2.get_paginator("describe_instances").paginate(
        Filters=[
            {"Name": "tag:AutoStop", "Values": ["true"]},
            {"Name": "instance-state-name", "Values": ["running"]},
        ]
    )
    scanned = 0
    idle = 0
    skipped = 0
    stopped = 0
    stop_ids: list[str] = []

    for page in candidates:
        for reservation in page.get("Reservations", []):
            for instance in reservation.get("Instances", []):
                scanned += 1
                instance_id = instance["InstanceId"]
                tags = _tags_to_dict(instance.get("Tags", []))
                if tags.get("DoNotStop", "").lower() == "true" or "aws:autoscaling:groupName" in tags:
                    skipped += 1
                    LOG.info("Skipping protected or Auto Scaling instance_id=%s", instance_id)
                    continue

                launched_at = instance.get("LaunchTime")
                if not launched_at or launched_at > now - timedelta(minutes=minimum_age_minutes):
                    skipped += 1
                    LOG.info("Skipping recently launched instance_id=%s", instance_id)
                    continue

                if not _is_idle(instance_id, now, window_minutes, threshold):
                    skipped += 1
                    continue

                idle += 1
                LOG.info("Idle candidate instance_id=%s stopping_enabled=%s", instance_id, stopping_enabled)
                if stopping_enabled and len(stop_ids) < max_stops:
                    stop_ids.append(instance_id)

    # Boto3 permits up to 100 instance IDs per call. The configurable cap defaults
    # to 10 so an accidental tag change has a bounded effect.
    for offset in range(0, len(stop_ids), 100):
        batch = stop_ids[offset : offset + 100]
        response = ec2.stop_instances(InstanceIds=batch)
        stopped += len(response.get("StoppingInstances", []))
        LOG.warning("Requested stop for instance_ids=%s", batch)

    return {
        "instances_scanned": scanned,
        "idle_candidates": idle,
        "instances_skipped": skipped,
        "instances_stopped": stopped,
        "observe_only": not stopping_enabled,
    }


def _is_idle(instance_id: str, now: datetime, window_minutes: int, threshold: float) -> bool:
    """Require nearly complete five-minute CPU samples, all below threshold."""
    end = now.replace(second=0, microsecond=0)
    start = end - timedelta(minutes=window_minutes)
    response = cloudwatch.get_metric_statistics(
        Namespace="AWS/EC2",
        MetricName="CPUUtilization",
        Dimensions=[{"Name": "InstanceId", "Value": instance_id}],
        StartTime=start,
        EndTime=end,
        Period=300,
        Statistics=["Average"],
    )
    datapoints = response.get("Datapoints", [])
    expected = window_minutes // 5
    minimum_samples = math.ceil(expected * 0.8)
    if len(datapoints) < minimum_samples:
        LOG.info(
            "Skipping instance_id=%s due to sparse CPU data points=%d expected_at_least=%d",
            instance_id,
            len(datapoints),
            minimum_samples,
        )
        return False

    max_cpu = max(point["Average"] for point in datapoints)
    return max_cpu <= threshold


def _tags_to_dict(tags: list[dict[str, str]]) -> dict[str, str]:
    return {tag["Key"]: tag["Value"] for tag in tags if "Key" in tag and "Value" in tag}


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        LOG.warning("Invalid ExpiresAt snapshot tag value=%r", value)
        return None
