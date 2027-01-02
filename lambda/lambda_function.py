"""Scheduled backup and idle-instance jobs. Each job runs with a separate IAM role."""

from __future__ import annotations

import json
import logging
import math
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

import boto3
from botocore.exceptions import ClientError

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
    keep_newest = int(os.environ.get("MIN_SNAPSHOTS_PER_VOLUME", "3"))

    existing_by_volume: set[str] = set()
    snapshots_created = 0
    snapshots_deleted = 0
    snapshots_skipped = 0
    failures = 0

    # Only this tool's snapshots are considered for idempotency or deletion.
    owned_snapshots = list(iter_snapshots())
    protected = _newest_completed(owned_snapshots, keep_newest)
    for snapshot in owned_snapshots:
        tags = _tags_to_dict(snapshot.get("Tags", []))
        volume_id = tags.get("SourceVolumeId")
        # A snapshot that errored is not a backup, so today's volume is tried again.
        if tags.get("BackupDate") == today and volume_id and snapshot.get("State") != "error":
            existing_by_volume.add(volume_id)

        expires_at = _parse_utc(tags.get("ExpiresAt"))
        if expires_at and expires_at <= now:
            if snapshot["SnapshotId"] in protected:
                continue
            try:
                ec2.delete_snapshot(SnapshotId=snapshot["SnapshotId"])
                snapshots_deleted += 1
                LOG.info("Deleted expired managed snapshot_id=%s", snapshot["SnapshotId"])
            except ClientError as error:
                if error.response["Error"]["Code"] == "InvalidSnapshot.InUse":
                    # A registered AMI still needs it. That is expected, not a failure.
                    LOG.warning("Retaining snapshot used by an AMI snapshot_id=%s", snapshot["SnapshotId"])
                else:
                    failures += 1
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
            try:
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
            except ClientError:
                failures += 1
                LOG.exception("Could not snapshot volume_id=%s", volume_id)
                continue
            existing_by_volume.add(volume_id)
            snapshots_created += 1
            LOG.info("Created snapshot for volume_id=%s source_instance_id=%s", volume_id, source_instance_id)

    result = {
        "snapshots_created": snapshots_created,
        "snapshots_deleted": snapshots_deleted,
        "snapshots_skipped_existing": snapshots_skipped,
    }
    if failures:
        # Raising marks the invocation as failed, which triggers the error alarm.
        # A retry is safe: volumes already snapshotted today are skipped.
        raise RuntimeError(f"Snapshot job had {failures} failed operation(s); completed work: {result}")
    return result


def _newest_completed(snapshots: list[dict[str, Any]], count: int) -> set[str]:
    """IDs of each volume's newest completed snapshots. Expiry never deletes these."""
    by_volume: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    for snapshot in snapshots:
        if snapshot.get("State") == "completed":
            tags = _tags_to_dict(snapshot.get("Tags", []))
            by_volume[tags.get("SourceVolumeId") or snapshot["VolumeId"]].append(snapshot)
    return {
        snapshot["SnapshotId"]
        for group in by_volume.values()
        for snapshot in sorted(group, key=lambda item: item["StartTime"], reverse=True)[:count]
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
    """Keep a current copy of each allowlisted object in the versioned backup bucket."""
    destination_bucket = os.environ["BACKUP_BUCKET"]
    backup_prefix = os.environ.get("BACKUP_PREFIX", "scheduled-backups").strip("/")
    source_bucket_prefixes: dict[str, list[str]] = json.loads(os.environ.get("SOURCE_BUCKET_PREFIXES", "{}"))
    max_objects = int(os.environ.get("MAX_OBJECTS_PER_RUN", "500"))
    copied = unchanged = failed = remaining = empty_prefixes = 0

    if not source_bucket_prefixes:
        LOG.warning("No source buckets configured; nothing to copy")
    if destination_bucket in source_bucket_prefixes:
        raise ValueError("The destination backup bucket cannot also be a source bucket")

    for source_bucket, prefixes in sorted(source_bucket_prefixes.items()):
        destination_root = "/".join(part for part in [backup_prefix, source_bucket] if part) + "/"
        # An empty list intentionally means the entire bucket. Every source bucket
        # must be listed in Terraform's explicit IAM allowlist.
        for source_prefix in prefixes or [""]:
            copied_at = {
                item["Key"]: item["LastModified"]
                for item in _iter_objects(destination_bucket, destination_root + source_prefix)
            }
            found_in_prefix = False
            for item in _iter_objects(source_bucket, source_prefix):
                found_in_prefix = True
                source_key = item["Key"]
                destination_key = destination_root + source_key
                # S3 timestamps have one-second resolution, so a tie is copied again.
                if destination_key in copied_at and copied_at[destination_key] > item["LastModified"]:
                    unchanged += 1
                elif copied >= max_objects:
                    remaining += 1
                else:
                    try:
                        # The managed copy switches to multipart for large objects.
                        s3.copy({"Bucket": source_bucket, "Key": source_key}, destination_bucket, destination_key)
                        copied += 1
                    except Exception:
                        failed += 1
                        LOG.exception("Could not copy bucket=%s key=%s", source_bucket, source_key)

            if not found_in_prefix:
                empty_prefixes += 1

    result = {"objects_copied": copied, "objects_unchanged": unchanged, "empty_prefixes": empty_prefixes}
    if failed or remaining:
        raise RuntimeError(
            f"S3 backup incomplete: failed={failed} still_to_copy={remaining} "
            f"(MAX_OBJECTS_PER_RUN={max_objects}); completed work: {result}"
        )
    return result


def _iter_objects(bucket: str, prefix: str) -> Iterator[dict[str, Any]]:
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        yield from page.get("Contents", [])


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
    idle_ids: list[str] = []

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
                if stopping_enabled:
                    idle_ids.append(instance_id)

    # One call per instance: in a shared call, one refusal can fail every stop.
    # A refused stop does not count toward the limit, or the same instance would block others every run.
    failures = 0
    for instance_id in idle_ids:
        if stopped + failures >= max_stops:
            break
        try:
            response = ec2.stop_instances(InstanceIds=[instance_id])
        except ClientError as error:
            if error.response["Error"]["Code"] in {"OperationNotPermitted", "UnsupportedOperation"}:
                # Stop protection and one-time Spot instances refuse to stop. That is expected.
                LOG.warning("Instance refuses to stop instance_id=%s", instance_id)
            else:
                failures += 1
                LOG.exception("Could not stop instance_id=%s", instance_id)
            continue
        stopped += len(response.get("StoppingInstances", []))
        LOG.warning("Requested stop for instance_id=%s", instance_id)
    if failures:
        raise RuntimeError(f"Idle scan could not stop {failures} instance(s); stopped {stopped}")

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
