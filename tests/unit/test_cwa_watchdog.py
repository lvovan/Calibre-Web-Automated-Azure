# Calibre-Web Automated – fork of Calibre-Web
# Copyright (C) 2024-2026 Calibre-Web Automated contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# See CONTRIBUTORS for full list of authors.

"""Tests for the web server watchdog (scripts/cwa_watchdog.sh), with curl and s6 stubbed."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "cwa_watchdog.sh"
GIT_BASH = r"C:\Program Files\Git\bin\bash.exe"
BASH = GIT_BASH if os.name == "nt" else shutil.which("bash")

pytestmark = pytest.mark.skipif(not BASH or not os.path.exists(BASH), reason="bash is not available")

# Shell functions replace the external commands. Each `sleep $INTERVAL` consumes one health result
# ("u" up, "d" down); the loop ends when they run out.
HARNESS = r"""
checks="$1"
i=-1
sleep() {
    if [ "$1" = 5 ]; then return 0; fi
    i=$((i + 1))
    [ "$i" -lt "${#checks}" ]
}
curl() { [ "${checks:$i:1}" = u ]; }
s6-svstat() { if [ "$2" = up ]; then echo true; else echo 4242; fi; }
s6-svc() { echo "s6-svc $1 $(basename "$2") after check $((i + 1))"; }
kill() { echo "kill $*"; }
source "$2"
"""


def run(checks):
    env = dict(os.environ, CWA_WATCHDOG_FAILURES="3", CWA_WATCHDOG_STARTUP_CHECKS="4")
    result = subprocess.run([BASH, "-c", HARNESS, "watchdog", checks, SCRIPT.as_posix()],
                            capture_output=True, text=True, env=env, timeout=60)
    assert "watching port" in result.stdout, result.stderr
    return [line for line in result.stdout.splitlines() if line.startswith(("kill", "s6-svc"))]


def test_unresponsive_server_is_dumped_then_killed():
    assert run("uddd") == ["kill -USR1 4242", "s6-svc -k svc-calibre-web-automated after check 4"]


def test_a_server_that_has_not_started_or_recovers_is_left_alone():
    assert run("d" * 10 + "uddudduu") == []


def test_a_restarted_server_gets_time_to_start_but_not_forever():
    restarts = [line.rsplit(" ", 1)[1] for line in run("u" + "d" * 10) if line.startswith("s6-svc")]
    assert restarts == ["4", "11"]
