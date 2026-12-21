"""The v4 audit hash, the v3 erased seal and the unkeyed-row floor (S-H8: 0b-01, 0b-02, 0b-12, 0b-17).

Each class turns one review PoC around: what a database writer without the key could rewrite while every check
passed now fails verification, or is refused.
"""

from datetime import timedelta

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.utils import timezone
from model_bakery import baker

from activity.audit import (
    ChangeHashMismatch,
    RollbackRefused,
    compute_audit_hash,
    compute_erased_hash,
    hash_payload_state,
    rollback_change,
    verify_chain,
    verify_change_hash,
)
from activity.checks import check_activity_hash_keys
from activity.erasure import RowScrub, scrub_rows
from activity.integrity_check import run_integrity_check
from activity.models import Activity, ObjectChangeLog
from activity.system_activity import with_system_activity


def _scope(actor=None):
    return with_system_activity("review.poc", interface=Activity.Interface.COMMAND, actor=actor)


def _tag_rows(user, *names):
    """A tag created as names[0] and renamed through the rest, inside an audited scope."""
    with _scope(actor=user):
        tag = baker.make("library.Tag", author=user, name=names[0])
        for name in names[1:]:
            tag.name = name
            tag.save()
    return tag


def _rows(tag):
    return ObjectChangeLog.objects.filter(content_type__model="tag", object_id=str(tag.pk)).order_by("pk")


def _check_ids(settings_obj=None):
    return [message.id for message in check_activity_hash_keys(None)]


@pytest.mark.django_db
class TestV4CoversWhatRollbackRestores:
    def test_new_rows_are_v4(self, user):
        tag = _tag_rows(user, "a", "b")
        assert {row.hash_algorithm for row in _rows(tag)} == {"v4"}
        assert all(verify_change_hash(row) for row in _rows(tag))

    def test_a_rewritten_delete_snapshot_fails_and_is_not_restored(self, user, superuser):
        with _scope(actor=user):
            tag = baker.make("library.Tag", author=user, name="genuine")
            tag_pk = tag.pk
            tag.delete()
        row = ObjectChangeLog.objects.get(content_type__model="tag", object_id=str(tag_pk), action="delete")
        ObjectChangeLog.objects.filter(pk=row.pk).update(before_state={**row.before_state, "name": "attacker-chosen"})
        row.refresh_from_db()

        assert not verify_change_hash(row)
        assert not verify_chain(row.content_type).ok
        with pytest.raises(ChangeHashMismatch):
            rollback_change(user=superuser, change_id=row.pk)

    def test_a_rewritten_from_value_fails(self, user):
        tag = _tag_rows(user, "before", "after")
        row = _rows(tag).get(action="modify")
        ObjectChangeLog.objects.filter(pk=row.pk).update(
            before_state={**row.before_state, "name": "forged-before"},
            changes={**row.changes, "name": {"from": "forged-before", "to": "after"}},
        )
        row.refresh_from_db()
        assert not verify_change_hash(row)

    @pytest.mark.parametrize("field,value", [("project", "other"), ("activity_id", None)])
    def test_the_request_and_project_a_row_belongs_to_are_sealed(self, user, field, value):
        tag = _tag_rows(user, "a")
        row = _rows(tag).get()
        assert row.activity_id is not None
        ObjectChangeLog.objects.filter(pk=row.pk).update(**{field: value})
        row.refresh_from_db()
        assert not verify_change_hash(row)

    def test_a_v3_row_still_verifies_without_its_before_state_covered(self, user):
        tag = _tag_rows(user, "a")
        ct = ContentType.objects.get(app_label="library", model="tag")
        now = timezone.now()
        state = {"name": "legacy"}
        row = ObjectChangeLog.objects.create(
            content_type=ct,
            object_id=str(tag.pk),
            action="create",
            performed_by=user,
            before_state=state,
            changes=None,
            hash_algorithm="v3",
            hash_key_version=1,
            prev_hash="p" * 32,
            after_hash=compute_audit_hash(
                state,
                performed_by_id=user.pk,
                content_type_id=ct.pk,
                object_id=str(tag.pk),
                action="create",
                timestamp=now.isoformat(),
                algorithm="v3",
                hash_key_version=1,
                prev_hash="p" * 32,
            ),
            created_at=now,
        )
        assert verify_change_hash(row)


