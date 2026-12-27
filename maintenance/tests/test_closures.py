"""The closure record: what a database restore would bring back, recorded outside it and applied again after one."""

import json
import logging
from datetime import timedelta

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail, serializers
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import override_settings
from django.utils import timezone
from model_bakery import baker

from activity.models import Activity, ObjectChangeLog
from activity.system_activity import with_system_activity
from epicurrents.models import AccessRight
from maintenance import closures, erasures
from recordings.models import Recording

pytestmark = pytest.mark.django_db

COMMAND = Activity.Interface.COMMAND


@pytest.fixture
def audited(django_capture_on_commit_callbacks):
    """Run a callable in an audited scope, with its on-commit callbacks, as a request or a task would."""

    def _run(action):
        with django_capture_on_commit_callbacks(execute=True):
            with with_system_activity("test.change", interface=COMMAND):
                return action()

    return _run


@pytest.fixture
def snapshot():
    """Take a copy of the database; calling the result puts it back, as ``psql`` or ``pg_restore`` would."""

    def _take():
        models = [model for model in apps.get_models(include_auto_created=True) if model._meta.managed]
        models = [model for model in models if model._meta.label_lower != "contenttypes.contenttype"]
        dump = [serializers.serialize("python", model._base_manager.all()) for model in models]

        def _restore():
            with connection.constraint_checks_disabled():
                for model in models:
                    model._base_manager.all()._raw_delete("default")
                for rows in dump:
                    for item in serializers.deserialize("python", rows):
                        item.save()

        return _restore

    return _take


@pytest.fixture
def recording(user, tmp_path, settings):
    """A stored recording with its file in the upload directory."""
    settings.RECORDINGS_UPLOAD_PATH = str(tmp_path / "recordings")
    (tmp_path / "recordings").mkdir()
    path = tmp_path / "recordings" / "AAAA1111.edf"
    path.write_bytes(b"signal")
    return baker.make(Recording, author=user, stored_name=path.name, file_path=str(path), status=Recording.Status.READY)


def _grant(recording, giver, target, **fields):
    from django.contrib.contenttypes.models import ContentType

    return AccessRight.objects.create(
        content_type=ContentType.objects.get_for_model(recording),
        object_id=str(recording.pk),
        access_giver=giver,
        access_target=target,
        **fields,
    )


def _signed_in(client) -> bool:
    return client.get("/api/v1/user/me").json()["authenticated"]


def _reapply():
    return closures.reapply(interface=COMMAND)


class TestRecord:
    def test_a_line_carries_identifiers_times_and_flags_only(self, spool_dir, audited, recording, user, make_user):
        right = _grant(recording, user, make_user())
        audited(right.delete)
        [line] = closures.record_path().read_text().splitlines()
        change = ObjectChangeLog.objects.get()
        data = json.loads(line)
        data.pop("at")
        assert data == {
            "change": change.pk,
            "hash": change.after_hash,
            "model": "epicurrents.accessright",
            "id": str(change.object_id),
            "stamp": right.created_at.isoformat(),
            "state": None,
        }

    def test_a_change_that_closes_nothing_is_not_recorded(self, spool_dir, audited, recording):
        recording.display_name = "Named"
        audited(recording.save)
        assert ObjectChangeLog.objects.count() == 1
        assert not closures.record_path().exists()

    def test_a_change_rolled_back_is_not_recorded(self, spool_dir, audited, recording, user, make_user):
        from django.db import transaction

        right = _grant(recording, user, make_user())

        def _fail():
            with pytest.raises(RuntimeError), transaction.atomic():
                right.delete()
                raise RuntimeError

        audited(_fail)
        assert not closures.record_path().exists()

    def test_no_credential_reaches_the_record(self, spool_dir, audited, user):
        user.set_password("a new password")
        audited(user.save)
        [line] = closures.record_path().read_text().splitlines()
        assert json.loads(line).keys() == {"at", "change", "hash", "credentials", "stamp"}

    def test_a_missing_spool_is_reported_once_and_stops_nothing(self, tmp_path, audited, user, caplog, monkeypatch):
        monkeypatch.setattr(closures, "_unwritable_reported", False)
        with override_settings(MAINTENANCE_SPOOL_PATH=str(tmp_path / "absent")), caplog.at_level(logging.ERROR):
            for value in (False, True):
                user.is_active = value
                audited(user.save)
        assert caplog.text.count("closure record") == 1

    def test_a_symlinked_record_is_not_followed(self, spool_dir, tmp_path, audited, user):
        target = tmp_path / "elsewhere"
        target.write_text("")
        closures.record_path().symlink_to(target)
        user.is_active = False
        audited(user.save)
        assert target.read_text() == ""

    @pytest.mark.parametrize(
        "line",
        [
            "not json",
            "[]",
            '{"change": 1, "hash": "x", "stamp": "2026-01-01T00:00:00Z", "model": 5, "id": "1", "state": null}',
            '{"change": 1, "hash": "x", "stamp": "never", "model": "user.user", "id": "1", "state": null}',
            '{"change": 1, "hash": "x", "stamp": "2026-01-01T00:00:00Z", "model": "user.user", "id": "1", "state": 1}',
            '{"change": true, "hash": "x", "stamp": "2026-01-01T00:00:00Z", "credentials": 1}',
        ],
    )
    def test_garbage_is_skipped(self, spool_dir, line):
        closures.record_path().write_text(line + "\n")
        assert closures.read_records() == []
        assert _reapply() == {"closed": {}, "files": 0, "failed": 0, "credentials": []}


