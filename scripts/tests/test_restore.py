"""Dry-run tests for scripts/restore.sh.

The file-restore step must extract through the borg-restore compose
service (read-write data-volume mounts) rather than the backup-side borg
service, whose volumes are mounted read-only — extracting through the
latter writes into the ephemeral container layer and the restored files
vanish with ``--rm``. These tests pin the invocation shape; real volume
behaviour is Tier 3 territory.
"""

import subprocess

from scripts.tests.conftest import stage_script

RESTORE = "restore.sh"


def _run_restore(fakebin, tmp_path, *, replies: str, args=None):
    """Stage and run restore.sh, feeding ``replies`` to its prompts."""
    staged = stage_script(RESTORE, tmp_path)
    env = {
        "PATH": f"{fakebin.path}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "USER": "testuser",
        "LC_ALL": "C",
    }
    return subprocess.run(
        ["bash", str(staged), *(args or [])],
        check=False,
        cwd=tmp_path,
        env=env,
        input=replies,
        capture_output=True,
        text=True,
    )


class TestRestoreFileExtraction:
    def test_extracts_through_borg_restore_service(self, fakebin, tmp_path):
        """File restore must run in borg-restore (rw mounts), not borg (ro)."""
        result = _run_restore(fakebin, tmp_path, replies="y\ny\n", args=["archive-2026-06-11"])
        assert result.returncode == 0, result.stderr
        extract_calls = [c for c in fakebin.calls() if "borg extract" in c]
        assert extract_calls, "borg extract was never invoked"
        assert all("borg-restore" in c for c in extract_calls)

    def test_extracts_recordings_and_media_paths(self, fakebin, tmp_path):
        result = _run_restore(fakebin, tmp_path, replies="y\ny\n", args=["archive-2026-06-11"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("data/recordings data/media/uploads")

    def test_borg_warning_exit_code_does_not_abort(self, fakebin, tmp_path):
        """borg exits 1 for warnings (e.g. media path absent from an old
        archive); the restore must continue to the migrate step."""
        fakebin.stub(
            "docker",
            body=r"""
case "$*" in
    *"borg extract"*) exit 1 ;;
esac
""",
        )
        result = _run_restore(fakebin, tmp_path, replies="y\ny\n", args=["archive-2026-06-11"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("manage.py migrate")

    def test_borg_error_exit_code_aborts(self, fakebin, tmp_path):
        fakebin.stub(
            "docker",
            body=r"""
case "$*" in
    *"borg extract"*) exit 2 ;;
esac
""",
        )
        result = _run_restore(fakebin, tmp_path, replies="y\ny\n", args=["archive-2026-06-11"])
        assert result.returncode != 0
        assert not fakebin.has_call("manage.py migrate")

    def test_declining_file_restore_skips_extraction(self, fakebin, tmp_path):
        result = _run_restore(fakebin, tmp_path, replies="y\nn\n", args=["archive-2026-06-11"])
        assert result.returncode == 0, result.stderr
        assert not fakebin.has_call("borg extract")
        assert fakebin.has_call("manage.py migrate")


class TestRestoreSequencing:
    def test_migrate_runs_after_db_restore_before_app_start(self, fakebin, tmp_path):
        result = _run_restore(fakebin, tmp_path, replies="y\nn\n", args=["archive-2026-06-11"])
        assert result.returncode == 0, result.stderr
        calls = fakebin.calls()
        restore_idx = next(i for i, c in enumerate(calls) if "borgmatic restore" in c)
        migrate_idx = next(i for i, c in enumerate(calls) if "manage.py migrate" in c)
        start_idx = next(i for i, c in enumerate(calls) if " start web celery celery-beat" in c)
        assert restore_idx < migrate_idx < start_idx

    def test_closures_are_applied_again_before_the_application_starts(self, fakebin, tmp_path):
        """Whoever was locked out since the backup must not find the restored platform open to them."""
        result = _run_restore(fakebin, tmp_path, replies="y\ny\n", args=["archive-2026-06-11"])
        assert result.returncode == 0, result.stderr
        calls = fakebin.calls()
        extract_idx = next(i for i, c in enumerate(calls) if "data/recordings" in c)
        migrate_idx = next(i for i, c in enumerate(calls) if "manage.py migrate" in c)
        replay_idx = next(i for i, c in enumerate(calls) if "manage.py reapply_closures" in c)
        start_idx = next(i for i, c in enumerate(calls) if " start web celery celery-beat" in c)
        assert extract_idx < migrate_idx < replay_idx < start_idx

    def test_a_failed_replay_leaves_the_application_stopped(self, fakebin, tmp_path):
        fakebin.stub("docker", body='case "$*" in *reapply_closures*) exit 1 ;; esac')
        result = _run_restore(fakebin, tmp_path, replies="y\nn\n", args=["archive-2026-06-11"])
        assert result.returncode != 0
        assert "stays stopped" in result.stderr
        assert not fakebin.has_call(" start web")

    def test_a_replacement_host_takes_the_records_from_the_newest_archive(self, fakebin, tmp_path):
        fakebin.stub(
            "docker",
            body=r"""
case "$*" in
    *"borg list --short --last 1"*) echo "epicurrents-newest" ;;
    *"epicurrents-newest data/update/closures.jsonl"*) echo '{"line": 1}' ;;
    *"data/update/erasures.jsonl"*) exit 1 ;;
esac
""",
        )
        result = _run_restore(fakebin, tmp_path, replies="y\nn\n", args=["archive-2026-06-11"])
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "update" / "closures.jsonl").read_text() == '{"line": 1}\n'
        assert sorted(path.name for path in (tmp_path / "update").iterdir()) == ["closures.jsonl"]

    def test_records_on_this_host_are_never_replaced(self, fakebin, tmp_path):
        (tmp_path / "update").mkdir()
        for name in ("erasures.jsonl", "closures.jsonl"):
            (tmp_path / "update" / name).write_text("here\n")
        result = _run_restore(fakebin, tmp_path, replies="y\nn\n", args=["archive-2026-06-11"])
        assert result.returncode == 0, result.stderr
        assert not fakebin.has_call("data/update/")
        assert (tmp_path / "update" / "closures.jsonl").read_text() == "here\n"

    def test_the_schema_is_cleared_before_the_db_restore(self, fakebin, tmp_path):
        # pg_restore --clean drops only what the dump holds, so a table a later
        # migration created would survive and fail the migrate that follows.
        result = _run_restore(fakebin, tmp_path, replies="y\nn\n", args=["archive-2026-06-11"])
        assert result.returncode == 0, result.stderr
        calls = fakebin.calls()
        drop_idx = next(i for i, c in enumerate(calls) if "DROP SCHEMA IF EXISTS public CASCADE" in c)
        restore_idx = next(i for i, c in enumerate(calls) if "borgmatic restore" in c)
        stop_idx = next(i for i, c in enumerate(calls) if " stop web celery celery-beat" in c)
        assert stop_idx < drop_idx < restore_idx

    def test_a_failed_schema_clear_restores_nothing(self, fakebin, tmp_path):
        fakebin.stub("docker", body='case "$*" in *"DROP SCHEMA"*) exit 1 ;; esac')
        result = _run_restore(fakebin, tmp_path, replies="y\nn\n", args=["archive-2026-06-11"])
        assert result.returncode != 0
        assert not fakebin.has_call("borgmatic restore")


class TestRestoreComposeFiles:
    """The restore and its migrate run through the deployment's own compose files (review finding B-05)."""

    def test_a_deployment_is_restored_through_the_production_overlay(self, fakebin, tmp_path):
        result = _run_restore(fakebin, tmp_path, replies="y\nn\n", args=["archive-2026-06-11"])
        assert result.returncode == 0, result.stderr
        compose = f"docker compose -f {tmp_path}/docker-compose.yml -f {tmp_path}/docker-compose.prod.yml"
        migrate = f"{compose} run --rm --no-deps -v {tmp_path}:/code --entrypoint python web manage.py migrate"
        assert fakebin.has_call(migrate)
        assert fakebin.has_call(f"{compose} run --rm borg borgmatic restore")

    def test_a_development_stack_uses_the_base_file(self, fakebin, tmp_path):
        (tmp_path / ".env").write_text("DJANGO_MODE=development\n")
        result = _run_restore(fakebin, tmp_path, replies="y\nn\n", args=["archive-2026-06-11"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call(f"docker compose -f {tmp_path}/docker-compose.yml run --rm --no-deps")
        assert not fakebin.has_call("docker-compose.prod.yml")
