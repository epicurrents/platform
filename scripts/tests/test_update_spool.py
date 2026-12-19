"""Which archive a plain ``./update.sh`` applies, and from where (review finding S-H11, 3b-01 and 3b-14).

``update/`` is bind-mounted read-write into the web and celery containers, so a file found there may have been put
there by a compromised web tier. Before the fix a plain ``./update.sh`` applied the newest
``update/epicurrents*.tar.gz`` by modification time, unsigned on a deployment without a release key, and without
asking: a planted package's compose file and Dockerfile ran as root on the host. These tests are the review's
proof of concept, inverted:

- an archive found in ``update/`` is applied only when its signature verifies, whatever the flags;
- ``--allow-unsigned`` is honoured only for a file named outside ``update/``;
- several candidates, or one dated in the future, are refused rather than chosen among;
- at a terminal the picked file is shown and confirmed first.
"""

import os
import pty
import shutil
import subprocess
import time

from scripts.tests.conftest import run_script, stage_script, system_path
from scripts.tests.test_update import (
    REAL_RSYNC,
    _build_package,
    _deploy,
    _deploy_apart,
    _nothing_touched,
    _outside_spool,
    _progress,
    _run_apart,
    needs_rsync,
)


def _plant(tmp_path, *, version="99.0.0", files=None, future=False):
    """What a process with write access to ``update/`` can leave: one unsigned file, no sidecars."""
    shutil.rmtree(tmp_path / "pkg-tree", ignore_errors=True)
    planted = _build_package(
        tmp_path,
        name="epicurrents-planted",
        version=version,
        files=files or {"docker-compose.override.yml": "services: {web: {privileged: true}}\n"},
        manifest=False,
    )
    if future:
        later = time.time() + 3600
        os.utime(planted, (later, later))
    return planted


def _operator_package(tmp_path):
    """The operator's own release, signed with the key the deployment trusts."""
    shutil.rmtree(tmp_path / "pkg-tree", ignore_errors=True)
    return _build_package(tmp_path, name="epicurrents-0.2.0", version="0.2.0")


