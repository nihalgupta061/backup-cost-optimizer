"""Behaviour of the scheduled jobs against moto's in-memory AWS."""

import importlib.util
import json
import pathlib
import time
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

ROOT = pathlib.Path(__file__).resolve().parents[1]
NOW = datetime.now(timezone.utc)


@pytest.fixture
def job(monkeypatch):
    environment = {
        "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "BACKUP_BUCKET": "backups",
        "SOURCE_BUCKET_PREFIXES": json.dumps({"source": ["exports/"]}),
    }
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    with mock_aws():
        spec = importlib.util.spec_from_file_location("lambda_function", ROOT / "lambda" / "lambda_function.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module


def failing(method, when, code):
    """Wrap an AWS client method so that calls matching `when` raise an AWS error."""

    def call(*args, **kwargs):
        if when(args, kwargs):
            raise ClientError({"Error": {"Code": code, "Message": "simulated"}}, method.__name__)
        return method(*args, **kwargs)

    return call


# S3 backup


def seed(count, body=b"data"):
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket="source")
    s3.create_bucket(Bucket="backups")
    for number in range(count):
        s3.put_object(Bucket="source", Key=f"exports/{number}.txt", Body=body)
    time.sleep(1.1)  # S3 timestamps have one-second resolution.
    return s3


def backed_up(s3):
    """Source keys that have a copy in the backup bucket."""
    contents = s3.list_objects_v2(Bucket="backups").get("Contents", [])
    return {"exports/" + item["Key"].rsplit("/", 1)[1] for item in contents}


def test_capped_runs_make_progress_until_everything_is_backed_up(job, monkeypatch):
    s3 = seed(8)
    monkeypatch.setenv("MAX_OBJECTS_PER_RUN", "5")

    with pytest.raises(RuntimeError):
        job.run_s3_backup_job()
    second = job.run_s3_backup_job()

    assert second["objects_copied"] == 3
    assert len(backed_up(s3)) == 8


def test_only_new_or_changed_objects_are_copied(job):
    s3 = seed(2)
    assert job.run_s3_backup_job()["objects_copied"] == 2
    assert job.run_s3_backup_job()["objects_copied"] == 0

    time.sleep(1.1)
    s3.put_object(Bucket="source", Key="exports/1.txt", Body=b"changed")

    assert job.run_s3_backup_job()["objects_copied"] == 1
    copy = s3.get_object(Bucket="backups", Key="scheduled-backups/source/exports/1.txt")
    assert copy["Body"].read() == b"changed"


def test_one_failing_object_does_not_stop_the_others(job, monkeypatch):
    s3 = seed(3)

    def first_object(args, kwargs):
        source = kwargs.get("CopySource") or args[0]
        return source["Key"] == "exports/0.txt"

    for name in ("copy", "copy_object"):
        monkeypatch.setattr(job.s3, name, failing(getattr(job.s3, name), first_object, "AccessDenied"))

    with pytest.raises(RuntimeError):
        job.run_s3_backup_job()

    assert backed_up(s3) == {"exports/1.txt", "exports/2.txt"}


def test_multipart_sized_objects_are_copied(job):
    body = b"x" * (9 * 1024 * 1024)
    s3 = seed(1, body)

    assert job.run_s3_backup_job()["objects_copied"] == 1
    contents = s3.list_objects_v2(Bucket="backups")["Contents"]
    assert [item["Size"] for item in contents] == [len(body)]


# EBS snapshots


def tagged_volume():
    ec2 = boto3.client("ec2")
    image = ec2.describe_images()["Images"][0]["ImageId"]
    instance = ec2.run_instances(ImageId=image, MinCount=1, MaxCount=1)["Instances"][0]["InstanceId"]
    volumes = ec2.describe_volumes(Filters=[{"Name": "attachment.instance-id", "Values": [instance]}])
    volume = volumes["Volumes"][0]["VolumeId"]
    ec2.create_tags(Resources=[volume], Tags=[{"Key": "Backup", "Value": "true"}])
    return volume


def managed_snapshots(job):
    return list(job.iter_snapshots())


def backup_dates(job):
    return sorted(
        tag["Value"] for snapshot in managed_snapshots(job) for tag in snapshot["Tags"] if tag["Key"] == "BackupDate"
    )


@pytest.fixture
def dated_snapshots(job, monkeypatch):
    """moto stamps every snapshot with the real time; date each one by the run that made it."""
    listed = job.iter_snapshots

    def dated():
        for snapshot in listed():
            day = next(tag["Value"] for tag in snapshot["Tags"] if tag["Key"] == "BackupDate")
            yield {**snapshot, "StartTime": datetime.fromisoformat(day).replace(tzinfo=timezone.utc)}

    monkeypatch.setattr(job, "iter_snapshots", dated)


