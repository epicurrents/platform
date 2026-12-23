"""Rollback obeys the audit trail, the trash rule and the guards of the apps it writes into (fix PR 11, S-H10).

Contract tests for ``rollback_change`` (one transaction, the diff rather than the snapshot, a creation rollback whose
cascade is recorded and stops at rows owning files), for the pointer rows ``activity.signals`` writes on a delete,
for the logs kept out of the change log, and for the guards the core apps register.
"""

from datetime import timedelta
from unittest import mock

import pytest
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from model_bakery import baker

from activity import audit
from activity.audit import RollbackRefused, can_rollback_change, rollback_change, rollbackable_change_ids
from activity.models import Activity, ObjectChangeLog
from activity.system_activity import with_system_activity
from epicurrents.models import AccessRight

ROLLBACK_URL = "/api/v1/activity/rollback/{}"


def _scope(actor=None):
    return with_system_activity("test.rollback", interface=Activity.Interface.COMMAND, actor=actor)


def _rows(obj, **filters):
    content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    return ObjectChangeLog.objects.filter(content_type=content_type, object_id=str(obj.pk), **filters)


def _grant_write(owner, grantee, obj):
    return AccessRight.objects.create(
        content_type=ContentType.objects.get_for_model(obj, for_concrete_model=False),
        object_id=str(obj.pk),
        access_giver=owner,
        access_target=grantee,
        can_read=True,
        can_write=True,
    )


@pytest.mark.django_db
class TestCreationRollbackCascade:
    """0b-04: a creation rollback records what its cascade deletes and repoints, and stops at rows owning files."""

    def test_cascade_is_recorded_under_the_rollback_activity(self, user):
        from library.models import Tag, TaggedItem

        recording = baker.make("recordings.Recording", author=user)
        with _scope(actor=user):
            tag = baker.make("library.Tag", author=user, name="t")
            child = baker.make("library.Tag", author=user, name="child", parent=tag)
            item = baker.make(
                "library.TaggedItem",
                tag=tag,
                content_type=ContentType.objects.get_for_model(recording),
                object_id=str(recording.pk),
            )
        create_row = _rows(tag, action="create").get()

        rollback_change(user=user, change_id=create_row.pk)

        assert not Tag.objects.filter(pk=tag.pk).exists()
        assert not TaggedItem.objects.filter(pk=item.pk).exists()
        rollback_row = _rows(tag, action="rollback").get()
        # The tag itself is recorded once, by its rollback row; the cascade by the signals, under the same activity.
        assert not _rows(tag, action="delete").exists()
        item_row = _rows(item, action="delete").get()
        pointer_row = _rows(child, action="modify").get()
        assert item_row.activity_id == rollback_row.activity_id == pointer_row.activity_id
        assert item_row.performed_by_id == user.pk
        assert pointer_row.changes == {"parent_id": {"from": tag.pk, "to": None}}
        assert Tag.objects.get(pk=child.pk).parent_id is None

    def test_cascade_is_recorded_outside_an_audited_scope(self, user):
        with _scope(actor=user):
            tag = baker.make("library.Tag", author=user, name="t")
            child = baker.make("library.Tag", author=user, name="child", parent=tag)
        rollback_change(user=user, change_id=_rows(tag, action="create").get().pk)
        assert _rows(child, action="modify").exists()

    def test_cascade_reaching_a_file_owning_row_is_refused(self, user):
        from library.models import Tag, TaggedItem

        recording = baker.make("recordings.Recording", author=user)
        with _scope(actor=user):
            tag = baker.make("library.Tag", author=user, name="t")
            item = baker.make(
                "library.TaggedItem",
                tag=tag,
                content_type=ContentType.objects.get_for_model(recording),
                object_id=str(recording.pk),
            )
        audit.register_rollback_delete_barrier("library.taggeditem")
        try:
            with pytest.raises(RollbackRefused, match="library.taggeditem"):
                rollback_change(user=user, change_id=_rows(tag, action="create").get().pk)
        finally:
            audit._DELETE_BARRIERS.discard("library.taggeditem")
        assert Tag.objects.filter(pk=tag.pk).exists()
        assert TaggedItem.objects.filter(pk=item.pk).exists()
        assert not _rows(tag, action="rollback").exists()

    def test_soft_deletable_and_file_models_are_barriers(self):
        from django.apps import apps

        for label in ("recordings.recording", "media.mediafile", "library.dataset", "recordings.submissionfile"):
            assert audit._is_delete_barrier(apps.get_model(label)), label
        assert not audit._is_delete_barrier(apps.get_model("library.taggeditem"))


