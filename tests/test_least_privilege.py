"""Checks on what the IAM roles, schedules and backup bucket in main.tf allow.

moto does not enforce IAM, so these tests read the configuration instead. Each one fails when
main.tf stops saying what the README says. If you widen a role on purpose, change the test and
the README together.
"""

from terraform_data import terraform

RESOURCES, _, LOCALS = terraform("main.tf")
_, VARIABLES, _ = terraform("variables.tf")
STATEMENTS = LOCALS["statements"]
JOBS = {"snapshots", "s3_backup", "idle_scan"}
EACH_JOB = "${local.jobs}"
# Read-only calls that IAM cannot limit to one resource.
READ_ONLY = {"ec2:DescribeVolumes", "ec2:DescribeSnapshots", "ec2:DescribeInstances", "cloudwatch:GetMetricStatistics"}


def squash(text):
    """Collapse runs of white space, so that column alignment in main.tf does not matter."""
    return " ".join(text.split())


def actions(job):
    return {action for statement in STATEMENTS[job] for action in statement["Action"]}


def shape(statement):
    """(actions, resource) of a statement. An ARN is shortened to its service and what comes after the last colon."""
    resource = statement["Resource"]
    return tuple(sorted(statement["Action"])), resource if resource == "*" else (resource.split(":")[2], resource.split(":")[-1])


def statement(job, action, resource_ending):
    found = [s for s in STATEMENTS[job] if action in s["Action"] and s["Resource"].endswith(resource_ending)]
    assert len(found) == 1, f"expected one {job} statement for {action} on ...{resource_ending}"
    return found[0]


def test_every_job_has_its_own_role_function_schedule_and_error_alarm():
    assert set(LOCALS["jobs"]) == set(STATEMENTS) == set(LOCALS["function_names"]) == set(LOCALS["schedule_expressions"]) == JOBS
    for kind, name in [
        ("aws_iam_role", "job"),
        ("aws_iam_role_policy", "job"),
        ("aws_iam_role_policy", "logging"),
        ("aws_lambda_function", "job"),
        ("aws_cloudwatch_event_rule", "job"),
        ("aws_cloudwatch_event_target", "job"),
        ("aws_lambda_permission", "eventbridge"),
        ("aws_cloudwatch_metric_alarm", "lambda_errors"),
        ("aws_cloudwatch_log_group", "job"),
    ]:
        assert RESOURCES[kind][name]["for_each"] == EACH_JOB, f"{kind}.{name} must be created once per job"

    assert RESOURCES["aws_lambda_function"]["job"]["role"] == "${aws_iam_role.job[each.key].arn}"
    assert "local.statements[each.key]" in RESOURCES["aws_iam_role_policy"]["job"]["policy"]
    assert RESOURCES["aws_iam_role_policy"]["job"]["role"] == "${aws_iam_role.job[each.key].id}"


def test_every_job_runs_on_a_schedule():
    rule = RESOURCES["aws_cloudwatch_event_rule"]["job"]
    target = RESOURCES["aws_cloudwatch_event_target"]["job"]
    permission = RESOURCES["aws_lambda_permission"]["eventbridge"]

    assert rule["schedule_expression"] == "${local.schedule_expressions[each.key]}"
    assert target["rule"] == "${aws_cloudwatch_event_rule.job[each.key].name}"
    assert target["arn"] == "${aws_lambda_function.job[each.key].arn}"
    assert permission["principal"] == "events.amazonaws.com"
    assert permission["source_arn"] == "${aws_cloudwatch_event_rule.job[each.key].arn}"
    for variable in ("snapshot_schedule", "s3_backup_schedule", "idle_scan_schedule"):
        assert VARIABLES[variable]["default"].startswith(("cron(", "rate(")), variable


def test_each_job_can_only_do_its_own_work():
    # Every statement of every job, in order. An extra statement or a changed resource fails here.
    assert [shape(s) for s in STATEMENTS["snapshots"]] == [
        (("ec2:DescribeSnapshots", "ec2:DescribeVolumes"), "*"),
        (("ec2:CreateSnapshot",), ("ec2", "volume/*")),
        (("ec2:CreateSnapshot",), ("ec2", "snapshot/*")),
        (("ec2:CreateTags",), ("ec2", "snapshot/*")),
        (("ec2:DeleteSnapshot",), ("ec2", "snapshot/*")),
    ]
    assert [shape(s) for s in STATEMENTS["s3_backup"]] == [
        (("s3:AbortMultipartUpload", "s3:PutObject", "s3:PutObjectTagging"), ("s3", "${var.backup_bucket_name}/*")),
        (("s3:ListBucket",), ("s3", "${var.backup_bucket_name}")),
    ]
    assert [shape(s) for s in STATEMENTS["idle_scan"]] == [
        (("ec2:DescribeInstances",), "*"),
        (("cloudwatch:GetMetricStatistics",), "*"),
        (("ec2:StopInstances",), ("ec2", "instance/*")),
    ]
    assert all(s["Effect"] == "Allow" for job in JOBS for s in STATEMENTS[job])


