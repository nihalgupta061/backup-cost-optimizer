"""Run all three jobs against a pretend AWS account and show what changed.

No AWS account is used. The real Lambda handler runs against moto, an in-memory
stand-in, so IAM permissions and schedules are not exercised.

    pip install -r requirements-dev.txt
    python scripts/demo.py
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import time
from datetime import datetime, timedelta, timezone

import boto3
from moto import mock_aws

ROOT = pathlib.Path(__file__).resolve().parents[1]
INSTANCES = (
    # name, tags, CPU percent over the last hour
    ("batch-idle", {"AutoStop": "true"}, 1.0),
    ("web-busy", {"AutoStop": "true"}, 60.0),
    ("db-protected", {"AutoStop": "true", "DoNotStop": "true"}, 1.0),
    ("not-opted-in", {}, 1.0),
)

# Job settings that this demo leaves at the Lambda's defaults.
DEFAULTED_SETTINGS = (
    "SNAPSHOT_RETENTION_DAYS",
    "MIN_SNAPSHOTS_PER_VOLUME",
    "BACKUP_PREFIX",
    "MAX_OBJECTS_PER_RUN",
    "IDLE_CPU_THRESHOLD_PERCENT",
    "IDLE_WINDOW_MINUTES",
    "MAX_INSTANCES_TO_STOP_PER_RUN",
)

# Ignore this computer's AWS and job settings, so that leftovers cannot change the
# results and nothing here can reach AWS.
for name in [name for name in os.environ if name.startswith("AWS_") or name in DEFAULTED_SETTINGS]:
    del os.environ[name]
os.environ.update(
    AWS_CONFIG_FILE=os.devnull,
    AWS_SHARED_CREDENTIALS_FILE=os.devnull,
    AWS_ACCESS_KEY_ID="demo",
    AWS_SECRET_ACCESS_KEY="demo",
    AWS_SESSION_TOKEN="demo",
    AWS_DEFAULT_REGION="us-east-1",
    PROJECT_NAME="backup-cost-optimizer",
    BACKUP_BUCKET="demo-backups",
    SOURCE_BUCKET_PREFIXES=json.dumps({"demo-source": ["exports/"]}),
    MINIMUM_INSTANCE_AGE_MINUTES="0",  # the pretend instances were launched seconds ago
    ENABLE_IDLE_STOPPING="false",
)


def load_jobs():
    spec = importlib.util.spec_from_file_location("lambda_function", ROOT / "lambda" / "lambda_function.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(jobs, name, **settings):
    os.environ.update(JOB=name, **settings)
    return jobs.lambda_handler({}, None)


def tag_list(tags):
    return [{"Key": key, "Value": value} for key, value in tags.items()]


def create_instances():
    ec2 = boto3.client("ec2")
    cloudwatch = boto3.client("cloudwatch")
    image = ec2.describe_images()["Images"][0]["ImageId"]
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    ids = {}
    for name, tags, cpu in INSTANCES:
        reservation = ec2.run_instances(
            ImageId=image,
            MinCount=1,
            MaxCount=1,
            TagSpecifications=[{"ResourceType": "instance", "Tags": tag_list({"Name": name, **tags})}],
        )
        ids[name] = reservation["Instances"][0]["InstanceId"]
        cloudwatch.put_metric_data(
            Namespace="AWS/EC2",
            MetricData=[
                {
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": ids[name]}],
                    "Timestamp": now - timedelta(minutes=minutes),
                    "Value": cpu,
                }
                for minutes in range(3, 60, 5)
            ],
        )
    return ids


def snapshot_demo(jobs, instance_id):
    ec2 = boto3.client("ec2")
    zone = ec2.describe_instances(InstanceIds=[instance_id])["Reservations"][0]["Instances"][0]["Placement"]
    volume = ec2.create_volume(
        Size=8,
        AvailabilityZone=zone["AvailabilityZone"],
        TagSpecifications=[{"ResourceType": "volume", "Tags": tag_list({"Backup": "true"})}],
    )["VolumeId"]
    ec2.attach_volume(VolumeId=volume, InstanceId=instance_id, Device="/dev/sdf")
    for day in range(1, 6):
        old = {
            "ManagedBy": "backup-cost-optimizer",
            "SourceVolumeId": volume,
            "BackupDate": f"2020-01-0{day}",
            "ExpiresAt": f"2020-02-0{day}T00:00:00+00:00",
        }
        ec2.create_snapshot(VolumeId=volume, TagSpecifications=[{"ResourceType": "snapshot", "Tags": tag_list(old)}])
        time.sleep(1.1)  # give each snapshot a later start time, as on separate days

    first = run(jobs, "snapshots")
    second = run(jobs, "snapshots")
    kept = sorted(
        {tag["Value"] for snapshot in jobs.iter_snapshots() for tag in snapshot["Tags"] if tag["Key"] == "BackupDate"}
    )

    print("1. EBS snapshots (one attached volume tagged Backup=true, 5 expired snapshots)")
    print(f"   first run:  created {first['snapshots_created']}, deleted {first['snapshots_deleted']}")
    print(f"   second run: created {second['snapshots_created']}, deleted {second['snapshots_deleted']}")
    print(f"   kept:       {', '.join(kept)} (never fewer than the newest 3)")


def s3_demo(jobs):
    s3 = boto3.client("s3")
    for bucket in ("demo-source", "demo-backups"):
        s3.create_bucket(Bucket=bucket)
    for name in ("orders.csv", "users.csv", "report.txt"):
        s3.put_object(Bucket="demo-source", Key=f"exports/{name}", Body=b"version 1")
    time.sleep(1.1)  # S3 timestamps have one-second resolution.

    first = run(jobs, "s3_backup")
    s3.put_object(Bucket="demo-source", Key="exports/orders.csv", Body=b"version 2")
    second = run(jobs, "s3_backup")

    print("\n2. S3 backup (3 objects)")
    print(f"   first run:          copied {first['objects_copied']}")
    print(
        f"   after changing one: copied {second['objects_copied']}, "
        f"unchanged {second['objects_unchanged']}"
    )


def idle_demo(jobs, ids):
    ec2 = boto3.client("ec2")
    observed = run(jobs, "idle_scan", ENABLE_IDLE_STOPPING="false")
    stopped = run(jobs, "idle_scan", ENABLE_IDLE_STOPPING="true")

    print("\n3. Idle instances")
    print(
        f"   observe only:     {observed['idle_candidates']} idle candidate, "
        f"{observed['instances_stopped']} stopped"
    )
    print(f"   stopping enabled: {stopped['instances_stopped']} stopped")
    for name, tags, cpu in INSTANCES:
        found = ec2.describe_instances(InstanceIds=[ids[name]])["Reservations"][0]["Instances"][0]
        state = "running" if found["State"]["Name"] == "running" else "stopped"
        labels = ", ".join(tags) or "no tags"
        print(f"     {name:<13} CPU {cpu:>4.0f}%  [{labels}]  -> {state}")


def main():
    with mock_aws():
        jobs = load_jobs()
        jobs.LOG.disabled = True  # keep the output to the summary below
        ids = create_instances()
        snapshot_demo(jobs, ids["web-busy"])
        s3_demo(jobs)
        idle_demo(jobs, ids)


if __name__ == "__main__":
    main()