def test_second_run_on_the_same_day_creates_nothing(job):
    tagged_volume()

    assert job.run_snapshot_job(NOW)["snapshots_created"] == 1
    assert job.run_snapshot_job(NOW)["snapshots_created"] == 0


def test_newest_snapshots_survive_expiry(job, dated_snapshots):
    volume = tagged_volume()
    days = [NOW - timedelta(days=age) for age in (45, 44, 43, 42, 41)]
    for day in days:
        job.run_snapshot_job(day)
    # The volume stops being backed up, so nothing newer will replace these.
    boto3.client("ec2").delete_tags(Resources=[volume], Tags=[{"Key": "Backup"}])

    job.run_snapshot_job(NOW)

    assert backup_dates(job) == [day.date().isoformat() for day in days[-3:]]


def test_failed_deletion_fails_the_job(job, dated_snapshots, monkeypatch):
    tagged_volume()
    monkeypatch.setenv("MIN_SNAPSHOTS_PER_VOLUME", "1")
    for age in (40, 39):
        job.run_snapshot_job(NOW - timedelta(days=age))
    denied = failing(job.ec2.delete_snapshot, lambda args, kwargs: True, "UnauthorizedOperation")
    monkeypatch.setattr(job.ec2, "delete_snapshot", denied)

    with pytest.raises(RuntimeError):
        job.run_snapshot_job(NOW)


def test_snapshot_used_by_an_image_is_kept_without_failing(job, dated_snapshots, monkeypatch):
    tagged_volume()
    monkeypatch.setenv("MIN_SNAPSHOTS_PER_VOLUME", "1")
    for age in (40, 39):
        job.run_snapshot_job(NOW - timedelta(days=age))
    in_use = failing(job.ec2.delete_snapshot, lambda args, kwargs: True, "InvalidSnapshot.InUse")
    monkeypatch.setattr(job.ec2, "delete_snapshot", in_use)

    result = job.run_snapshot_job(NOW)

    assert result["snapshots_deleted"] == 0
    assert len(managed_snapshots(job)) == 3


def test_one_failing_volume_does_not_stop_the_others(job, monkeypatch):
    tagged_volume()
    tagged_volume()
    calls = []

    def first_call(args, kwargs):
        calls.append(kwargs["VolumeId"])
        return len(calls) == 1

    monkeypatch.setattr(job.ec2, "create_snapshot", failing(job.ec2.create_snapshot, first_call, "SnapshotCreationPerVolumeRateExceeded"))

    with pytest.raises(RuntimeError):
        job.run_snapshot_job(NOW)

    assert len(managed_snapshots(job)) == 1


# Idle instances


def test_idle_instances_are_stopped_only_when_enabled(job, monkeypatch):
    ec2 = boto3.client("ec2")
    image = ec2.describe_images()["Images"][0]["ImageId"]
    instance = ec2.run_instances(ImageId=image, MinCount=1, MaxCount=1)["Instances"][0]["InstanceId"]
    ec2.create_tags(Resources=[instance], Tags=[{"Key": "AutoStop", "Value": "true"}])
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    boto3.client("cloudwatch").put_metric_data(
        Namespace="AWS/EC2",
        MetricData=[
            {
                "MetricName": "CPUUtilization",
                "Dimensions": [{"Name": "InstanceId", "Value": instance}],
                "Timestamp": later - timedelta(minutes=5 * sample),
                "Value": 1.0,
            }
            for sample in range(1, 13)
        ],
    )

    observed = job.run_idle_scan_job(later)
    assert (observed["idle_candidates"], observed["instances_stopped"]) == (1, 0)

    monkeypatch.setenv("ENABLE_IDLE_STOPPING", "true")
    assert job.run_idle_scan_job(later)["instances_stopped"] == 1


def test_a_snapshot_that_errored_today_is_taken_again(job, monkeypatch):
    ec2 = boto3.client("ec2")
    volume = ec2.create_volume(Size=8, AvailabilityZone="us-east-1a")["VolumeId"]
    broken = {
        "SnapshotId": "snap-broken",
        "VolumeId": volume,
        "State": "error",
        "StartTime": NOW,
        "Tags": [{"Key": "SourceVolumeId", "Value": volume}, {"Key": "BackupDate", "Value": NOW.date().isoformat()}],
    }
    instance = ec2.run_instances(ImageId=ec2.describe_images()["Images"][0]["ImageId"], MinCount=1, MaxCount=1)
    ec2.attach_volume(VolumeId=volume, InstanceId=instance["Instances"][0]["InstanceId"], Device="/dev/sdf")
    ec2.create_tags(Resources=[volume], Tags=[{"Key": "Backup", "Value": "true"}])
    monkeypatch.setattr(job, "iter_snapshots", lambda: iter([broken]))

    assert job.run_snapshot_job(NOW)["snapshots_created"] == 1


