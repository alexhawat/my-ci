"""Drive the scheduled entry point without a Docker daemon or real credentials."""

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

SCRIPT = Path("scripts/runtime-smoke.sh").resolve()
TOKEN = "fixture-only-smoke-value"
CASES = ("smoke_parallel.py", "smoke_sysbox.py", "smoke.py", "smoke_artifacts.py")


def test_schedule_only():
    workflow = yaml.load(Path(".github/workflows/runtime-smoke.yml").read_text(), Loader=yaml.BaseLoader)
    assert list(workflow["on"]) == ["schedule"]
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["smoke"]
    assert "github.event_name == 'schedule'" in job["if"]
    assert "github.ref == 'refs/heads/main'" in job["if"]
    assert "github.event.repository.default_branch == 'main'" in job["if"]
    assert job["runs-on"] == "runtime-smoke-${{ github.run_id }}-${{ github.run_attempt }}"
    assert job["environment"] == "runtime-smoke"
    checkout, run = job["steps"]
    assert re.fullmatch(r"actions/checkout@[a-f0-9]{40}", checkout["uses"])
    assert checkout["with"] == {"persist-credentials": "false", "ref": "${{ github.sha }}"}
    assert run["env"] == {"SMOKE_TOKEN": "${{ secrets.RUNTIME_SMOKE_TOKEN }}"}
    assert run["run"] == "bash scripts/runtime-smoke.sh"


@pytest.fixture
def exercise(tmp_path):
    timeout = tmp_path / "timeout"
    timeout.write_text("""#!/bin/bash
[[ $1 == -k && $3 =~ ^[0-9]+[ms]$ ]] || exit 96
shift 3
exec "$@"
""")
    timeout.chmod(0o700)
    docker = tmp_path / "docker"
    docker.write_text("""#!/bin/bash
echo "$*" >> trace
[[ $LOCALCI_TAILSCALE_LOGIN == fixture@example.com ]] || exit 95
if [[ $MODE == busy && "$*" == "ps -aq" ]]; then echo existing; fi
if [[ $MODE == interrupt && "$*" == *--filter* && -e interrupted ]]; then echo fixture-id; fi
echo "private fixture output" >&2
[[ -z ${SMOKE_TOKEN+x} ]] || exit 99
if [[ "$*" == *LOCALCI_SMOKE_GH_AUTH=1* ]]; then
    read -r credential || exit 98
    echo "$credential"
    [[ $credential == fixture-only-smoke-value ]] || exit 97
fi
if [[ -n $FAIL && "$*" == *"$FAIL"* ]]; then
    if [[ $MODE == interrupt ]]; then touch interrupted; kill -TERM "$DRIVER"; fi
    exit 42
fi
""")
    docker.chmod(0o700)

    def invoke(fail="", mode="", token=TOKEN):
        result = subprocess.run(
            ["bash", "-c", 'export DRIVER=$$; exec bash "$1"', "test", str(SCRIPT)],
            cwd=tmp_path,
            env={
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "FAIL": fail,
                "MODE": mode,
                "SMOKE_TOKEN": token,
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
        output = result.stdout + result.stderr
        trace = (tmp_path / "trace").read_text() if (tmp_path / "trace").exists() else ""
        assert TOKEN not in trace + output
        assert "private fixture output" not in output
        assert not (tmp_path / "runtime").exists()
        return result.returncode, output, trace

    return invoke


def test_success(exercise):
    status, output, trace = exercise()
    assert status == 0, output
    assert "--profile build build worker worker-image jobs-image" in trace
    for case in CASES:
        (line,) = [line for line in trace.splitlines() if case in line]
        assert "worker" in line and "--no-deps" in line
        assert ("LOCALCI_SMOKE_GH_AUTH=1" in line) == (case in CASES[2:])
        assert f"PASS {case}" in output
    assert "down --volumes" in trace


@pytest.mark.parametrize(
    "fail",
    [
        "info",
        "compose version",
        "act localci-worker:1 --version",
        "--privileged",
        "--runtime=sysbox-runc",
        *CASES,
        "down --volumes",
    ],
)
def test_failed_gate(exercise, fail):
    status, output, trace = exercise(fail)
    assert status and "FAIL" in output
    assert fail in trace


def test_missing_secret(exercise):
    status, output, trace = exercise(token="")
    assert status and "FAIL" in output and not trace


def test_interrupted(exercise):
    status, output, trace = exercise("smoke.py", "interrupt")
    assert status and "FAIL" in output
    assert "down --volumes" in trace and "smoke_artifacts.py" not in trace

    assert "rm -fv fixture-id" in trace
    assert "network rm fixture-id" in trace


def test_busy_daemon_is_untouched(exercise):
    status, output, trace = exercise(mode="busy")
    assert status and "FAIL exclusive-daemon" in output
    assert "build" not in trace and "down" not in trace and "rm " not in trace