@pytest.mark.django_db
class TestPointerRows:
    """0b-06: a delete that repoints a foreign key records the row it repoints, and that row rolls back."""

    def test_set_null_is_recorded_and_restored(self, user, superuser):
        from library.models import Tag

        with _scope(actor=user):
            parent = baker.make("library.Tag", author=user, name="p")
            child = baker.make("library.Tag", author=user, name="c", parent=parent)
            parent_pk = parent.pk
            parent.delete()
        assert Tag.objects.get(pk=child.pk).parent_id is None
        pointer_row = _rows(child, action="modify").get()
        delete_row = ObjectChangeLog.objects.get(
            content_type=pointer_row.content_type, object_id=str(parent_pk), action="delete"
        )
        assert pointer_row.activity_id == delete_row.activity_id

        rollback_change(user=superuser, change_id=delete_row.pk)
        rollback_change(user=user, change_id=pointer_row.pk)
        assert Tag.objects.get(pk=child.pk).parent_id == parent_pk

    def test_nothing_is_recorded_outside_an_audited_scope(self, user):
        parent = baker.make("library.Tag", author=user, name="p")
        child = baker.make("library.Tag", author=user, name="c", parent=parent)
        parent.delete()
        assert not _rows(child).exists()


@pytest.mark.django_db
class TestOneTransaction:
    """0b-08: the restore, the rollback activity and the rollback row are written together or not at all."""

    def test_a_failure_after_the_restore_leaves_nothing(self, user):
        from library.models import Tag

        with _scope(actor=user):
            tag = baker.make("library.Tag", author=user, name="before")
            tag.name = "after"
            tag.save()
        row = _rows(tag, action="modify").get()
        activities = Activity.objects.count()

        with mock.patch.object(audit, "create_chained_change_log", side_effect=RuntimeError("disk full")):
            with pytest.raises(RuntimeError):
                rollback_change(user=user, change_id=row.pk)

        assert Tag.objects.get(pk=tag.pk).name == "after"
        assert Activity.objects.count() == activities
        assert not _rows(tag, action="rollback").exists()


@pytest.mark.django_db
class TestDiffRestore:
    """0b-10: a rollback restores the fields its entry changed and leaves later changes to others standing."""

    def test_older_entry_restores_only_its_own_field(self, user):
        from library.models import Tag

        with _scope(actor=user):
            tag = baker.make("library.Tag", author=user, name="one", description="")
            tag.name = "two"
            tag.save()
            tag.description = "later"
            tag.save()
        name_row = _rows(tag, action="modify").order_by("pk").first()
        assert "description" not in name_row.changes

        rollback_change(user=user, change_id=name_row.pk)

        tag = Tag.objects.get(pk=tag.pk)
        assert (tag.name, tag.description) == ("one", "later")
        assert "description" not in _rows(tag, action="rollback").get().changes

    def test_a_deleted_row_is_recreated_whole(self, user, superuser):
        from library.models import Tag

        with _scope(actor=user):
            tag = baker.make("library.Tag", author=user, name="gone", description="whole")
            pk = tag.pk
            tag.delete()
        rollback_change(user=superuser, change_id=ObjectChangeLog.objects.get(object_id=str(pk), action="delete").pk)
        restored = Tag.objects.get(pk=pk)
        assert (restored.name, restored.description) == ("gone", "whole")

    def test_a_delete_entry_whose_object_exists_again_is_refused(self, user, superuser):
        with _scope(actor=user):
            tag = baker.make("library.Tag", author=user, name="gone")
            pk = tag.pk
            tag.delete()
        delete_row = ObjectChangeLog.objects.get(object_id=str(pk), action="delete")
        rollback_change(user=superuser, change_id=delete_row.pk)
        with pytest.raises(ValueError, match="exists again"):
            rollback_change(user=superuser, change_id=delete_row.pk)