@pytest.mark.django_db
class TestRestoreTargetsTheRowsObject:
    def test_a_snapshot_naming_another_object_is_refused(self, user, superuser):
        """Even with a valid hash: a restore goes to the change row's object, which the permission was checked on."""
        victim = baker.make("library.Tag", author=user, name="victim")
        with _scope(actor=user):
            tag = baker.make("library.Tag", author=user, name="mine")
            tag.name = "renamed"
            tag.save()
        row = _rows(tag).get(action="modify")
        assert row.before_state["id"] == tag.pk
        # A writer holding the key could re-hash; the restore must still not reach the victim.
        row.before_state = {**row.before_state, "id": victim.pk}
        row.after_hash = compute_audit_hash(
            hash_payload_state(row.action, row.before_state, row.changes),
            performed_by_id=row.performed_by_id,
            content_type_id=row.content_type_id,
            object_id=row.object_id,
            action=row.action,
            timestamp=row.created_at.isoformat(),
            algorithm=row.hash_algorithm,
            hash_key_version=row.hash_key_version,
            prev_hash=row.prev_hash,
            before_state=row.before_state,
            changes=row.changes,
            activity_id=row.activity_id,
            project=row.project,
        )
        row.save(update_fields=["before_state", "after_hash"])
        assert verify_change_hash(row)

        with pytest.raises(RollbackRefused):
            rollback_change(user=superuser, change_id=row.pk)
        victim.refresh_from_db()
        assert victim.name == "victim"


def _forge_v1_seal(row, **overrides):
    erased_at = timezone.now()
    before = overrides.get("before_state", row.before_state)
    changes = overrides.get("changes", row.changes)
    seal = compute_erased_hash(
        before_state=before,
        changes=changes,
        after_hash=row.after_hash,
        content_type_id=row.content_type_id,
        object_id=row.object_id,
        action=row.action,
        erased_at=erased_at.isoformat(),
        algorithm="v1",
        hash_key_version=None,
    )
    ObjectChangeLog.objects.filter(pk=row.pk).update(
        before_state=before,
        changes=changes,
        erased_at=erased_at,
        erased_hash=seal,
        erased_hash_algorithm="v1",
        erased_hash_key_version=None,
        **{key: value for key, value in overrides.items() if key not in ("before_state", "changes")},
    )
    row.refresh_from_db()
    return row


@pytest.mark.django_db
class TestUnkeyedFloor:
    def test_an_unkeyed_seal_past_the_floor_fails(self, user, make_user, settings):
        tag = _tag_rows(user, "a", "b", "c")
        target = _forge_v1_seal(
            list(_rows(tag))[1],
            before_state={"name": "nothing-to-see"},
            changes={},
            performed_by=make_user(),
            created_at=timezone.now() - timedelta(days=400),
        )
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = None
        assert verify_change_hash(target), "without a floor an unkeyed seal verifies, as before"

        settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0
        assert not verify_change_hash(target)
        assert not verify_chain(target.content_type).ok

    def test_a_shard_rewritten_as_v1_is_walked_and_fails(self, user, settings):
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0
        tag = _tag_rows(user, "a", "b")
        ct = ContentType.objects.get(app_label="library", model="tag")
        for row in ObjectChangeLog.objects.filter(content_type=ct):
            new_hash = compute_audit_hash(
                hash_payload_state(row.action, row.before_state, row.changes),
                performed_by_id=row.performed_by_id,
                content_type_id=row.content_type_id,
                object_id=row.object_id,
                action=row.action,
                timestamp=row.created_at.isoformat(),
                algorithm="v1",
            )
            ObjectChangeLog.objects.filter(pk=row.pk).update(
                hash_algorithm="v1", hash_key_version=None, prev_hash="", sequence_no=None, after_hash=new_hash
            )
        assert not ObjectChangeLog.objects.filter(content_type=ct, sequence_no__isnull=False).exists()

        summary = run_integrity_check(derived_window_days=0)
        assert summary["unchained_failures"] == _rows(tag).count()
        assert summary["unchained_rows_checked"] >= _rows(tag).count()

    def test_a_row_at_or_below_the_floor_verifies(self, user, settings):
        ct = ContentType.objects.get(app_label="library", model="tag")
        now = timezone.now()
        row = ObjectChangeLog.objects.create(
            content_type=ct,
            object_id="1",
            action="create",
            performed_by=user,
            before_state={"name": "legacy"},
            changes=None,
            hash_algorithm="v1",
            after_hash=compute_audit_hash(
                {"name": "legacy"},
                performed_by_id=user.pk,
                content_type_id=ct.pk,
                object_id="1",
                action="create",
                timestamp=now.isoformat(),
                algorithm="v1",
            ),
            created_at=now,
        )
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = row.pk
        assert verify_change_hash(row)
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = row.pk - 1
        assert not verify_change_hash(row)

    def test_the_floor_does_not_apply_without_a_key(self, user, settings):
        settings.ACTIVITY_HASH_KEYS = {}
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0
        tag = _tag_rows(user, "a")
        row = _rows(tag).get()
        assert row.hash_algorithm == "v1"
        assert verify_change_hash(row)

    def test_the_command_prints_the_highest_unkeyed_id(self, user, settings, capsys):
        call_command("audit_unkeyed_floor")
        assert "ACTIVITY_HASH_UNKEYED_THROUGH=0" in capsys.readouterr().out

        settings.ACTIVITY_HASH_KEYS = {}
        tag = _tag_rows(user, "a")
        legacy = _rows(tag).get()
        call_command("audit_unkeyed_floor")
        assert f"ACTIVITY_HASH_UNKEYED_THROUGH={legacy.pk}" in capsys.readouterr().out

    def test_an_unset_floor_is_reported(self, settings):
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = None
        assert "activity.W001" in _check_ids()
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0
        assert "activity.W001" not in _check_ids()