class TestReapply:
    def test_nothing_happens_when_no_restore_undid_anything(self, spool_dir, audited, recording, user, make_user):
        right = _grant(recording, user, make_user())
        audited(right.delete)
        before = ObjectChangeLog.objects.count()
        assert _reapply()["closed"] == {}
        assert ObjectChangeLog.objects.count() == before

    def test_a_revoked_grant_is_revoked_again(self, spool_dir, audited, snapshot, recording, user, make_user):
        right = _grant(recording, user, make_user())
        restore = snapshot()
        audited(right.delete)
        restore()
        assert AccessRight.objects.exists()
        assert _reapply()["closed"] == {"epicurrents.accessright": 1}
        assert not AccessRight.objects.exists()
        assert _reapply()["closed"] == {}

    def test_a_narrowed_grant_is_narrowed_again_and_never_widened(
        self, spool_dir, audited, snapshot, recording, user, make_user
    ):
        expiry = timezone.now() + timedelta(days=3)
        right = _grant(recording, user, make_user(), can_write=True, can_share=False, apply_middleware=False)
        restore = snapshot()
        right.can_write, right.can_share, right.apply_middleware, right.expires_at = False, True, True, expiry
        audited(right.save)
        restore()
        assert _reapply()["closed"] == {"epicurrents.accessright": 1}
        right.refresh_from_db()
        assert (right.can_read, right.can_write, right.can_share) == (True, False, False)
        assert right.apply_middleware is True
        assert right.expires_at == expiry

    def test_a_right_to_annotate_taken_away_stays_away(self, spool_dir, audited, snapshot, recording, user, make_user):
        right = _grant(recording, user, make_user(), can_annotate=True)
        restore = snapshot()
        right.can_annotate = False
        audited(right.save)
        restore()
        assert _reapply()["closed"] == {"epicurrents.accessright": 1}
        right.refresh_from_db()
        assert (right.can_read, right.can_annotate) == (True, False)

    def test_a_closure_undone_before_the_restore_is_not_replayed(
        self, spool_dir, audited, snapshot, user, make_user, recording
    ):
        other = make_user()
        restore = snapshot()
        for active in (False, True):
            other.is_active = active
            audited(other.save)
        restore()
        assert _reapply()["closed"] == {}
        other.refresh_from_db()
        assert other.is_active

    def test_a_revocation_undone_by_a_rollback_is_not_replayed(
        self, spool_dir, audited, snapshot, recording, superuser, make_user, django_capture_on_commit_callbacks
    ):
        from activity.audit import rollback_change

        right = _grant(recording, superuser, make_user())
        restore = snapshot()
        audited(right.delete)
        with django_capture_on_commit_callbacks(execute=True):
            rollback_change(user=superuser, change_id=ObjectChangeLog.objects.latest("pk").pk)
        restore()
        assert _reapply()["closed"] == {}
        assert AccessRight.objects.exists()

    def test_a_reused_primary_key_is_left_alone(self, spool_dir, audited, snapshot, recording, user, make_user):
        right = _grant(recording, user, make_user())
        restore = snapshot()
        audited(right.delete)
        restore()
        AccessRight.objects.update(created_at=timezone.now())
        assert _reapply()["closed"] == {}
        assert AccessRight.objects.exists()

    def test_an_account_is_deactivated_and_demoted_again(self, spool_dir, audited, snapshot, make_superuser):
        account = make_superuser()
        restore = snapshot()
        account.is_active = account.is_staff = account.is_superuser = False
        audited(account.save)
        restore()
        assert _reapply()["closed"] == {"user.user": 1}
        account.refresh_from_db()
        assert (account.is_active, account.is_staff, account.is_superuser) == (False, False, False)
        assert ObjectChangeLog.objects.get().activity.verb == "maintenance.closures.reapply"

    def test_a_deleted_account_is_deactivated_rather_than_deleted(self, spool_dir, audited, snapshot, make_user):
        account = make_user()
        key = account.pk
        restore = snapshot()
        audited(account.delete)
        restore()
        assert _reapply()["closed"] == {"user.user": 1}
        assert get_user_model().objects.get(pk=key).is_active is False

    def test_a_group_the_account_left_is_left_again(
        self, spool_dir, snapshot, superuser_client, make_user, django_capture_on_commit_callbacks
    ):
        account, kept, left = make_user(), Group.objects.create(name="kept"), Group.objects.create(name="left")
        account.groups.set([kept, left])
        restore = snapshot()
        with django_capture_on_commit_callbacks(execute=True):
            client, _superuser = superuser_client
            response = client.put(
                f"/api/v1/user/admin/accounts/{account.pk}/groups",
                json.dumps({"group_ids": [kept.pk]}),
                content_type="application/json",
            )
        assert response.status_code == 200, response.content
        account.first_name, account.is_staff = "Later", True
        with django_capture_on_commit_callbacks(execute=True), with_system_activity("test.x", interface=COMMAND):
            account.save()
        restore()
        assert _reapply()["closed"] == {"user.user": 1}
        assert list(account.groups.all()) == [kept]

    def test_a_membership_added_without_an_audit_row_is_kept(
        self, spool_dir, audited, snapshot, superuser_client, make_user, django_capture_on_commit_callbacks
    ):
        """An older membership change the database still holds says nothing about one made since."""
        account, first, later = make_user(), Group.objects.create(name="first"), Group.objects.create(name="later")
        account.groups.set([first, Group.objects.create(name="left")])
        with django_capture_on_commit_callbacks(execute=True):
            superuser_client[0].put(
                f"/api/v1/user/admin/accounts/{account.pk}/groups",
                json.dumps({"group_ids": [first.pk]}),
                content_type="application/json",
            )
        assert "members" in closures.read_records()[-1]
        account.groups.add(later)
        restore = snapshot()
        for value in (True, False):
            account.is_staff = value
            audited(account.save)
        restore()
        assert _reapply()["closed"] == {}
        assert set(account.groups.all()) == {first, later}

    def test_an_unlisted_gated_and_closed_dataset_stays_so(self, spool_dir, audited, snapshot, user):
        from library.models import Dataset

        right = baker.make(AccessRight, access_giver=user, public_share_token="t" * 43)
        dataset = baker.make(Dataset, author=user, public_listing=right, submissions_open=True, release_gated=False)
        restore = snapshot()
        dataset.public_listing, dataset.submissions_open, dataset.release_gated = None, False, True
        audited(dataset.save)
        restore()
        assert _reapply()["closed"] == {"library.dataset": 1}
        dataset.refresh_from_db()
        assert (dataset.public_listing, dataset.submissions_open, dataset.release_gated) == (None, False, True)

    def test_a_dataset_listed_since_is_not_listed_by_the_replay(self, spool_dir, audited, snapshot, user):
        from library.models import Dataset

        right = baker.make(AccessRight, access_giver=user, public_share_token="t" * 43)
        dataset = baker.make(Dataset, author=user)
        restore = snapshot()
        dataset.public_listing = right
        audited(dataset.save)
        restore()
        assert _reapply()["closed"] == {}
        dataset.refresh_from_db()
        assert dataset.public_listing is None

    def test_an_edit_of_a_model_with_another_primary_key_is_not_a_deletion(self, spool_dir, audited, monkeypatch):
        """A project may register a model whose key is not called ``id``."""
        from django.contrib.sessions.models import Session

        from activity.models import ObjectChangeLog as Log

        monkeypatch.setitem(closures._CLOSURES, "sessions.session", closures.Closure("expire_date"))
        change = Log(
            action=Log.ACTION_MODIFY,
            before_state={"session_key": "k", "session_data": "a"},
            changes={"session_data": {"from": "a", "to": "b"}},
        )
        from django.contrib.contenttypes.models import ContentType

        change.content_type = ContentType.objects.get_for_model(Session)
        assert closures._states(change)[1] == {"session_key": "k", "session_data": "b"}

    def test_a_trashed_recording_is_trashed_again(self, spool_dir, audited, snapshot, recording):
        restore = snapshot()
        recording.deleted_at = timezone.now()
        audited(recording.save)
        restore()
        assert _reapply()["closed"] == {"recordings.recording": 1}
        assert Recording.objects.get().deleted_at == recording.deleted_at

    def test_a_purged_recording_and_its_restored_file_are_removed(self, spool_dir, audited, snapshot, recording):
        from pathlib import Path

        from recordings.tasks import purge_deleted_recordings

        Recording.objects.update(deleted_at=timezone.now() - timedelta(days=400))
        restore = snapshot()
        audited(purge_deleted_recordings)
        path = Path(recording.file_path)
        assert not path.exists() and not Recording.objects.exists()
        restore()
        path.write_bytes(b"signal")
        assert _reapply()["closed"] == {"recordings.recording": 1}
        assert not path.exists() and not Recording.objects.exists()

    def test_a_file_restored_without_its_row_is_removed(self, spool_dir, audited, recording):
        from pathlib import Path

        from recordings.linked import remove_recording

        path = Path(recording.file_path)
        audited(lambda: remove_recording(recording))
        path.write_bytes(b"signal")
        assert closures.reapply_all(interface=COMMAND)["closures"]["files"] == 1
        assert not path.exists()

    @pytest.mark.parametrize("name", ["../outside.edf", "/etc/hosts", "..", ""])
    def test_a_file_name_that_is_a_path_is_ignored(self, spool_dir, audited, recording, tmp_path, name):
        from recordings.linked import remove_recording

        outside = tmp_path / "outside.edf"
        outside.write_bytes(b"x")
        audited(lambda: remove_recording(recording))
        data = json.loads(closures.record_path().read_text())
        closures.record_path().write_text(json.dumps(data | {"file": name}) + "\n")
        assert _reapply()["files"] == 0
        assert outside.exists()

    def test_a_linked_recordings_file_is_never_touched(self, spool_dir, audited, snapshot, recording, tmp_path):
        from recordings.linked import remove_recording

        source = tmp_path / "source.edf"
        source.write_bytes(b"operator's")
        Recording.objects.update(storage=Recording.Storage.LINKED, file_path=str(source))
        recording.refresh_from_db()
        restore = snapshot()
        audited(lambda: remove_recording(recording))
        restore()
        assert _reapply()["closed"] == {"recordings.recording": 1}
        assert source.exists()

    def test_a_failure_is_counted_and_the_rest_still_go(
        self, spool_dir, audited, snapshot, recording, user, make_user, monkeypatch
    ):
        rights = [_grant(recording, user, make_user()) for _ in range(2)]
        restore = snapshot()
        audited(lambda: [right.delete() for right in rights])
        restore()
        delete, first = AccessRight.delete, rights[0].created_at
        monkeypatch.setattr(AccessRight, "delete", lambda row: 1 / 0 if row.created_at == first else delete(row))
        result = _reapply()
        assert (result["closed"], result["failed"]) == ({"epicurrents.accessright": 1}, 1)
        monkeypatch.undo()
        assert AccessRight.objects.count() == 1