class TestAPlantedArchiveIsNeverApplied:
    def test_alone_in_the_spool_of_a_deployment_without_a_key(self, fakebin, tmp_path):
        # The PoC's first case: no release key, which was the packager's default.
        _deploy(fakebin, tmp_path, release_key=False)
        _plant(tmp_path)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "refused=signature" in _progress(result)
        assert "version=99.0.0" not in _progress(result)
        _nothing_touched(fakebin, tmp_path)
        assert not any(c.startswith("docker") and " up " in c for c in fakebin.calls())

    def test_the_operators_waiver_does_not_reach_the_spool(self, fakebin, tmp_path):
        # A closed site without a key that habitually passes --allow-unsigned must not get the planted file either.
        _deploy(fakebin, tmp_path, release_key=False)
        planted = _plant(tmp_path)
        fakebin.stub("rsync")
        for args in (["--allow-unsigned"], ["--archive", str(planted), "--allow-unsigned"]):
            result = run_script("update.sh", fakebin, cwd=tmp_path, args=args)
            assert result.returncode != 0, args
            assert "does not apply to an archive in ./update/" in result.stderr
            assert "refused=signature" in _progress(result)
            _nothing_touched(fakebin, tmp_path)

    def test_a_link_into_the_spool_is_the_spool(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, release_key=False)
        planted = _plant(tmp_path)
        (tmp_path / "looks-private").symlink_to(tmp_path / "update")
        fakebin.stub("rsync")
        result = run_script(
            "update.sh",
            fakebin,
            cwd=tmp_path,
            args=["--archive", str(tmp_path / "looks-private" / planted.name), "--allow-unsigned"],
        )
        assert result.returncode != 0
        assert "does not apply to an archive in ./update/" in result.stderr
        _nothing_touched(fakebin, tmp_path)

    def test_beside_the_operators_signed_package_nothing_is_chosen(self, fakebin, tmp_path):
        # The PoC's second case (3b-14): the planted file used to win the newest-by-mtime pick. Now two candidates
        # are a refusal that names both, and the operator applies theirs by name.
        _deploy(fakebin, tmp_path)
        operator = _operator_package(tmp_path)
        planted = _plant(tmp_path, future=True)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "holds 2 archives" in result.stderr
        assert operator.name in result.stderr and planted.name in result.stderr
        assert "sign of compromise" in result.stderr
        _nothing_touched(fakebin, tmp_path)

        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--archive", str(operator)])
        assert result.returncode == 0, result.stderr
        assert "version=0.2.0" in _progress(result)
        assert "signature=verified" in _progress(result)

    def test_a_signed_package_in_the_spool_still_applies(self, fakebin, tmp_path):
        # The routine the documentation describes keeps working for a deployment that signs.
        _deploy(fakebin, tmp_path)
        _operator_package(tmp_path)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert "signature=verified" in _progress(result)

    def test_a_file_dated_in_the_future_is_refused(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        archive = _operator_package(tmp_path)
        later = time.time() + 3600
        os.utime(archive, (later, later))
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "seconds in the future" in result.stderr
        _nothing_touched(fakebin, tmp_path)
        # A few seconds of clock skew between hosts is not a refusal.
        soon = time.time() + 30
        os.utime(archive, (soon, soon))
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr

    def test_a_hard_link_out_of_the_spool_is_still_the_spool(self, fakebin, tmp_path):
        # Re-review finding 1: a container links the planted file to a second name in update/, and the operator
        # moves the first name out. The file is outside update/ by path, yet its contents still change through the
        # name left behind, so the waiver needs a file with a single link.
        _deploy(fakebin, tmp_path, release_key=False)
        planted = _plant(tmp_path)
        os.link(planted, tmp_path / "update" / ".keep")
        private = tmp_path / "incoming"
        private.mkdir()
        moved = private / planted.name
        os.rename(planted, moved)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--archive", str(moved), "--allow-unsigned"])
        assert result.returncode != 0
        assert "exactly one name" in result.stderr
        assert "refused=signature" in _progress(result)
        _nothing_touched(fakebin, tmp_path)

    def test_the_refusal_says_copy_from_where_it_was_built(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, release_key=False)
        planted = _plant(tmp_path)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--archive", str(planted), "--allow-unsigned"])
        assert "Copy the package from where it was built" in result.stderr
        assert "Move the package" not in result.stderr

    def test_check_archive_agrees_with_the_update_about_the_spool(self, fakebin, tmp_path):
        # Re-review finding 2: a check must not pass a file the update refuses.
        _deploy(fakebin, tmp_path, release_key=False)
        planted = _plant(tmp_path)
        result = run_script(
            "update.sh", fakebin, cwd=tmp_path, args=["--check-archive", str(planted), "--allow-unsigned"]
        )
        assert result.returncode != 0
        assert "does not apply to an archive in ./update/" in result.stderr
        assert "Archive check passed" not in result.stdout

    def test_an_unsigned_package_named_outside_the_spool_applies_on_the_waiver(self, fakebin, tmp_path):
        # The closed site without a key: it builds with --unsigned and applies by name, from a private directory.
        _deploy(fakebin, tmp_path, release_key=False)
        archive = _outside_spool(tmp_path, _build_package(tmp_path, sign_key=None))
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--archive", str(archive)])
        assert result.returncode != 0
        assert "refused=signature" in _progress(result)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--archive", str(archive), "--allow-unsigned"])
        assert result.returncode == 0, result.stderr
        assert "signature=unsigned" in _progress(result)

    def test_check_archive_passes_the_waiver_outside_the_spool(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, release_key=False)
        archive = _outside_spool(tmp_path, _build_package(tmp_path, sign_key=None))
        result = run_script(
            "update.sh", fakebin, cwd=tmp_path, args=["--check-archive", str(archive), "--allow-unsigned"]
        )
        assert result.returncode == 0, result.stderr
        assert "Archive check passed" in result.stdout


#: The harness's docker stub drains stdin for ``exec``, which on a terminal never ends; an update pipes nothing in.
DOCKER_AT_A_TERMINAL = 'case "$*" in *" ps "*) echo running ;; esac'


def _run_at_a_terminal(fakebin, cwd, answer, *args):
    """Run update.sh with a pseudo-terminal on stdin, type ``answer``, and return (exit code, output)."""
    fakebin.stub("docker", body=DOCKER_AT_A_TERMINAL)
    staged = stage_script("update.sh", cwd)
    env = {
        "PATH": f"{fakebin.path}:{system_path(fakebin.path, fakebin.removed)}",
        "HOME": str(cwd),
        "USER": "testuser",
        "LC_ALL": "C",
    }
    controller, terminal = pty.openpty()
    try:
        os.write(controller, answer.encode())
        proc = subprocess.run(
            ["bash", str(staged), *args],
            check=False,
            cwd=cwd,
            env=env,
            stdin=terminal,
            capture_output=True,
            text=True,
            timeout=120,
        )
    finally:
        os.close(terminal)
        os.close(controller)
    return proc.returncode, proc.stdout + proc.stderr


class TestTheOperatorSeesWhatWasPicked:
    def test_no_at_the_prompt_applies_nothing(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        archive = _operator_package(tmp_path)
        fakebin.stub("rsync")
        code, output = _run_at_a_terminal(fakebin, tmp_path, "n\n")
        assert code != 0
        assert "Apply this archive?" in output
        assert str(archive.name) in output and "sha256" in output and "0.2.0 (installed: 0.1.0)" in output
        assert "signature  verified" in output
        assert "Not applied" in output
        _nothing_touched(fakebin, tmp_path)

    def test_yes_at_the_prompt_applies_it(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        _operator_package(tmp_path)
        fakebin.stub("rsync")
        code, output = _run_at_a_terminal(fakebin, tmp_path, "y\n")
        assert code == 0, output
        assert "Apply this archive?" in output
        assert "::done" in output

    def test_yes_flag_and_a_named_archive_are_not_asked(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        archive = _operator_package(tmp_path)
        fakebin.stub("rsync")
        code, output = _run_at_a_terminal(fakebin, tmp_path, "", "--yes")
        assert code == 0, output
        assert "Apply this archive?" not in output
        code, output = _run_at_a_terminal(fakebin, tmp_path, "", "--archive", str(archive))
        assert code == 0, output
        assert "Apply this archive?" not in output


@needs_rsync
class TestWithARealOverlay:
    def test_the_planted_compose_file_never_reaches_the_tree(self, fakebin, tmp_path):
        # V2's real-rsync run of 3b NV-1, inverted: the hostile compose file and update.sh stay out of the tree.
        root = _deploy_apart(fakebin, tmp_path, release_key=False)
        (root / "docker-compose.prod.yml").write_text("services: {}\n")
        hostile = "services:\n  web:\n    privileged: true\n    volumes: ['/:/host']\n"
        planted = _plant(
            tmp_path,
            files={"docker-compose.prod.yml": hostile, "update.sh": "#!/bin/sh\necho planted\n"},
        )
        (root / "update").mkdir(exist_ok=True)
        shutil.move(str(planted), root / "update" / planted.name)
        fakebin.stub("rsync", body=REAL_RSYNC)
        result = _run_apart(fakebin, tmp_path, root)
        assert result.returncode != 0
        assert (root / "docker-compose.prod.yml").read_text() == "services: {}\n"
        assert not (root / "update.sh").exists()
