"""Tests for borgmatic/entrypoint.sh: a one-shot command runs as named, and no command starts the schedule.

The script is run for real with stub ``borg``, ``borgmatic``, ``python3`` and ``sleep`` first on the path. The dry-run
tests of the scripts stub the compose call itself, so they cannot see what the container does with its arguments.
"""

import os
import subprocess
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parents[1] / "entrypoint.sh"


@pytest.fixture
def run_entrypoint(tmp_path):
    """Run the entrypoint with *arguments*; returns the process and the calls the stubs logged."""
    log = tmp_path / "calls"
    log.write_text("")
    for name, body in {
        "borg": "echo archive-1",
        "borgmatic": 'exit "${STUB_STATUS:-0}"',
        "python3": "echo Remote backup enabled",
        # Ends the schedule after one round, which would otherwise not return.
        "sleep": 'kill "$PPID"',
    }.items():
        stub = tmp_path / name
        stub.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\n{body}\n')
        stub.chmod(0o755)

    def _run(*arguments, status=0):
        result = subprocess.run(
            ["/bin/sh", str(ENTRYPOINT), *arguments],
            check=False,
            env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "STUB_STATUS": str(status)},
            capture_output=True,
            text=True,
            timeout=20,
        )
        return result, [call for call in log.read_text().splitlines() if not call.startswith("python3")]

    return _run


def test_a_borgmatic_command_runs_once_on_the_runtime_config(run_entrypoint):
    result, calls = run_entrypoint("borgmatic", "restore", "--archive", "a-1")
    assert calls == ["borgmatic --config /run/borgmatic-active restore --archive a-1"]
    assert result.returncode == 0


def test_a_borg_commands_output_is_its_own(run_entrypoint):
    """scripts/restore.sh reads the archive names from it."""
    result, calls = run_entrypoint("borg", "list", "--short", "/backup")
    assert calls == ["borg list --short /backup"]
    assert result.stdout == "archive-1\n"


def test_a_failed_command_is_the_exit_status(run_entrypoint):
    result, _calls = run_entrypoint("borgmatic", "restore", status=3)
    assert result.returncode == 3


@pytest.mark.parametrize("arguments", [(), ("/init",)])
def test_the_service_runs_the_schedule(run_entrypoint, arguments):
    result, calls = run_entrypoint(*arguments)
    assert calls == ["borgmatic --config /run/borgmatic-active --stats", "sleep 86400"]
    assert ("Ignoring the arguments" in result.stderr) == bool(arguments)
