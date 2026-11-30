"""The demo runs the three jobs and reports the behaviour the README describes."""

import pathlib
import subprocess
import sys
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_demo_shows_all_three_jobs_working():
    command = [sys.executable, str(ROOT / "scripts" / "demo.py")]
    output = subprocess.run(command, capture_output=True, text=True, check=True, timeout=90).stdout
    today = datetime.now(timezone.utc).date().isoformat()
    lines = [" ".join(line.split()) for line in output.splitlines()]

    assert "first run: created 1, deleted 2" in lines
    assert "second run: created 0, deleted 1" in lines
    assert f"kept: 2020-01-04, 2020-01-05, {today} (never fewer than the newest 3)" in lines
    assert "first run: copied 3" in lines
    assert "after changing one: copied 1, unchanged 2" in lines
    assert "observe only: 1 idle candidate, 0 stopped" in lines
    assert "batch-idle CPU 1% [AutoStop] -> stopped" in lines
    assert "web-busy CPU 60% [AutoStop] -> running" in lines
    assert "db-protected CPU 1% [AutoStop, DoNotStop] -> running" in lines
    assert "not-opted-in CPU 1% [no tags] -> running" in lines