def test_the_roles_have_no_other_policy_and_the_small_policies_say_exactly_this():
    policies = RESOURCES["aws_iam_role_policy"]

    assert {kind for kind in RESOURCES if kind.startswith("aws_iam")} == {"aws_iam_role", "aws_iam_role_policy"}
    assert set(policies) == {"job", "logging", "source_bucket_list", "source_bucket_read"}
    assert set(RESOURCES["aws_iam_role"]["job"]) == {"for_each", "name", "assume_role_policy"}  # no managed or inline policy
    assert squash(RESOURCES["aws_iam_role"]["job"]["assume_role_policy"]) == (
        '${jsonencode({Version = "2012-10-17", Statement = [{Effect = "Allow", Action = "sts:AssumeRole", '
        'Principal = {Service = "lambda.amazonaws.com"}}]})}'
    )
    assert squash(policies["job"]["policy"]) == '${jsonencode({Version = "2012-10-17", Statement = local.statements[each.key]})}'
    assert squash(policies["logging"]["policy"]) == (
        '${jsonencode({Version = "2012-10-17", Statement = [{Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], '
        'Resource = "arn:${data.aws_partition.current.partition}:logs:${var.aws_region}:${data.aws_caller_identity.current.account_id}'
        ':log-group:/aws/lambda/${local.function_names[each.key]}:log-stream:*"}]})}'
    )
    assert squash(policies["source_bucket_list"]["policy"]) == (
        '${jsonencode({Version = "2012-10-17", Statement = [{Effect = "Allow", Action = ["s3:ListBucket"], '
        'Resource = "arn:${data.aws_partition.current.partition}:s3:::${each.key}", '
        'Condition = {StringLike = {"s3:prefix" = length(each.value) == 0 ? [""] : each.value}}}]})}'
    )
    assert squash(policies["source_bucket_read"]["policy"]) == (
        '${jsonencode({Version = "2012-10-17", Statement = [{Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectTagging"], '
        'Resource = [for prefix in (length(each.value) == 0 ? [""] : each.value) : '
        '"arn:${data.aws_partition.current.partition}:s3:::${each.key}/${prefix}*"]}]})}'
    )


def test_no_role_can_terminate_instances_or_delete_backups():
    everything = set().union(*(actions(job) for job in JOBS))

    assert not [action for action in everything if "*" in action]
    assert not [action for action in everything if action.startswith(("s3:Delete", "s3:Get"))]
    assert "ec2:TerminateInstances" not in everything
    assert "ec2:DeleteSnapshot" not in actions("idle_scan") | actions("s3_backup")
    assert "ec2:StopInstances" not in actions("snapshots") | actions("s3_backup")


def test_a_wildcard_resource_is_used_only_for_read_only_calls():
    wildcard = {action for job in JOBS for s in STATEMENTS[job] if s["Resource"] == "*" for action in s["Action"]}

    assert wildcard == READ_ONLY


def test_snapshots_are_taken_only_of_volumes_tagged_backup():
    create = statement("snapshots", "ec2:CreateSnapshot", ":volume/*")

    assert create["Condition"] == {"StringEquals": {"ec2:ResourceTag/Backup": "true"}}
    assert "${data.aws_caller_identity.current.account_id}" in create["Resource"]


def test_a_snapshot_can_be_created_or_deleted_only_with_this_projects_tag():
    managed = {"StringEquals": {"aws:RequestTag/ManagedBy": "${var.project_name}"}}

    assert statement("snapshots", "ec2:CreateSnapshot", "::snapshot/*")["Condition"] == managed
    assert statement("snapshots", "ec2:DeleteSnapshot", "::snapshot/*")["Condition"] == {
        "StringEquals": {"ec2:ResourceTag/ManagedBy": "${var.project_name}"}
    }
    assert statement("snapshots", "ec2:CreateTags", "::snapshot/*")["Condition"] == {
        "StringEquals": {"ec2:CreateAction": "CreateSnapshot", **managed["StringEquals"]}
    }


def test_instances_are_stopped_only_when_opted_in_and_not_protected():
    stop = statement("idle_scan", "ec2:StopInstances", ":instance/*")

    assert "${data.aws_caller_identity.current.account_id}" in stop["Resource"]
    assert stop["Condition"] == {
        "StringEquals": {"ec2:ResourceTag/AutoStop": "true"},
        "StringNotEqualsIfExists": {"ec2:ResourceTag/DoNotStop": "true"},
        "StringNotLikeIfExists": {"ec2:ResourceTag/aws:autoscaling:groupName": "*"},
    }