@pytest.mark.django_db
class TestTrashRule:
    """6c-05: only the author or a superuser trashes or untrashes through rollback."""

    def _trashed_dataset(self, owner, grantee):
        with _scope(actor=owner):
            dataset = baker.make("library.Dataset", author=owner, name="d")
            _grant_write(owner, grantee, dataset)
            dataset.deleted_at = timezone.now()
            dataset.save()
        return dataset, _rows(dataset, action="modify").get()

    def test_write_grantee_cannot_undo_the_authors_trash(self, client, make_user):
        from library.models import Dataset

        owner, grantee = make_user(), make_user()
        dataset, trash_row = self._trashed_dataset(owner, grantee)

        assert not can_rollback_change(grantee, trash_row)
        assert trash_row.pk not in rollbackable_change_ids(grantee, [trash_row])
        client.force_login(grantee)
        assert client.post(ROLLBACK_URL.format(trash_row.pk)).status_code == 404
        assert Dataset.objects.get(pk=dataset.pk).deleted_at is not None

    def test_the_author_can(self, make_user):
        from library.models import Dataset

        owner, grantee = make_user(), make_user()
        dataset, trash_row = self._trashed_dataset(owner, grantee)
        assert trash_row.pk in rollbackable_change_ids(owner, [trash_row])
        rollback_change(user=owner, change_id=trash_row.pk)
        assert Dataset.objects.get(pk=dataset.pk).deleted_at is None

    def test_grantee_rolling_back_another_field_keeps_the_trash(self, make_user):
        from library.models import Dataset

        owner, grantee = make_user(), make_user()
        with _scope(actor=owner):
            dataset = baker.make("library.Dataset", author=owner, name="first")
            _grant_write(owner, grantee, dataset)
            dataset.name = "second"
            dataset.save()
            dataset.deleted_at = timezone.now()
            dataset.save()
        rename_row = _rows(dataset, action="modify").order_by("pk").first()
        rollback_change(user=grantee, change_id=rename_row.pk)
        dataset = Dataset.objects.get(pk=dataset.pk)
        assert dataset.name == "first"
        assert dataset.deleted_at is not None


CHANGES_URL = "/api/v1/activity/changes/"


@pytest.mark.django_db
class TestTrashedObjectsInTheChangeLog:
    """The entries of an object in the trash are its author's, as a trashed recording's are."""

    NAMES = {"media.MediaFile": "display_name", "library.Dataset": "name", "library.Collection": "name"}

    @pytest.fixture
    def people(self, make_user):
        return make_user(), make_user()

    def _renamed(self, label, owner, grantee, **fields):
        name = self.NAMES[label]
        with _scope(actor=owner):
            obj = baker.make(label, author=owner, **{name: "first"}, **fields)
            _grant_write(owner, grantee, obj)
            setattr(obj, name, "second")
            obj.save()
        return obj

    def _trash(self, obj):
        with _scope():
            obj.deleted_at = timezone.now()
            obj.save()

    def _listed(self, client, caller):
        client.force_login(caller)
        return {item["id"] for item in client.get(CHANGES_URL).json()["items"]}

    @pytest.mark.parametrize("label", list(NAMES))
    def test_only_the_author_sees_the_entries_of_a_trashed_object(self, client, people, label):
        owner, grantee = people
        obj = self._renamed(label, owner, grantee)
        rename = _rows(obj, action="modify").get()
        assert rename.pk in self._listed(client, grantee)

        self._trash(obj)
        entries = set(_rows(obj).values_list("pk", flat=True))
        assert not entries & self._listed(client, grantee)
        assert client.post(ROLLBACK_URL.format(rename.pk)).status_code == 404
        bulk = client.post(ROLLBACK_URL.format("bulk"), {"change_ids": [rename.pk]}, content_type="application/json")
        assert bulk.status_code == 404
        assert rename.pk in self._listed(client, owner)

    @pytest.mark.parametrize("label", list(NAMES))
    def test_the_entries_stay_hidden_once_the_object_is_purged(self, client, people, label):
        owner, grantee = people
        obj = self._renamed(label, owner, grantee)
        self._trash(obj)
        entries = list(_rows(obj).values_list("pk", flat=True))
        with _scope():
            obj.delete()
        assert not set(entries) & self._listed(client, grantee)
        assert {client.post(ROLLBACK_URL.format(entry)).status_code for entry in entries} == {404}

    def test_an_annotation_on_a_file_stays_hidden_once_the_file_is_purged(self, client, people):
        owner, grantee = people
        media = self._renamed("media.MediaFile", owner, grantee)
        with _scope(actor=grantee):
            event = baker.make(
                "annotations.Event",
                author=grantee,
                target_content_type=ContentType.objects.get_for_model(media),
                target_object_id=str(media.pk),
            )
        entry = _rows(event, action="create").get().pk
        assert entry in self._listed(client, grantee)
        self._trash(media)
        assert entry not in self._listed(client, grantee)
        with _scope():
            media.delete()
        assert entry not in self._listed(client, grantee)

    def test_a_live_file_on_a_trashed_recording_keeps_its_entries(self, client, people):
        # Ruled 2026-12-20: media is its own entity, readable while the recording it hangs off is in the trash.
        owner, grantee = people
        recording = baker.make("recordings.Recording", author=owner)
        content_type = ContentType.objects.get_for_model(recording)
        media = self._renamed(
            "media.MediaFile",
            owner,
            grantee,
            attachment_content_type=content_type,
            attachment_object_id=str(recording.pk),
        )
        self._trash(recording)
        assert _rows(media, action="modify").get().pk in self._listed(client, grantee)