@pytest.mark.django_db
class TestErasedSealCoversTheWholeRow:
    def _erased(self, user):
        tag = _tag_rows(user, "a", "b")
        row = _rows(tag).get(action="modify")
        scrub_rows([RowScrub("library.tag", [str(tag.pk)], ["name"])], reason="test_scrub")
        row.refresh_from_db()
        assert row.erased_at is not None
        assert row.erased_hash_algorithm == "v3"
        assert verify_change_hash(row)
        return row

    @pytest.mark.parametrize(
        "field,value",
        [
            ("created_at", timezone.now() - timedelta(days=400)),
            ("activity_id", None),
            ("project", "other"),
            ("extra_payload", {"forged": "1"}),
        ],
    )
    def test_an_edited_field_of_an_erased_row_fails(self, user, field, value):
        row = self._erased(user)
        ObjectChangeLog.objects.filter(pk=row.pk).update(**{field: value})
        row.refresh_from_db()
        assert not verify_change_hash(row)

    def test_an_edited_performer_of_an_erased_row_fails(self, user, make_user):
        row = self._erased(user)
        ObjectChangeLog.objects.filter(pk=row.pk).update(performed_by=make_user())
        row.refresh_from_db()
        assert not verify_change_hash(row)

    def test_a_v2_seal_still_verifies(self, user):
        tag = _tag_rows(user, "a")
        row = _rows(tag).get()
        erased_at = timezone.now()
        seal = compute_erased_hash(
            before_state=row.before_state,
            changes=row.changes,
            after_hash=row.after_hash,
            content_type_id=row.content_type_id,
            object_id=row.object_id,
            action=row.action,
            erased_at=erased_at.isoformat(),
            algorithm="v2",
            hash_key_version=1,
        )
        ObjectChangeLog.objects.filter(pk=row.pk).update(
            erased_at=erased_at, erased_hash=seal, erased_hash_algorithm="v2", erased_hash_key_version=1
        )
        row.refresh_from_db()
        assert verify_change_hash(row)


@pytest.mark.django_db
class TestOneBadShardDoesNotStopTheCheck:
    def test_an_unknown_algorithm_fails_verification_and_the_walk_goes_on(self, user):
        tag = _tag_rows(user, "a")
        row = _rows(tag).get()
        ObjectChangeLog.objects.filter(pk=row.pk).update(erased_at=timezone.now(), erased_hash_algorithm="zz")
        row.refresh_from_db()
        assert verify_change_hash(row) is False

        summary = run_integrity_check(derived_window_days=0)
        assert summary["chain_breaks"] >= 1

    def test_a_non_ascii_stored_hash_fails_without_raising(self, user):
        tag = _tag_rows(user, "a")
        row = _rows(tag).get()
        ObjectChangeLog.objects.filter(pk=row.pk).update(after_hash="ä" * 32)
        row.refresh_from_db()
        assert verify_change_hash(row) is False

    def test_an_error_in_one_shard_is_reported_and_others_are_walked(self, user, monkeypatch, caplog):
        _tag_rows(user, "a")
        with _scope(actor=user):
            baker.make("library.Collection", author=user)
        from activity import integrity_check

        real = integrity_check.verify_chain

        def flaky(ct):
            if ct.model == "tag":
                raise RuntimeError("boom")
            return real(ct)

        monkeypatch.setattr(integrity_check, "verify_chain", flaky)
        with caplog.at_level("WARNING", logger="epicurrents.security"):
            summary = run_integrity_check(derived_window_days=0)
        assert summary["verification_errors"] == 1
        assert summary["chains_checked"] >= 1
        assert any(getattr(r, "security_event_type", None) == "audit.verification_error" for r in caplog.records)


class TestKeyLength:
    def test_a_short_current_key_is_reported(self, settings):
        settings.ACTIVITY_HASH_KEYS = {1: b"k" * 16, 2: b"k" * 32}
        settings.ACTIVITY_HASH_KEY_CURRENT = 1
        assert "activity.W002" in _check_ids()
        settings.ACTIVITY_HASH_KEY_CURRENT = 2
        assert "activity.W002" not in _check_ids()

    def test_production_refuses_to_boot_with_a_short_current_key(self, settings, monkeypatch):
        from django.apps import apps

        monkeypatch.setenv("DJANGO_MODE", "production")
        monkeypatch.setattr("sys.argv", ["gunicorn"])
        settings.ACTIVITY_HASH_KEYS = {1: b"k" * 16}
        settings.ACTIVITY_HASH_KEY_CURRENT = 1
        with pytest.raises(ImproperlyConfigured):
            apps.get_app_config("epicurrents")._guard_activity_hash_key()
        settings.ACTIVITY_HASH_KEYS = {1: b"k" * 32}
        apps.get_app_config("epicurrents")._guard_activity_hash_key()
