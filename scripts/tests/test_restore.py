"""Dry-run tests for scripts/restore.sh.

The file-restore step must extract through the borg-restore compose
service (read-write data-volume mounts) rather than the backup-side borg
service, whose volumes are mounted read-only — extracting through the
latter writes into the ephemeral container layer and the restored files
vanish with ``--rm``. These tests pin the invocation shape; real volume
behaviour is Tier 3 territory.
"""

import shutil
import subprocess

import pytest

from scripts.tests.conftest import SCRIPTS_DIR, stage_script, web_container_stub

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
        extract_calls = [c for c in fakebin.calls() if "data/recordings" in c]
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
        assert not fakebin.has_call("data/recordings")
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
        fakebin.stub("docker", body='case "$*" in *"reapply_closures --end-sessions") exit 3 ;; esac')
        result = _run_restore(fakebin, tmp_path, replies="y\nn\nn\n", args=["archive-2026-06-11"])
        assert result.returncode != 0
        assert "stays stopped" in result.stderr
        assert not fakebin.has_call(" start web")

    def test_the_operator_can_start_after_a_failed_replay(self, fakebin, tmp_path):
        """One row that cannot be deleted must not keep the platform down for good."""
        fakebin.stub("docker", body='case "$*" in *"reapply_closures --end-sessions") exit 3 ;; esac')
        result = _run_restore(fakebin, tmp_path, replies="y\nn\ny\n", args=["archive-2026-06-11"])
        assert result.returncode == 0, result.stderr
        assert "in force again" not in result.stdout
        assert fakebin.has_call(" start web")

    def test_what_would_be_closed_is_shown_and_can_be_declined(self, fakebin, tmp_path):
        """A restore made to undo a deletion must not delete it again without asking."""
        fakebin.stub("docker", body='case "$*" in *--dry-run*) echo "Deleted again: 40." ;; esac')
        result = _run_restore(fakebin, tmp_path, replies="y\nn\nn\n", args=["archive-2026-06-11"])
        assert result.returncode != 0
        assert "Deleted again: 40." in result.stdout
        assert "--discard-after TIME" in result.stderr
        assert not any(call.endswith("reapply_closures --end-sessions") for call in fakebin.calls())
        assert not fakebin.has_call(" start web")

    def test_closures_after_a_time_can_be_discarded(self, fakebin, tmp_path):
        arguments = ["archive-2026-06-11", "--discard-closures-after", "2026-06-12T08:00"]
        result = _run_restore(fakebin, tmp_path, replies="y\nn\n", args=arguments)
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("manage.py reapply_closures --end-sessions --discard-after 2026-06-12T08:00")
        assert fakebin.has_call("borgmatic restore --repository /backup --archive archive-2026-06-11")

    @pytest.mark.parametrize("arguments", [[], ["--discard-closures-after", "2026-06-12T08:00"]])
    def test_a_replay_that_did_not_run_cannot_be_started_over(self, fakebin, tmp_path, arguments):
        """Status 3 is one row left out; anything else may be every erased account back."""
        fakebin.stub("docker", body='case "$*" in *"reapply_closures --end-sessions"*) exit 1 ;; esac')
        result = _run_restore(fakebin, tmp_path, replies="y\nn\ny\ny\n", args=["archive-2026-06-11", *arguments])
        assert result.returncode != 0
        assert "did not finish" in result.stderr
        assert not fakebin.has_call(" start web")

    def test_a_time_that_cannot_be_read_stops_it_before_anything_changes(self, fakebin, tmp_path):
        fakebin.stub("docker", body='case "$*" in *"--check-time soon"*) exit 1 ;; esac')
        arguments = ["archive-2026-06-11", "--discard-closures-after", "soon"]
        result = _run_restore(fakebin, tmp_path, replies="y\nn\ny\n", args=arguments)
        assert result.returncode != 0 and "nothing was changed" in result.stderr
        assert not fakebin.has_call(" stop ") and not fakebin.has_call("DROP SCHEMA")

    def _stub_archive(self, fakebin):
        fakebin.stub(
            "docker",
            body=r"""
case "$*" in
    *"list --short --last 1"*) echo "epicurrents-newest" ;;
    *"epicurrents-newest data/update/closures.jsonl"*) printf 'archived 1\narchived 2\n' ;;
    *"data/update/erasures.jsonl"*) exit 1 ;;
esac
""",
        )

    def test_a_replacement_host_takes_the_records_from_the_newest_archive(self, fakebin, tmp_path):
        self._stub_archive(fakebin)
        result = _run_restore(fakebin, tmp_path, replies="y\nn\n", args=["archive-2026-06-11"])
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "update" / "closures.jsonl").read_text() == "archived 1\narchived 2\n"
        assert [path.name for path in (tmp_path / "update").iterdir()] == ["closures.jsonl"]
        assert "No erasures.jsonl" in result.stdout + result.stderr

    def test_records_on_this_host_are_added_to_and_stay_last(self, fakebin, tmp_path):
        """The last line about a row decides, and a new host may have a line or two before it is restored."""
        self._stub_archive(fakebin)
        (tmp_path / "update").mkdir()
        (tmp_path / "update" / "closures.jsonl").write_text("archived 2\nhere 3\n")
        result = _run_restore(fakebin, tmp_path, replies="y\nn\n", args=["archive-2026-06-11"])
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "update" / "closures.jsonl").read_text() == "archived 1\narchived 2\nhere 3\n"

    def test_a_repository_that_cannot_be_read_stops_the_restore_before_it_starts(self, fakebin, tmp_path):
        fakebin.stub("docker", body='case "$*" in *"data/update/closures.jsonl"*) exit 2 ;; esac')
        result = _run_restore(fakebin, tmp_path, replies="y\nn\n", args=["archive-2026-06-11"])
        assert result.returncode != 0
        assert not fakebin.has_call("DROP SCHEMA")
        assert list((tmp_path / "update").iterdir()) == []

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