@pytest.mark.django_db
class TestAccountGuards:
    """1-04: no account is deleted, recreated or re-privileged by rollback, and no second factor is touched."""

    def test_user_creation_rollback_is_refused(self, superuser_client, make_user):
        client, superuser = superuser_client
        with _scope(actor=superuser):
            victim = make_user()
        recording = baker.make("recordings.Recording", author=victim)
        response = client.post(ROLLBACK_URL.format(_rows(victim, action="create").get().pk))
        assert response.status_code == 400
        from recordings.models import Recording

        assert Recording.objects.filter(pk=recording.pk).exists()

    @pytest.mark.parametrize("field,old,new", [("is_active", True, False), ("is_superuser", False, True)])
    def test_privilege_and_active_rollbacks_are_refused(self, superuser_client, make_user, field, old, new):
        client, superuser = superuser_client
        account = make_user()
        setattr(account, field, old)
        account.save()
        with _scope(actor=superuser):
            setattr(account, field, new)
            account.save()
        # Rolling the entry back would put the old value back: reactivate, or demote / promote.
        response = client.post(ROLLBACK_URL.format(_rows(account, action="modify").get().pk))
        assert response.status_code == 400
        account.refresh_from_db()
        assert getattr(account, field) == new

    def test_a_name_rollback_still_works(self, superuser_client, make_user):
        client, superuser = superuser_client
        account = make_user(first_name="Before")
        with _scope(actor=superuser):
            account.first_name = "After"
            account.save()
        assert client.post(ROLLBACK_URL.format(_rows(account, action="modify").get().pk)).status_code == 200
        account.refresh_from_db()
        assert account.first_name == "Before"

    def test_second_factor_rollback_is_refused(self, superuser_client, make_user):
        client, superuser = superuser_client
        account = make_user()
        with _scope(actor=account):
            factor = baker.make("user.TwoFactorCredential", user=account)
        assert client.post(ROLLBACK_URL.format(_rows(factor, action="create").get().pk)).status_code == 400
        assert type(factor).objects.filter(pk=factor.pk).exists()


