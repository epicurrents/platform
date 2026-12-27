"""Tests for the erase_user management command (GDPR Art. 17 account erasure).

Contract test for the load-bearing erasure pathway: the command must remove
the account and its cascade, unlink owned files, flush sessions, and leave
no residual subject identifiers anywhere in the audit trail.
"""

import json
from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.core.management.base import CommandError

from activity.models import Activity, ObjectChangeLog
from activity.system_activity import with_system_activity

USERNAME = "erasecmd"
EMAIL = "erase.cmd@example.com"


def _make_subject(make_user, tmp_path, client):
    """Create a user with owned files, subscriptions, identity, and a session."""
    from model_bakery import baker

    user = make_user(username=USERNAME, email=EMAIL, first_name="Erase")

    recording_file = tmp_path / "recording.edf"
    recording_file.write_bytes(b"\x00" * 16)
    with with_system_activity("tests.subject.setup", interface=Activity.Interface.COMMAND):
        baker.make(
            "recordings.Recording",
            author=user,
            original_name="patient-initials.edf",
            file_path=str(recording_file),
        )
        media_file = tmp_path / "clip.mp4"
        media_file.write_bytes(b"\x00" * 16)
        baker.make(
            "media.MediaFile",
            author=user,
            media_type="video",
            original_name="clip.mp4",
            file_path=str(media_file),
            file_size=16,
        )
        baker.make("notifications.PushSubscription", user=user)
        baker.make("user.ExternalIdentity", user=user, email=EMAIL)

    response = client.post(
        "/api/v1/user/login",
        json.dumps({"username": USERNAME, "password": "testpass123"}),
        content_type="application/json",
    )
    assert response.status_code == 200
    return user, recording_file, media_file


def _subject_sessions(user_pk):
    return [s for s in Session.objects.all() if s.get_decoded().get("_auth_user_id") == str(user_pk)]


@pytest.mark.django_db
class TestEraseUserCommand:
    def test_full_erasure(self, make_user, tmp_path, client):
        user, recording_file, media_file = _make_subject(make_user, tmp_path, client)
        user_pk = user.pk
        assert _subject_sessions(user_pk)

        out = StringIO()
        call_command("erase_user", USERNAME, "--yes", stdout=out)

        User = get_user_model()
        assert not User.objects.filter(pk=user_pk).exists()
        assert not recording_file.exists()
        assert not media_file.exists()
        assert not _subject_sessions(user_pk)

        # No residual subject identifiers anywhere in the audit trail.
        for row in ObjectChangeLog.objects.all():
            payload = json.dumps([row.before_state, row.changes])
            assert USERNAME not in payload
            assert EMAIL not in payload
        for activity in Activity.including_archived.all():
            assert USERNAME not in json.dumps(activity.metadata)

        assert ObjectChangeLog.objects.filter(action=ObjectChangeLog.ACTION_ERASE, object_id=str(user_pk)).exists()
        assert Activity.objects.filter(verb="user.account.erase").exists()

    def test_versions_built_from_the_subjects_recordings_are_unlinked(self, make_user, tmp_path, client):
        """A reconstructed version in the artifact cache is the recording's signal under another name. No backup
        holds it, so erasure is the one path that reaches it, through ``unlink_recording_file``."""
        from compute.models import ArtifactCacheEntry
        from recordings.models import Recording

        user, _recording_file, _media = _make_subject(make_user, tmp_path, client)
        version = tmp_path / "cache" / "version.edf"
        version.parent.mkdir()
        version.write_bytes(b"\x00" * 16)
        ArtifactCacheEntry.objects.create(
            recording=Recording.objects.get(author=user),
            version_id="a" * 64,
            storage_path=str(version),
            size_bytes=16,
        )

        call_command("erase_user", USERNAME, "--yes", stdout=StringIO())

        assert not version.exists()
        assert not ArtifactCacheEntry.objects.exists()

    def test_what_the_user_called_things_is_erased(self, make_user):
        """Names and descriptions go from every row, the ones the cascade writes included (6c-01)."""
        from activity.audit import verify_chain
        from library.models import Collection, Dataset, DatasetFolder, DatasetSnapshot, Tag

        user, other = make_user(username=USERNAME, email=EMAIL), make_user()
        with with_system_activity("tests.subject.setup", interface=Activity.Interface.COMMAND):
            for author, word in ((user, "Subjectword"), (other, "Otherword")):
                Collection.objects.create(author=author, name=f"{word} c", description=f"{word} cd")
                Tag.objects.create(author=author, name=f"{word} t", description=f"{word} td")
                dataset = Dataset.objects.create(author=author, name=f"{word} d", description=f"{word} dd")
                DatasetSnapshot.objects.create(dataset=dataset, author=author, label=f"{word} s", manifest=[])
                kept = DatasetFolder.objects.create(dataset=dataset, name=f"{word} f")
                DatasetFolder.objects.create(dataset=dataset, name=f"{word} gone").delete()
                kept.name = f"{word} renamed"
                kept.save()

        call_command("erase_user", USERNAME, "--yes", stdout=StringIO())

        payloads = [json.dumps([row.before_state, row.changes]) for row in ObjectChangeLog.objects.all()]
        assert not [payload for payload in payloads if "Subjectword" in payload]
        for part in ("c", "cd", "t", "td", "d", "dd", "s", "f", "gone", "renamed"):
            assert any(f'"Otherword {part}"' in payload for payload in payloads), part
        for model in (Collection, Tag, Dataset, DatasetSnapshot, DatasetFolder):
            assert verify_chain(ContentType.objects.get_for_model(model)).ok

    def test_dry_run_changes_nothing(self, make_user, tmp_path, client):
        user, recording_file, _ = _make_subject(make_user, tmp_path, client)
        out = StringIO()
        call_command("erase_user", USERNAME, stdout=out)
        assert "Dry run" in out.getvalue()
        assert get_user_model().objects.filter(pk=user.pk).exists()
        assert recording_file.exists()

    def test_unlink_failure_aborts_before_db_changes(self, make_user, tmp_path, client):
        from model_bakery import baker

        user = make_user(username=USERNAME, email=EMAIL)
        blocked = tmp_path / "blocked"
        blocked.mkdir()
        (blocked / "content").write_bytes(b"\x00")
        with with_system_activity("tests.subject.setup", interface=Activity.Interface.COMMAND):
            baker.make("recordings.Recording", author=user, file_path=str(blocked))
        with pytest.raises(CommandError, match="Could not delete file"):
            call_command("erase_user", USERNAME, "--yes")
        assert get_user_model().objects.filter(pk=user.pk).exists()

    def test_scrub_only_for_already_deleted_user(self, make_user):
        user = make_user(username=USERNAME, email=EMAIL)
        user_pk = user.pk
        with with_system_activity("tests.subject.delete", interface=Activity.Interface.COMMAND):
            user.delete()
        assert ObjectChangeLog.objects.filter(
            content_type=ContentType.objects.get_for_model(get_user_model()),
            object_id=str(user_pk),
            before_state__username=USERNAME,
        ).exists()

        out = StringIO()
        call_command("erase_user", "--user-id", str(user_pk), "--yes", stdout=out)

        for row in ObjectChangeLog.objects.all():
            payload = json.dumps([row.before_state, row.changes])
            assert USERNAME not in payload
            assert EMAIL not in payload

    def test_scrub_only_refuses_existing_user(self, make_user):
        user = make_user(username=USERNAME)
        with pytest.raises(CommandError, match="still exists"):
            call_command("erase_user", "--user-id", str(user.pk), "--yes")

    def test_missing_user_suggests_scrub_path(self, db):
        with pytest.raises(CommandError, match="--user-id"):
            call_command("erase_user", "ghost", "--yes")

    def test_mismatched_user_id_rejected(self, make_user):
        user = make_user(username=USERNAME)
        with pytest.raises(CommandError, match="does not match"):
            call_command("erase_user", USERNAME, "--user-id", str(user.pk + 1), "--yes")