def _at_a_package_root(name, root):
    """Put a script and its helpers where a package carries them: beside the compose file, with lib/ there too."""
    (root / "docker-compose.yml").write_text("services: {}\n")
    (root / "lib").mkdir()
    for helper in ("compose.sh", "borg_repo.sh"):
        shutil.copy(SCRIPTS_DIR / "lib" / helper, root / "lib" / helper)
    return shutil.copy(SCRIPTS_DIR / name, root / name)


class TestFromAPackage:
    """A package carries backup.sh, restore.sh and manage.sh at its root, where they act on the deployment around them."""

    CALLS = (
        ("restore.sh", ["archive-2026-06-11"], "run --rm borg borgmatic restore"),
        ("backup.sh", [], "run --rm borg borgmatic create"),
        ("backup.sh", ["--list"], "run --rm borg borg list /backup"),
        ("manage.sh", ["superuser", "list"], "run --rm -v {root}:/code web python manage.py superuser list"),
    )

    def _run(self, fakebin, root, name, args, stub='case "$*" in *"ps --services"*) echo borg ;; esac'):
        script = _at_a_package_root(name, root)
        fakebin.stub("docker", body=stub)
        return subprocess.run(
            ["bash", str(script), *args],
            check=False,
            cwd=root.parent,
            env={"PATH": f"{fakebin.path}:/usr/bin:/bin", "HOME": str(root), "LC_ALL": "C"},
            input="y\ny\n",
            capture_output=True,
            text=True,
        )

    @pytest.mark.parametrize(("name", "args", "call"), CALLS)
    def test_it_drives_the_stack_at_the_package_root(self, fakebin, tmp_path, name, args, call):
        root = tmp_path / "package"
        root.mkdir()
        (root / ".env").write_text("PROXY_DOMAIN=eeg.example\nDJANGO_MODE=production\n")
        result = self._run(fakebin, root, name, args)
        assert result.returncode == 0, result.stderr
        files = " ".join(
            f"-f {root}/{file}"
            for file in ("docker-compose.yml", "docker-compose.prod.yml", "docker-compose.proxy.yml")
        )
        assert fakebin.has_call(f"docker compose {files} {call.format(root=root)}")
        if name == "restore.sh":
            assert (root / "update").is_dir() and not (tmp_path / "update").exists()

    @pytest.mark.parametrize("running", [True, False])
    @pytest.mark.parametrize(("name", "args", "call"), CALLS)
    def test_a_production_stack_without_a_domain_is_driven_as_one(self, fakebin, tmp_path, name, args, call, running):
        """TLS terminated elsewhere: .env reads like an unrecorded local stack, and the web container says otherwise."""
        root = tmp_path / "package"
        root.mkdir()
        (root / ".env").write_text("DJANGO_MODE=production\n")
        result = self._run(fakebin, root, name, args, stub=web_container_stub("production", running=running))
        assert result.returncode == 0, result.stderr
        files = f"-f {root}/docker-compose.yml -f {root}/docker-compose.prod.yml"
        assert fakebin.has_call(f"docker compose {files} {call.format(root=root)}")
        assert "hidden" not in result.stdout + result.stderr

    @pytest.mark.parametrize(("name", "args", "call"), CALLS)
    def test_a_local_stack_with_no_recorded_mode_is_refused(self, fakebin, tmp_path, name, args, call):
        """The production overlays would recreate the local stack's database container with other settings."""
        root = tmp_path / "package"
        root.mkdir()
        (root / ".env").write_text("DJANGO_MODE=production\n")
        result = self._run(fakebin, root, name, args, stub=web_container_stub("development"))
        assert result.returncode != 0 and "./start.sh once" in result.stderr
        assert not fakebin.has_call(" run ")

    @pytest.mark.parametrize(("name", "args", "call"), CALLS)
    def test_a_stack_that_cannot_be_told_is_refused_without_sending_production_to_start_sh(
        self, fakebin, tmp_path, name, args, call
    ):
        root = tmp_path / "package"
        root.mkdir()
        (root / ".env").write_text("DJANGO_MODE=production\n")
        result = self._run(fakebin, root, name, args)
        assert result.returncode != 0
        assert "-f docker-compose.prod.yml up -d" in result.stderr
        assert "Do not run it on a production deployment" in result.stderr
        assert not fakebin.has_call(" run ")
