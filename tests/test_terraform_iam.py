"""Checks on the IAM policy text: moto does not enforce permissions."""

import pathlib
import re

MAIN_TF = (pathlib.Path(__file__).resolve().parents[1] / "main.tf").read_text()


def test_create_snapshot_is_allowed_on_both_resources_it_needs():
    resources = re.findall(r'Action\s*=\s*\["ec2:CreateSnapshot"\]\s*Resource\s*=\s*"([^"]+)"', MAIN_TF)

    assert {arn.rsplit(":", 1)[1] for arn in resources} == {"volume/*", "snapshot/*"}


def test_snapshot_arns_have_no_account_id():
    arns = re.findall(r'"(arn:[^"]*:snapshot/[^"]*)"', MAIN_TF)

    assert arns
    assert all("::snapshot/" in arn for arn in arns)