def idle_instances(count):
    """Running AutoStop instances with an hour of 1% CPU, seen an hour after launch."""
    ec2 = boto3.client("ec2")
    reservation = ec2.run_instances(
        ImageId=ec2.describe_images()["Images"][0]["ImageId"],
        MinCount=count,
        MaxCount=count,
        TagSpecifications=[{"ResourceType": "instance", "Tags": [{"Key": "AutoStop", "Value": "true"}]}],
    )
    ids = [instance["InstanceId"] for instance in reservation["Instances"]]
    later = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(hours=2)
    for instance_id in ids:
        boto3.client("cloudwatch").put_metric_data(
            Namespace="AWS/EC2",
            MetricData=[
                {
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": instance_id}],
                    "Timestamp": later - timedelta(minutes=minutes),
                    "Value": 1.0,
                }
                for minutes in range(3, 60, 5)
            ],
        )
    return ec2, ids, later


def state_of(ec2, instance_id):
    found = ec2.describe_instances(InstanceIds=[instance_id])
    return found["Reservations"][0]["Instances"][0]["State"]["Name"]


@pytest.mark.parametrize("code", ["OperationNotPermitted", "UnsupportedOperation", "InternalError"])
def test_one_instance_that_will_not_stop_does_not_save_the_others(job, monkeypatch, code):
    ec2, (stubborn, other), later = idle_instances(2)
    monkeypatch.setenv("ENABLE_IDLE_STOPPING", "true")
    refuses = failing(job.ec2.stop_instances, lambda _, kwargs: stubborn in kwargs["InstanceIds"], code)
    monkeypatch.setattr(job.ec2, "stop_instances", refuses)

    if code == "InternalError":
        # Unexpected errors still fail the run, so that the alarm fires.
        with pytest.raises(RuntimeError):
            job.run_idle_scan_job(later)
    else:
        # Stop protection and one-time Spot instances are expected refusals.
        assert job.run_idle_scan_job(later)["instances_stopped"] == 1

    assert state_of(ec2, stubborn) == "running"
    assert state_of(ec2, other) != "running"


def test_refused_stops_do_not_use_up_the_per_run_allowance(job, monkeypatch):
    ec2, (stubborn, other), later = idle_instances(2)
    monkeypatch.setenv("ENABLE_IDLE_STOPPING", "true")
    monkeypatch.setenv("MAX_INSTANCES_TO_STOP_PER_RUN", "1")
    refuses = failing(job.ec2.stop_instances, lambda _, kwargs: stubborn in kwargs["InstanceIds"], "OperationNotPermitted")
    monkeypatch.setattr(job.ec2, "stop_instances", refuses)

    assert job.run_idle_scan_job(later)["instances_stopped"] == 1
    assert state_of(ec2, other) != "running"


def test_one_run_never_stops_more_than_the_limit(job, monkeypatch):
    ec2, ids, later = idle_instances(3)
    monkeypatch.setenv("ENABLE_IDLE_STOPPING", "true")
    monkeypatch.setenv("MAX_INSTANCES_TO_STOP_PER_RUN", "2")

    result = job.run_idle_scan_job(later)

    assert (result["idle_candidates"], result["instances_stopped"]) == (3, 2)
    assert [state_of(ec2, instance_id) for instance_id in ids].count("running") == 1


# Restore: the two paths in the README


def test_a_deleted_source_object_can_be_copied_back_from_the_backup(job):
    s3 = seed(1, body=b"original")
    job.run_s3_backup_job()
    s3.delete_object(Bucket="source", Key="exports/0.txt")

    backup = {"Bucket": "backups", "Key": "scheduled-backups/source/exports/0.txt"}
    s3.copy_object(Bucket="source", Key="exports/0.txt", CopySource=backup)

    assert s3.get_object(Bucket="source", Key="exports/0.txt")["Body"].read() == b"original"


def test_a_volume_can_be_rebuilt_from_the_snapshot_found_by_its_source_volume(job):
    volume = tagged_volume()
    job.run_snapshot_job(NOW)
    ec2 = boto3.client("ec2")

    found = ec2.describe_snapshots(OwnerIds=["self"], Filters=[{"Name": "tag:SourceVolumeId", "Values": [volume]}])
    (snapshot,) = found["Snapshots"]
    restored = ec2.create_volume(SnapshotId=snapshot["SnapshotId"], AvailabilityZone="us-east-1a")

    assert restored["SnapshotId"] == snapshot["SnapshotId"]