class TestCredentials:
    def test_an_account_whose_old_password_is_back_is_named(self, spool_dir, audited, snapshot, user, make_user):
        make_user()
        restore = snapshot()
        user.set_password("a new password")
        audited(user.save)
        assert _reapply()["credentials"] == []
        restore()
        assert _reapply()["credentials"] == [user.pk]

    def test_a_password_changed_again_after_the_restore_is_not_named(self, spool_dir, audited, snapshot, user):
        restore = snapshot()
        user.set_password("a new password")
        audited(user.save)
        restore()
        user.set_password("another password")
        audited(user.save)
        assert _reapply()["credentials"] == []

    def test_a_replaced_second_factor_is_named(self, spool_dir, audited, snapshot, user):
        from user.models import TwoFactorCredential

        credential = TwoFactorCredential.objects.create(user=user, secret="S", confirmed_at=timezone.now())
        restore = snapshot()
        audited(credential.delete)
        restore()
        assert _reapply()["credentials"] == [user.pk]


class TestCommand:
    def test_erased_accounts_and_closures_are_applied_and_reported(
        self, spool_dir, audited, snapshot, user, make_user, make_superuser, capsys
    ):
        make_superuser(username="admin", email="admin@example.org")
        erased, closed = make_user(), make_user()
        restore = snapshot()
        audited(lambda: call_command("erase_user", erased.get_username(), user_id=erased.pk, yes=True))
        closed.is_active = False
        audited(closed.save)
        user.set_password("a new password")
        audited(user.save)
        restore()
        capsys.readouterr()
        with override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            call_command("reapply_closures", notify=True)
        out = capsys.readouterr().out
        assert "Accounts erased again: 1." in out
        assert f"works again: {user.pk}." in out
        assert not get_user_model().objects.filter(pk=erased.pk).exists()
        [message] = mail.outbox
        assert message.to == ["admin@example.org"]
        assert user.get_username() not in message.body

    def test_nothing_undone_says_so_and_notifies_nobody(self, spool_dir, superuser, capsys):
        with override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            call_command("reapply_closures", notify=True)
        assert "Nothing to re-apply" in capsys.readouterr().out
        assert mail.outbox == []

    def test_a_failure_is_the_exit_status(self, spool_dir, monkeypatch):
        failed = {
            "erasures": {"erased": 0, "scrubbed": 0, "failed": 1},
            "closures": {"closed": {}, "files": 0, "failed": 0, "credentials": []},
        }
        monkeypatch.setattr(closures, "reapply_all", lambda **kwargs: failed)
        with pytest.raises(CommandError, match="1 could not be applied") as failure:
            call_command("reapply_closures")
        # scripts/restore.sh and scripts/update.sh read any other status as a replay that did not run.
        assert failure.value.returncode == 3

    def test_the_replay_does_not_write_the_record(self, spool_dir, audited, snapshot, make_user):
        account = make_user()
        restore = snapshot()
        account.is_active = False
        audited(account.save)
        text = closures.record_path().read_text()
        restore()
        audited(lambda: closures.reapply_all(interface=COMMAND))
        assert closures.record_path().read_text() == text
        assert erasures.read_records() == []