def test_the_s3_job_writes_only_to_the_backup_bucket_and_reads_only_allowlisted_prefixes():
    write = statement("s3_backup", "s3:PutObject", "/*")
    reads = RESOURCES["aws_iam_role_policy"]["source_bucket_read"]
    lists = RESOURCES["aws_iam_role_policy"]["source_bucket_list"]

    assert write["Resource"].endswith(":s3:::${var.backup_bucket_name}/*")
    assert "s3:prefix" in str(statement("s3_backup", "s3:ListBucket", "${var.backup_bucket_name}")["Condition"])
    for policy in (reads, lists):
        assert policy["for_each"] == "${var.source_bucket_prefixes}"
        assert policy["role"] == '${aws_iam_role.job["s3_backup"].id}'
    assert 'Action = ["s3:GetObject", "s3:GetObjectTagging"]' in squash(reads["policy"])
    assert "${each.key}/${prefix}*" in reads["policy"]
    assert 'Action = ["s3:ListBucket"]' in squash(lists["policy"]) and "s3:prefix" in lists["policy"]


def test_each_role_can_write_only_its_own_log_group():
    policy = RESOURCES["aws_iam_role_policy"]["logging"]["policy"]

    assert 'Action = ["logs:CreateLogStream", "logs:PutLogEvents"]' in squash(policy)
    assert "log-group:/aws/lambda/${local.function_names[each.key]}:log-stream:*" in policy


def test_idle_stopping_is_off_by_default_and_capped():
    assert VARIABLES["enable_idle_stopping"]["default"] is False
    assert 1 <= VARIABLES["max_instances_to_stop_per_run"]["default"] <= 10
    environment = LOCALS["jobs"]["idle_scan"]["environment"]
    assert environment["ENABLE_IDLE_STOPPING"] == "${tostring(var.enable_idle_stopping)}"
    assert environment["MAX_INSTANCES_TO_STOP_PER_RUN"] == "${tostring(var.max_instances_to_stop_per_run)}"


def test_expiry_always_keeps_the_newest_snapshots():
    variable = VARIABLES["min_snapshots_per_volume"]

    assert variable["default"] == 3
    assert "var.min_snapshots_per_volume >= 1" in variable["validation"][0]["condition"]
    assert LOCALS["jobs"]["snapshots"]["environment"]["MIN_SNAPSHOTS_PER_VOLUME"] == "${tostring(var.min_snapshots_per_volume)}"


def test_the_backup_bucket_is_private_encrypted_versioned_and_kept_on_destroy():
    def only(kind):
        (body,) = RESOURCES[kind].values()
        return body

    assert RESOURCES["aws_s3_bucket"]["backups"]["force_destroy"] is False
    assert {key: only("aws_s3_bucket_public_access_block")[key] for key in (
        "block_public_acls", "block_public_policy", "ignore_public_acls", "restrict_public_buckets")
    } == dict.fromkeys(("block_public_acls", "block_public_policy", "ignore_public_acls", "restrict_public_buckets"), True)
    assert only("aws_s3_bucket_ownership_controls")["rule"][0]["object_ownership"] == "BucketOwnerEnforced"
    encryption = only("aws_s3_bucket_server_side_encryption_configuration")["rule"][0]
    assert encryption["apply_server_side_encryption_by_default"][0]["sse_algorithm"] == "AES256"
    assert only("aws_s3_bucket_versioning")["versioning_configuration"][0]["status"] == "Enabled"
    assert squash(only("aws_s3_bucket_policy")["policy"]) == (
        '${jsonencode({Version = "2012-10-17", Statement = [{Sid = "DenyInsecureTransport", Effect = "Deny", Principal = "*", '
        'Action = "s3:*", Resource = [aws_s3_bucket.backups.arn, "${aws_s3_bucket.backups.arn}/*"], '
        'Condition = {Bool = {"aws:SecureTransport" = "false"}}}]})}'
    )
    for kind in (
        "aws_s3_bucket_public_access_block",
        "aws_s3_bucket_ownership_controls",
        "aws_s3_bucket_server_side_encryption_configuration",
        "aws_s3_bucket_versioning",
        "aws_s3_bucket_lifecycle_configuration",
        "aws_s3_bucket_policy",
    ):
        assert only(kind)["bucket"] == "${aws_s3_bucket.backups.id}", f"{kind} must protect the backup bucket"


def test_current_copies_never_expire_but_old_versions_do():
    (rule,) = RESOURCES["aws_s3_bucket_lifecycle_configuration"]["backups"]["rule"]

    assert rule["status"] == "Enabled"
    assert rule["filter"] == [{}], "the rule must cover every object, not a prefix"
    assert "expiration" not in rule
    assert rule["noncurrent_version_expiration"][0]["noncurrent_days"] == "${var.object_retention_days}"
    assert rule["abort_incomplete_multipart_upload"][0]["days_after_initiation"] == 7


def test_a_failed_idle_scan_is_not_retried_past_the_stop_cap():
    config = RESOURCES["aws_lambda_function_event_invoke_config"]["idle_scan"]

    assert config["function_name"] == '${aws_lambda_function.job["idle_scan"].function_name}'
    assert config["maximum_retry_attempts"] == 0