@pytest.mark.django_db
class TestFederationLogs:
    """3a-04: the federation audit log is not copied into the change log, and old copies are scrubbed by the prune."""

    def test_audit_rows_are_not_change_tracked(self, user):
        with _scope(actor=user):
            row = baker.make("federation.FederationAuditLog", status_code=200, remote_user_id="7")
        assert not _rows(row).exists()

    def test_prune_scrubs_copies_past_retention(self, user, settings):
        from federation.models import FederationAuditLog
        from federation.tasks import prune_federation_audit_log

        settings.FEDERATION_AUDIT_RETENTION_DAYS = 30
        row = baker.make(FederationAuditLog, status_code=200, remote_user_id="Jane Doe", peer_url="https://p.test")
        old = timezone.now() - timedelta(days=31)
        FederationAuditLog.objects.filter(pk=row.pk).update(created_at=old)
        # A copy as written before the log was excluded.
        content_type = ContentType.objects.get_for_model(FederationAuditLog)
        audit.create_chained_change_log(
            content_type=content_type,
            object_id=str(row.pk),
            action=ObjectChangeLog.ACTION_CREATE,
            performed_by=None,
            before_state=audit.serialize_instance(row),
            changes=None,
            hash_payload=audit.serialize_instance(row),
            timestamp=old,
            activity=None,
            project="",
        )

        result = prune_federation_audit_log()

        assert result["pruned"] == 1 and result["scrubbed"] == 1
        copy = _rows(row, action="create").get()
        assert copy.erased_at is not None
        assert "Jane Doe" not in str(copy.before_state)
        with pytest.raises(ValueError):
            rollback_change(user=None, change_id=copy.pk)

    def test_peer_trust_and_key_rollbacks_are_refused(self, superuser):
        with _scope(actor=superuser):
            peer = baker.make("federation.FederatedPeer", url="https://peer.test", public_key="a" * 43)
            peer.is_trusted = True
            peer.save()
        with pytest.raises(RollbackRefused):
            rollback_change(user=superuser, change_id=_rows(peer, action="modify").get().pk)
        peer.refresh_from_db()
        assert peer.is_trusted


@pytest.mark.django_db
class TestRecordingStatus:
    """2b-06: a FAILED recording is not rolled back into a status that lifts its hiding."""

    def test_status_rollback_is_refused(self, superuser):
        from recordings.models import Recording

        with _scope(actor=superuser):
            recording = baker.make("recordings.Recording", author=superuser, status=Recording.Status.PROCESSING)
            recording.status = Recording.Status.FAILED
            recording.save()
        with pytest.raises(RollbackRefused):
            rollback_change(user=superuser, change_id=_rows(recording, action="modify").get().pk)
        recording.refresh_from_db()
        assert recording.status == Recording.Status.FAILED


@pytest.mark.django_db
class TestCodeGuard:
    """5c-04: a rollback cannot restore a code its vocabulary refuses now."""

    def test_code_refused_now_is_not_restored(self, superuser):
        from annotations.vocabularies import register_vocabulary, unregister_vocabulary

        allowed = {"A", "B"}

        def validator(value, meta):
            if value not in allowed:
                raise ValueError("not allowed")

        register_vocabulary("test-rb", label="Test", version="1", validator=validator)
        try:
            event = baker.make("annotations.Event")
            with _scope(actor=superuser):
                code = baker.make(
                    "annotations.Code",
                    content_type=ContentType.objects.get_for_model(event),
                    object_id=str(event.pk),
                    standard="test-rb",
                    value="A",
                )
                code.value = "B"
                code.save()
            allowed.discard("A")
            with pytest.raises(RollbackRefused, match="refused by its vocabulary"):
                rollback_change(user=superuser, change_id=_rows(code, action="modify").get().pk)
        finally:
            unregister_vocabulary("test-rb")


@pytest.mark.django_db
class TestDedicatedGroupGuard:
    """6a-07: a revoked grant is not restored onto a group a feature has since taken over."""

    def test_grant_to_a_now_dedicated_group_is_not_recreated(self, superuser, user):
        from django.contrib.auth.models import Group

        from user import dedicated_groups

        group = Group.objects.create(name="later-owned")
        recording = baker.make("recordings.Recording", author=user)
        with _scope(actor=superuser):
            grant = AccessRight.objects.create(
                content_type=ContentType.objects.get_for_model(recording),
                object_id=str(recording.pk),
                access_giver=user,
                access_target_group=group,
                can_read=True,
            )
            grant_pk = grant.pk
            grant.delete()
        delete_row = ObjectChangeLog.objects.get(
            content_type=ContentType.objects.get_for_model(AccessRight), object_id=str(grant_pk), action="delete"
        )
        owner = dedicated_groups.DedicatedGroup(kind="test_owner", object_hash="h", name="n")
        dedicated_groups.register_dedicated_group_resolver("test_owner", lambda ids: {group.pk: owner})
        try:
            with pytest.raises(RollbackRefused, match="feature owns"):
                rollback_change(user=superuser, change_id=delete_row.pk)
        finally:
            dedicated_groups._RESOLVERS.pop("test_owner", None)
        assert not AccessRight.objects.filter(pk=grant_pk).exists()