@pytest.mark.django_db
class TestErasureRecord:
    """The erasure is recorded where a database restore cannot reach it (maintenance/erasures.py)."""

    def test_the_erasure_is_recorded_with_identifiers_only(self, make_user, tmp_path, settings):
        spool = tmp_path / "update"
        spool.mkdir()
        settings.MAINTENANCE_SPOOL_PATH = str(spool)
        user = make_user(username=USERNAME, email=EMAIL)
        user_pk, joined = user.pk, user.date_joined
        call_command("erase_user", USERNAME, "--yes", stdout=StringIO())
        [line] = (spool / "erasures.jsonl").read_text().splitlines()
        record = json.loads(line)
        assert set(record) == {"at", "user_id", "date_joined"} and record["user_id"] == user_pk
        assert USERNAME not in line and EMAIL not in line
        from maintenance.erasures import read_records

        assert read_records()[0]["date_joined"] == joined

    def test_a_scrub_only_run_is_recorded(self, make_user, tmp_path, settings):
        spool = tmp_path / "update"
        spool.mkdir()
        settings.MAINTENANCE_SPOOL_PATH = str(spool)
        user = make_user(username=USERNAME, email=EMAIL)
        user_pk = user.pk
        user.delete()
        call_command("erase_user", "--user-id", str(user_pk), "--yes", stdout=StringIO())
        [line] = (spool / "erasures.jsonl").read_text().splitlines()
        assert json.loads(line)["user_id"] == user_pk and json.loads(line)["scrub_only"] is True

    def test_an_unwritable_spool_still_erases_and_warns(self, make_user, tmp_path, settings):
        settings.MAINTENANCE_SPOOL_PATH = str(tmp_path / "absent")
        user = make_user(username=USERNAME, email=EMAIL)
        out, err = StringIO(), StringIO()
        call_command("erase_user", USERNAME, "--yes", stdout=out, stderr=err)
        assert not get_user_model().objects.filter(pk=user.pk).exists()
        assert "could not be recorded" in err.getvalue()
