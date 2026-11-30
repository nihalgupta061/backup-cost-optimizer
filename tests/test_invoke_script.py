"""scripts/invoke.sh against a stand-in for the AWS CLI."""

import os
import pathlib
import subprocess

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "invoke.sh"
FAKE_AWS = """#!/usr/bin/env bash
echo "$@" >> "$CALLS"
printf '{"ok": true}' > "${@: -1}"
echo "$FUNCTION_ERROR"
"""


@pytest.fixture
def invoke(tmp_path):
    fake = tmp_path / "aws"
    fake.write_text(FAKE_AWS)
    fake.chmod(0o755)
    calls = tmp_path / "calls"

    def run(*arguments, function_error="None"):
        environment = {
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "CALLS": str(calls),
            "FUNCTION_ERROR": function_error,
        }
        completed = subprocess.run(["bash", str(SCRIPT), *arguments], env=environment, capture_output=True, text=True)
        return completed, calls.read_text() if calls.exists() else ""

    return run


def test_invokes_the_named_function(invoke):
    completed, calls = invoke("s3-backup", "demo")

    assert completed.returncode == 0
    assert "--function-name demo-s3-backup" in calls


def test_function_error_fails_the_script(invoke):
    completed, _ = invoke("snapshots", function_error="Unhandled")

    assert completed.returncode == 1


def test_unknown_job_is_rejected_without_calling_aws(invoke):
    completed, calls = invoke("delete-everything")

    assert completed.returncode == 64
    assert calls == ""