@pytest.mark.django_db
def test_a_file_owning_object_is_not_hard_deleted_by_its_creation_rollback(user):
    from library.models import Tag

    with _scope(actor=user):
        tag = baker.make("library.Tag", author=user, name="t")
    audit.register_rollback_delete_barrier("library.tag")
    try:
        with pytest.raises(RollbackRefused, match="library.tag"):
            rollback_change(user=user, change_id=_rows(tag, action="create").get().pk)
    finally:
        audit._DELETE_BARRIERS.discard("library.tag")
    assert Tag.objects.filter(pk=tag.pk).exists()


@pytest.mark.django_db
class TestRollbackRowsVerify:
    """A rollback that deletes or recreates a row writes a ROLLBACK row that verifies, and it rolls back in turn."""

    def test_delete_and_recreate_rows_verify_and_undo(self, user, superuser):
        from library.models import Tag

        with _scope(actor=user):
            # A null column (parent_id) is what the old recreate payload got wrong.
            tag = baker.make("library.Tag", author=user, name="t", parent=None)
        pk = tag.pk
        rollback_change(user=user, change_id=_rows(tag, action="create").get().pk)
        delete_row = ObjectChangeLog.objects.get(object_id=str(pk), action="rollback", content_type__model="tag")
        assert audit.verify_change_hash(delete_row)

        rollback_change(user=superuser, change_id=delete_row.pk)
        assert Tag.objects.filter(pk=pk).exists()
        recreate_row = ObjectChangeLog.objects.filter(object_id=str(pk), action="rollback").latest("pk")
        assert audit.verify_change_hash(recreate_row)
        assert audit.rollback_deletes(recreate_row)
        assert audit.verify_chain(recreate_row.content_type).ok

        # Undoing the recreation deletes the row again.
        rollback_change(user=superuser, change_id=recreate_row.pk)
        assert not Tag.objects.filter(pk=pk).exists()

    def test_rows_written_in_the_old_shape_verify(self, user):
        tag = baker.make("library.Tag", author=user, name="t")
        content_type = ContentType.objects.get_for_model(tag)
        state = audit.serialize_instance(tag)
        deleted = audit.create_chained_change_log(
            content_type=content_type,
            object_id=str(tag.pk),
            action=ObjectChangeLog.ACTION_ROLLBACK,
            performed_by=user,
            before_state=state,
            changes=audit.diff_states(state, {}),
            hash_payload={},
            timestamp=timezone.now(),
            activity=None,
            project="",
        )
        recreated = audit.create_chained_change_log(
            content_type=content_type,
            object_id=str(tag.pk),
            action=ObjectChangeLog.ACTION_ROLLBACK,
            performed_by=user,
            before_state={},
            changes=audit.diff_states({}, state),
            hash_payload=state,
            timestamp=timezone.now(),
            activity=None,
            project="",
        )
        assert audit.verify_change_hash(deleted)
        assert audit.verify_change_hash(recreated)
        # The old shape is a function of the sealed columns: a changed column still fails.
        recreated.changes = {**recreated.changes, "name": {"from": None, "to": "forged"}}
        assert not audit.verify_change_hash(recreated)

    def test_write_grantee_cannot_undo_a_recreation(self, make_user, superuser):
        owner, grantee = make_user(), make_user()
        with _scope(actor=owner):
            tag = baker.make("library.Tag", author=owner, name="t")
            pk = tag.pk
            tag.delete()
        rollback_change(
            user=superuser,
            change_id=ObjectChangeLog.objects.get(object_id=str(pk), action="delete", content_type__model="tag").pk,
        )
        from library.models import Tag

        _grant_write(owner, grantee, Tag.objects.get(pk=pk))
        recreate_row = ObjectChangeLog.objects.get(object_id=str(pk), action="rollback", content_type__model="tag")
        assert not can_rollback_change(grantee, recreate_row)
        with pytest.raises(PermissionError):
            rollback_change(user=grantee, change_id=recreate_row.pk)


