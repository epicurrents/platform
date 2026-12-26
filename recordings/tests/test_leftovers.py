"""What a worker killed during an ingest leaves on disk, and that every path deleting the recording removes it."""

import io
import os
import time
from pathlib import Path

import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings
from django.utils import timezone

from activity.models import Activity
from recordings import leftovers, preservation
from recordings.leftovers import stray_files, sweep_ingest_scratch, working_files
from recordings.linked import remove_recording
from recordings.models import Recording
from recordings.tasks import process_recording, purge_deleted_recordings

TOKEN = "0123456789ABCDEF0123456789ABCDEF"
OTHER = "F" * 32


@pytest.fixture
def storage(tmp_path, settings):
    """Permanent and staging storage of the test's own, and a temporary directory it can look into."""
    for name in ("stored", "staging", "scratch"):
        (tmp_path / name).mkdir()
    settings.RECORDINGS_UPLOAD_PATH = str(tmp_path / "stored")
    settings.RECORDINGS_STAGING_PATH = str(tmp_path / "staging")
    return tmp_path / "stored"


@pytest.fixture
def scratch(tmp_path, storage, monkeypatch):
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path / "scratch"))
    return tmp_path / "scratch"


def _staged(user, storage, *, extension=".edf") -> Recording:
    staging_path = storage.parent / "staging" / f"{TOKEN}{extension}"
    staging_path.write_bytes(b"DOE^JANE")
    return Recording.objects.create(
        author=user,
        original_name=f"a{extension}",
        stored_name=f"{TOKEN}{extension}",
        file_extension=extension,
        file_size=8,
        file_path=str(staging_path),
        file_hash="x" * 64,
        status=Recording.Status.PENDING,
    )


class _Killed(BaseException):
    """Stands in for SIGKILL: nothing in the task catches it."""


def _kill_during_rewrite(monkeypatch):
    def killed(path, **kwargs):
        Path(f"{path}.tmp").write_bytes(b"half a file")
        raise _Killed

    monkeypatch.setattr("recordings.processors.edf.process_edf_file", killed)


@pytest.mark.django_db
class TestKilledIngest:
    @pytest.fixture
    def killed(self, user, storage, monkeypatch) -> Recording:
        recording = _staged(user, storage)
        _kill_during_rewrite(monkeypatch)
        with pytest.raises(_Killed):
            process_recording(recording.pk)
        recording.refresh_from_db()
        assert recording.status == Recording.Status.PROCESSING
        assert not Path(recording.file_path).exists()
        assert {p.name for p in storage.iterdir()} == {f"{TOKEN}.edf", f"{TOKEN}.edf.tmp"}
        return recording

    def test_the_orphan_reaper_removes_the_files(self, killed, storage):
        Recording.objects.filter(pk=killed.pk).update(created_at=timezone.now() - timezone.timedelta(days=31))
        with override_settings(RECORDINGS_TRASH_RETENTION_DAYS=30):
            assert purge_deleted_recordings()["orphaned"] == 1
        assert not Recording.objects.filter(pk=killed.pk).exists()
        assert list(storage.iterdir()) == []

    def test_a_file_that_cannot_be_removed_keeps_the_row(self, killed, storage, monkeypatch):
        Recording.objects.filter(pk=killed.pk).update(created_at=timezone.now() - timezone.timedelta(days=31))

        def refuse(self, missing_ok=False):
            raise PermissionError

        monkeypatch.setattr(Path, "unlink", refuse)
        with override_settings(RECORDINGS_TRASH_RETENTION_DAYS=30):
            assert purge_deleted_recordings()["errors"] == 1
        assert Recording.objects.filter(pk=killed.pk).exists()

    def test_account_erasure_removes_the_files(self, killed, user, storage):
        call_command("erase_user", user.username, "--yes", stdout=io.StringIO())
        assert list(storage.iterdir()) == []

    def test_other_recordings_keep_their_files(self, killed, storage):
        (storage / f"{OTHER}.edf").write_bytes(b"data")
        remove_recording(killed)
        assert [p.name for p in storage.iterdir()] == [f"{OTHER}.edf"]