def test_every_model_with_a_trash_date_is_registered():
    """A trashed row a restore untrashes is one its owner deleted and nobody will delete again."""
    trashable = {
        model._meta.label_lower
        for model in apps.get_models()
        if any(field.name == "deleted_at" for field in model._meta.concrete_fields)
    }
    assert trashable <= closures._CLOSURES.keys()


def test_every_registration_names_fields_the_model_has():
    """A misspelt field would be read as never closed, silently."""
    for label, closure in closures._CLOSURES.items():
        names = {field.attname for field in apps.get_model(label)._meta.concrete_fields}
        assert {closure.stamp, *closure.fields} <= names, label
        assert closure.file_root is None or "stored_name" in names, label
    for label, source in closures._CREDENTIALS.items():
        names = {field.attname for field in apps.get_model(label)._meta.concrete_fields}
        assert {source.user_field, *source.fields} <= names, label


class TestStatus:
    """A status whose value closes the row, a teaching or collection session's for one."""

    @pytest.fixture(autouse=True)
    def _registered(self, spool_dir, monkeypatch):
        closure = closures.Closure("created_at", {"status": closures.closes_at("failed", "processing")})
        monkeypatch.setitem(closures._CLOSURES, "recordings.recording", closure)

    def _change(self, recording, status):
        recording.status = status
        recording.save()

    def test_a_status_closed_since_the_backup_is_closed_again(self, recording, audited, snapshot):
        restore = snapshot()
        audited(lambda: self._change(recording, "failed"))
        restore()
        assert _reapply()["closed"] == {"recordings.recording": 1}
        recording.refresh_from_db()
        assert recording.status == "failed"
        assert _reapply()["closed"] == {}

    def test_a_status_opened_since_the_backup_stays_as_restored(self, recording, audited, snapshot):
        Recording.objects.filter(pk=recording.pk).update(status="failed")
        restore = snapshot()
        audited(lambda: self._change(recording, "ready"))
        assert json.loads(closures.record_path().read_text().splitlines()[-1])["state"] == {"status": "ready"}
        restore()
        assert _reapply()["closed"] == {}

    def test_a_status_closed_and_opened_again_is_not_replayed(self, recording, audited, snapshot):
        restore = snapshot()
        audited(lambda: self._change(recording, "failed"))
        audited(lambda: self._change(recording, "ready"))
        assert json.loads(closures.record_path().read_text().splitlines()[-1])["state"] == {"status": "ready"}
        restore()
        assert _reapply()["closed"] == {}

    def test_a_row_closed_at_another_value_is_left_alone(self, recording, audited, snapshot):
        Recording.objects.filter(pk=recording.pk).update(status="processing")
        restore = snapshot()
        audited(lambda: self._change(recording, "failed"))
        assert closures.record_path().exists()
        restore()
        assert _reapply()["closed"] == {}
        recording.refresh_from_db()
        assert recording.status == "processing"

    def test_a_value_outside_the_choices_is_not_written_and_closes_nothing(self, recording, audited, snapshot):
        restore = snapshot()
        audited(lambda: self._change(recording, "failed"))
        audited(lambda: self._change(recording, "Jane Doe typed"))
        text = closures.record_path().read_text()
        assert "Jane" not in text
        assert json.loads(text.splitlines()[-1])["state"] == {"status": None}
        restore()
        assert _reapply()["closed"] == {}

    def test_a_deletion_that_only_closes_sets_the_first_value(self):
        how = closures.closes_at("closed", "archived")
        assert closures._closed_value(how, "open", None, "status") == (True, "closed")
        assert closures._closed_value(how, "archived", None, "status")[0] is False

    def test_a_line_from_before_the_field_was_registered_closes_nothing(self):
        assert closures._closed_value(closures.closes_at("closed"), "open", {}, "status")[0] is False

    def test_no_value_is_refused(self):
        with pytest.raises(ValueError):
            closures.closes_at()