@pytest.mark.django_db
class TestDanglingPointer:
    """A pointer row whose target is still deleted is refused, not a 500."""

    def test_pointer_rollback_waits_for_the_parent(self, client, user, superuser):
        from library.models import Tag

        with _scope(actor=user):
            parent = baker.make("library.Tag", author=user, name="p")
            child = baker.make("library.Tag", author=user, name="c", parent=parent)
            parent_pk = parent.pk
            parent.delete()
        pointer_row = _rows(child, action="modify").get()
        assert not can_rollback_change(user, pointer_row)
        assert pointer_row.pk not in rollbackable_change_ids(user, [pointer_row])
        client.force_login(user)
        response = client.post(ROLLBACK_URL.format(pointer_row.pk))
        assert response.status_code == 400
        assert "restore that row first" in response.json()["detail"]

        delete_row = ObjectChangeLog.objects.get(
            content_type=pointer_row.content_type, object_id=str(parent_pk), action="delete"
        )
        rollback_change(user=superuser, change_id=delete_row.pk)
        assert can_rollback_change(user, pointer_row)
        rollback_change(user=user, change_id=pointer_row.pk)
        assert Tag.objects.get(pk=child.pk).parent_id == parent_pk


@pytest.mark.django_db
def test_group_creation_rollback_with_members_is_refused(superuser, make_user):
    from django.contrib.auth.models import Group

    member = make_user()
    with _scope(actor=superuser):
        group = Group.objects.create(name="team")
    member.groups.add(group)
    with pytest.raises(RollbackRefused, match="user_groups"):
        rollback_change(user=superuser, change_id=_rows(group, action="create").get().pk)
    assert Group.objects.filter(pk=group.pk).exists()
    assert member.groups.filter(pk=group.pk).exists()


@pytest.mark.django_db
class TestBulkCascadeRestore:
    """A bulk call restores a cascade delete in any order; references are checked after its last entry."""

    def _deleted_cascade(self, user):
        recordings = baker.make("recordings.Recording", author=user, _quantity=2)
        with _scope(actor=user):
            tag = baker.make("library.Tag", author=user, name="t")
            child = baker.make("library.Tag", author=user, name="c", parent=tag)
            items = [
                baker.make(
                    "library.TaggedItem",
                    tag=tag,
                    content_type=ContentType.objects.get_for_model(recording),
                    object_id=str(recording.pk),
                )
                for recording in recordings
            ]
        with _scope(actor=user):
            tag_pk = tag.pk
            tag.delete()
        activity_id = _rows(child, action="modify").get().activity_id
        entries = list(ObjectChangeLog.objects.filter(activity_id=activity_id).order_by("pk"))
        return tag_pk, child, items, entries

    @pytest.mark.parametrize("order", ["as_listed", "reversed"])
    def test_bulk_restores_the_cascade_in_any_order(self, superuser_client, user, order):
        from conftest import post_json
        from library.models import Tag, TaggedItem

        client, _superuser = superuser_client
        tag_pk, child, items, entries = self._deleted_cascade(user)
        ids = [entry.pk for entry in entries]
        if order == "reversed":
            ids.reverse()
        response = post_json(client, "/api/v1/activity/rollback/bulk", {"change_ids": ids})
        assert response.status_code == 200, response.content
        assert Tag.objects.filter(pk=tag_pk).exists()
        assert TaggedItem.objects.filter(pk__in=[item.pk for item in items]).count() == 2
        assert Tag.objects.get(pk=child.pk).parent_id == tag_pk

    def test_bulk_without_the_parent_is_refused_and_writes_nothing(self, superuser_client, user):
        from conftest import post_json
        from library.models import Tag

        client, _superuser = superuser_client
        tag_pk, child, items, entries = self._deleted_cascade(user)
        pointer_only = [entry.pk for entry in entries if entry.action == "modify"]
        response = post_json(client, "/api/v1/activity/rollback/bulk", {"change_ids": pointer_only})
        assert response.status_code == 400
        assert Tag.objects.get(pk=child.pk).parent_id is None