@pytest.mark.django_db
class TestConversion:
    def _convert(self, monkeypatch, scratch, during):
        def converter(source, target_dir):
            converted = target_dir / "out.edf"
            converted.write_bytes(b"DOE^JANE converted")
            return converted

        monkeypatch.setattr("recordings.pipelines.get_converter", lambda ext: converter)
        monkeypatch.setattr("recordings.pipelines.dispatch_post_convert", during)

    def test_killed_between_the_two_files(self, user, storage, scratch, monkeypatch):
        def killed(*args):
            raise _Killed

        self._convert(monkeypatch, scratch, killed)
        recording = _staged(user, storage, extension=".e")
        with pytest.raises(_Killed):
            process_recording(recording.pk)
        assert {p.name for p in storage.iterdir()} == {f"{TOKEN}.e", f"{TOKEN}.edf"}
        recording.refresh_from_db()
        remove_recording(recording)
        assert list(storage.iterdir()) == []

    def test_a_failure_between_the_two_files_removes_both(self, user, storage, scratch, monkeypatch):
        def fails(*args):
            raise RuntimeError("hook refused")

        self._convert(monkeypatch, scratch, fails)
        recording = _staged(user, storage, extension=".e")
        with pytest.raises(RuntimeError):
            process_recording(recording.pk)
        assert list(storage.iterdir()) == []


class TestWorkingFiles:
    def test_a_name_that_is_no_token_shares_its_stem_with_nobody(self, storage):
        assert [p.name for p in working_files("import.edf")] == ["import.edf", "import.edf.tmp"]

    @pytest.mark.parametrize("name", ["", "../secret.edf", "/etc/passwd"])
    def test_a_name_that_leaves_the_directory_names_nothing(self, storage, name):
        assert working_files(name) == []


@pytest.mark.django_db
class TestStrayFiles:
    @pytest.fixture
    def files(self, user, storage, monkeypatch):
        """A stray upload and a source its conversion could not remove, beside a recording's own files and others."""
        recording = _staged(user, storage)
        for name in (recording.stored_name, f"{TOKEN}.edf.tmp", f"{TOKEN}.e", f"{OTHER}.edf", "operator-notes.txt"):
            (storage / name).write_bytes(b"data")
        (storage / ("E" * 32)).mkdir()
        self.now = time.time()
        monkeypatch.setattr(leftovers.time, "time", lambda: self.now + 48 * 3600)
        return storage

    def test_the_command_lists_and_removes_nothing(self, files):
        out = io.StringIO()
        call_command("sweep_recording_files", stdout=out)
        listed = [line for line in out.getvalue().splitlines() if line.startswith("/")]
        assert listed == [str(files / f"{TOKEN}.e"), str(files / f"{OTHER}.edf")]
        assert "2 file(s)" in out.getvalue()
        assert len(list(files.iterdir())) == 6

    def test_delete_removes_what_the_list_shows(self, files):
        call_command("sweep_recording_files", "--delete", stdout=io.StringIO())
        assert {p.name for p in files.iterdir()} == {f"{TOKEN}.edf", f"{TOKEN}.edf.tmp", "operator-notes.txt", "E" * 32}
        assert Activity.objects.get(verb="recordings.files.sweep").metadata["file_count"] == 2

    def test_a_file_put_there_recently_is_left_out_however_old_it_is(self, files, monkeypatch):
        """An import copies the source with its modification time, and writes the row afterwards."""
        monkeypatch.setattr(leftovers.time, "time", lambda: self.now)
        os.utime(files / f"{OTHER}.edf", (0, 0))
        assert list(stray_files(min_age_hours=24)) == []

    def test_an_age_under_an_hour_is_refused(self, files):
        with pytest.raises(CommandError):
            call_command("sweep_recording_files", "--min-age-hours", "0")


def test_the_scratch_sweep_takes_only_old_leftovers_of_an_ingest(scratch, monkeypatch):
    (scratch / "epicurrents_convert_a").mkdir()
    (scratch / "epicurrents_convert_a" / "out.edf").write_bytes(b"data")
    (scratch / "epicurrents_import_convert_b").mkdir()
    preservation.stash_dir().mkdir()
    (preservation.stash_dir() / "7").write_bytes(b"data")
    (scratch / "someone-elses").mkdir()
    assert sweep_ingest_scratch() == 0
    now = time.time()
    monkeypatch.setattr(leftovers.time, "time", lambda: now + 25 * 3600)
    assert sweep_ingest_scratch() == 3
    assert {p.name for p in scratch.iterdir()} == {"epicurrents_preserve_stash", "someone-elses"}
