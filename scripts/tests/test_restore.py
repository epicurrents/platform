"""Dry-run tests for scripts/restore.sh.

The file-restore step must extract through the borg-restore compose
service (read-write data-volume mounts) rather than the backup-side borg
service, whose volumes are mounted read-only — extracting through the
latter writes into the ephemeral container layer and the restored files
vanish with ``--rm``. These tests pin the invocation shape; real volume
behaviour is Tier 3 territory.
"""

import subprocess

import pytest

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

    def test_extracts_recordings_media_and_dicom_paths(self, fakebin, tmp_path):
        result = _run_restore(fakebin, tmp_path, replies="y\ny\n", args=["archive-2026-06-11"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("data/recordings data/media/uploads data/media/dicom")

    def test_borg_warning_exit_code_does_not_abort(self, fakebin, tmp_path):
        """borg exits 1 for warnings (e.g. DICOM path absent from an old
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


class TestRestoreRepository:
    """With a local and a remote repository, everything reads the one the archive was picked from."""

    @pytest.mark.parametrize(
        ("local", "repository"), [("true", "/backup"), ("false", "ssh://borg@backup.example/./epicurrents")]
    )
    def test_the_database_comes_from_the_repository_the_archive_is_in(self, fakebin, tmp_path, local, repository):
        (tmp_path / ".env").write_text(
            f"BACKUP_LOCAL_ENABLED={local}\nBORG_REMOTE_REPO=ssh://borg@backup.example/./epicurrents\n"
        )
        result = _run_restore(fakebin, tmp_path, replies="y\ny\n", args=["archive-2026-06-11"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call(f"borgmatic restore --repository {repository} --archive archive-2026-06-11")
        assert fakebin.has_call(f"borg extract {repository}::archive-2026-06-11")

    def test_an_archive_the_repository_lacks_stops_it_before_anything_changes(self, fakebin, tmp_path):
        fakebin.stub("docker", body='case "$*" in *"borg info"*) exit 2 ;; esac')
        result = _run_restore(fakebin, tmp_path, replies="y\ny\n", args=["mistyped"])
        assert result.returncode != 0 and "nothing was changed" in result.stderr
        assert not fakebin.has_call(" stop ") and not fakebin.has_call("DROP SCHEMA")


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