class TestAliasesAndMarkers:
    def test_a_grant_recreated_and_revoked_again_stays_revoked(
        self, spool_dir, audited, snapshot, recording, superuser, make_user, django_capture_on_commit_callbacks
    ):
        """The recreated row has a new creation time; what happened to it holds for the restored one too."""
        from activity.audit import rollback_change

        right = _grant(recording, superuser, make_user())
        restore = snapshot()
        audited(right.delete)
        with django_capture_on_commit_callbacks(execute=True):
            rollback_change(user=superuser, change_id=ObjectChangeLog.objects.latest("pk").pk)
        audited(AccessRight.objects.get().delete)
        restore()
        assert _reapply()["closed"] == {"epicurrents.accessright": 1}
        assert not AccessRight.objects.exists()

    def test_a_deleted_groups_membership_is_removed_again(
        self, spool_dir, snapshot, superuser_client, make_user, django_capture_on_commit_callbacks
    ):
        account, group = make_user(), Group.objects.create(name="left")
        account.groups.set([group])
        restore = snapshot()
        client, _superuser = superuser_client
        with django_capture_on_commit_callbacks(execute=True):
            assert client.delete(f"/api/v1/user/admin/groups/{group.pk}").status_code == 200
        restore()
        assert _reapply()["closed"] == {"user.user": 1}
        assert not account.groups.exists()

    def test_what_was_closed_after_a_time_can_be_left_open_for_good(self, spool_dir, audited, snapshot, make_user):
        early, late = make_user(), make_user()
        restore = snapshot()
        early.is_active = False
        audited(early.save)
        cut = timezone.now()
        late.is_active = False
        audited(late.save)
        restore()
        call_command("reapply_closures", discard_after=cut.isoformat())
        call_command("reapply_closures")
        early.refresh_from_db()
        late.refresh_from_db()
        assert (early.is_active, late.is_active) == (False, True)

    def test_a_password_changed_after_the_time_is_still_named(self, spool_dir, audited, snapshot, user, capsys):
        restore = snapshot()
        cut = timezone.now()
        user.set_password("a new password")
        audited(user.save)
        restore()
        call_command("reapply_closures", discard_after=cut.isoformat())
        assert f"works again: {user.pk}." in capsys.readouterr().out

    def test_a_session_ended_since_the_backup_does_not_come_back(self, spool_dir, client, user, snapshot, capsys):
        client.force_login(user)
        restore = snapshot()
        client.session.flush()
        restore()
        assert _signed_in(client)
        call_command("reapply_closures", end_sessions=True, dry_run=True)
        assert _signed_in(client)
        call_command("reapply_closures", end_sessions=True)
        assert "Sessions ended: 1." in capsys.readouterr().out
        assert not _signed_in(client)

    def test_a_time_can_be_checked_without_doing_anything(self, spool_dir, client, user):
        client.force_login(user)
        call_command("reapply_closures", check_time="2026-12-23T08:30", end_sessions=True)
        assert _signed_in(client)
        with pytest.raises(CommandError, match="soon"):
            call_command("reapply_closures", check_time="soon")
        assert not closures.record_path().exists()

    def test_a_dry_run_reports_and_changes_nothing(self, spool_dir, audited, snapshot, recording, capsys):
        from pathlib import Path

        from recordings.linked import remove_recording

        restore = snapshot()
        audited(lambda: remove_recording(recording))
        restore()
        path = Path(Recording.objects.get().file_path)
        path.write_bytes(b"signal")
        text = closures.record_path().read_text()
        call_command("reapply_closures", dry_run=True)
        assert "recording: 1" in capsys.readouterr().out
        assert path.exists() and Recording.objects.exists()
        assert closures.record_path().read_text() == text

    def test_an_account_is_reported_once_per_change(self, spool_dir, audited, snapshot, user, capsys):
        restore = snapshot()
        user.set_password("a new password")
        audited(user.save)
        restore()
        call_command("reapply_closures")
        assert "works again" in capsys.readouterr().out
        call_command("reapply_closures")
        assert "Nothing to re-apply" in capsys.readouterr().out

    def test_a_row_that_cannot_be_deleted_goes_to_the_trash(self, spool_dir, audited, snapshot, recording, monkeypatch):
        from recordings.linked import remove_recording

        restore = snapshot()
        audited(lambda: remove_recording(recording))
        restore()
        monkeypatch.setattr(Recording, "delete", lambda row: 1 / 0)
        assert _reapply()["failed"] == 1
        assert Recording.objects.get().deleted_at is not None

    @pytest.mark.parametrize("arguments", [{"discard_after": "soon"}, {"discard_after": "2026-01-01", "dry_run": True}])
    def test_bad_arguments_are_refused(self, spool_dir, arguments):
        with pytest.raises(CommandError):
            call_command("reapply_closures", **arguments)
        assert not closures.record_path().exists()
