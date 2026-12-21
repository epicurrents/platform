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
            sequence_no=1,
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
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = None
        call_command("seal_audit_history")
        row.refresh_from_db()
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


def _v3_copy(row, **state):
    """Rewrite *row* in place as a valid v3 row (keyed, chained) carrying *state*, as rows before this release were."""
    before = {**row.before_state, **state}
    after_hash = compute_audit_hash(
        hash_payload_state(row.action, before, row.changes),
        performed_by_id=row.performed_by_id,
        content_type_id=row.content_type_id,
        object_id=row.object_id,
        action=row.action,
        timestamp=row.created_at.isoformat(),
        algorithm="v3",
        hash_key_version=row.hash_key_version,
        prev_hash=row.prev_hash,
    )
    ObjectChangeLog.objects.filter(pk=row.pk).update(before_state=before, hash_algorithm="v3", after_hash=after_hash)
    row.refresh_from_db()
    return row


@pytest.mark.django_db
class TestOlderRowsRollBackOnlyOnceSealed:
    """The upgrade order is: seal the history with no floor set, then set the floor."""

    @pytest.fixture(autouse=True)
    def _no_floor_yet(self, settings):
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = None
        self.settings = settings

    def _close(self):
        self.settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0

    def _v3_delete(self, user):
        with _scope(actor=user):
            tag = baker.make("library.Tag", author=user, name="genuine")
            tag_pk = tag.pk
            tag.delete()
        row = ObjectChangeLog.objects.get(content_type__model="tag", object_id=str(tag_pk), action="delete")
        return _v3_copy(row)

    def _v1_erased(self, user):
        """A row erased under the unkeyed seal, as an erasure before keyed seals left it."""
        from activity.audit import compute_erased_hash

        tag = _tag_rows(user, "a", "b")
        row = _rows(tag).get(action="modify")
        _v3_copy(row)
        row.refresh_from_db()
        erased_at = timezone.now()
        state = {**row.before_state, "name": "<erased>"}
        erased_hash = compute_erased_hash(
            before_state=state,
            changes=row.changes,
            after_hash=row.after_hash,
            content_type_id=row.content_type_id,
            object_id=row.object_id,
            action=row.action,
            erased_at=erased_at.isoformat(),
            algorithm="v1",
            hash_key_version=None,
            performed_by_id=row.performed_by_id,
            timestamp=row.created_at.isoformat(),
            activity_id=row.activity_id,
            project=row.project,
            extra_payload=row.extra_payload,
        )
        ObjectChangeLog.objects.filter(pk=row.pk).update(
            before_state=state, erased_at=erased_at, erased_hash=erased_hash, erased_hash_algorithm="v1"
        )
        row.refresh_from_db()
        return row

    def test_an_unsealed_v3_row_fails_and_is_refused_once_the_floor_is_set(self, user, superuser):
        from activity.audit import can_rollback_change, rollbackable_change_ids

        row = self._v3_delete(user)
        assert verify_change_hash(row)
        self._close()
        assert not verify_change_hash(row)
        assert not can_rollback_change(superuser, row)
        assert row.pk not in rollbackable_change_ids(superuser, [row])
        with pytest.raises(RollbackRefused):
            rollback_change(user=superuser, change_id=row.pk)

    def test_a_sealed_v3_row_rolls_back_and_a_later_rewrite_fails(self, user, superuser):
        row = self._v3_delete(user)
        call_command("seal_audit_history")
        self._close()
        row.refresh_from_db()
        assert row.legacy_seal
        assert verify_change_hash(row)

        ObjectChangeLog.objects.filter(pk=row.pk).update(before_state={**row.before_state, "name": "forged"})
        forged = ObjectChangeLog.objects.get(pk=row.pk)
        assert not verify_change_hash(forged)
        with pytest.raises(ChangeHashMismatch):
            rollback_change(user=superuser, change_id=row.pk)

        ObjectChangeLog.objects.filter(pk=row.pk).update(before_state=row.before_state)
        restored = rollback_change(user=superuser, change_id=row.pk)
        assert restored.name == "genuine"

    def test_a_stripped_seal_fails_and_a_second_run_does_not_launder_it(self, user, superuser):
        row = self._v3_delete(user)
        call_command("seal_audit_history")
        self._close()
        ObjectChangeLog.objects.filter(pk=row.pk).update(
            before_state={**row.before_state, "name": "forged"}, legacy_seal="", legacy_seal_key_version=None
        )
        row.refresh_from_db()
        assert not verify_change_hash(row)
        assert run_integrity_check()["chain_breaks"] + run_integrity_check()["unchained_failures"] > 0

        call_command("seal_audit_history")
        row.refresh_from_db()
        assert row.legacy_seal == ""
        with pytest.raises((RollbackRefused, ChangeHashMismatch)):
            rollback_change(user=superuser, change_id=row.pk)

    def test_a_sealed_row_rewritten_as_erased_under_v1_fails(self, user):
        from activity.audit import compute_erased_hash

        row = self._v3_delete(user)
        call_command("seal_audit_history")
        self.settings.ACTIVITY_HASH_UNKEYED_THROUGH = row.pk
        row.refresh_from_db()
        erased_at = timezone.now()
        forged = {**row.before_state, "name": "forged"}
        ObjectChangeLog.objects.filter(pk=row.pk).update(
            before_state=forged,
            erased_at=erased_at,
            erased_hash_algorithm="v1",
            erased_hash=compute_erased_hash(
                before_state=forged,
                changes=row.changes,
                after_hash=row.after_hash,
                content_type_id=row.content_type_id,
                object_id=row.object_id,
                action=row.action,
                erased_at=erased_at.isoformat(),
                algorithm="v1",
                hash_key_version=None,
                performed_by_id=row.performed_by_id,
                timestamp=row.created_at.isoformat(),
                activity_id=row.activity_id,
                project=row.project,
                extra_payload=row.extra_payload,
            ),
        )
        row.refresh_from_db()
        assert not verify_change_hash(row)

    def test_an_erasure_from_before_the_upgrade_is_sealed_and_still_verifies(self, user):
        row = self._v1_erased(user)
        assert verify_change_hash(row)
        call_command("seal_audit_history")
        self.settings.ACTIVITY_HASH_UNKEYED_THROUGH = row.pk
        row.refresh_from_db()
        assert row.legacy_seal
        assert verify_change_hash(row)

    def test_an_unsealed_v1_erasure_fails_once_the_floor_is_set(self, user):
        row = self._v1_erased(user)
        self.settings.ACTIVITY_HASH_UNKEYED_THROUGH = row.pk
        assert not verify_change_hash(row)

    def test_with_the_floor_set_nothing_is_sealed(self, user, capsys):
        row = self._v3_delete(user)
        self._close()
        call_command("seal_audit_history")
        row.refresh_from_db()
        assert row.legacy_seal == ""
        assert "remove the floor" in capsys.readouterr().out

    def test_a_seal_without_its_key_version_fails(self, user):
        row = self._v3_delete(user)
        call_command("seal_audit_history")
        ObjectChangeLog.objects.filter(pk=row.pk).update(legacy_seal_key_version=None)
        row.refresh_from_db()
        assert not verify_change_hash(row)

    def test_a_row_that_fails_is_not_sealed(self, user):
        row = self._v3_delete(user)
        ObjectChangeLog.objects.filter(pk=row.pk).update(performed_by=None)
        call_command("seal_audit_history")
        row.refresh_from_db()
        assert row.legacy_seal == ""

    def test_a_v1_row_below_the_floor_is_refused_until_sealed(self, user, superuser):
        tag = baker.make("library.Tag", author=user, name="live")
        ct = ContentType.objects.get(app_label="library", model="tag")
        now = timezone.now()
        state = {"id": tag.pk, "name": "earlier", "author_id": user.pk}
        changes = {"name": {"from": "earlier", "to": "live"}}
        row = ObjectChangeLog.objects.create(
            content_type=ct,
            object_id=str(tag.pk),
            action="modify",
            performed_by=user,
            before_state=state,
            changes=changes,
            hash_algorithm="v1",
            after_hash=compute_audit_hash(
                hash_payload_state("modify", state, changes),
                performed_by_id=user.pk,
                content_type_id=ct.pk,
                object_id=str(tag.pk),
                action="modify",
                timestamp=now.isoformat(),
                algorithm="v1",
            ),
            created_at=now,
        )
        self.settings.ACTIVITY_HASH_UNKEYED_THROUGH = row.pk
        assert not verify_change_hash(row)
        with pytest.raises((RollbackRefused, ChangeHashMismatch)):
            rollback_change(user=superuser, change_id=row.pk)
        tag.refresh_from_db()
        assert tag.name == "live"

        self.settings.ACTIVITY_HASH_UNKEYED_THROUGH = None
        call_command("seal_audit_history")
        self.settings.ACTIVITY_HASH_UNKEYED_THROUGH = row.pk
        row.refresh_from_db()
        assert verify_change_hash(row)
        assert rollback_change(user=superuser, change_id=row.pk).name == "earlier"

    def test_without_a_floor_an_unsealed_v3_row_still_rolls_back(self, user, superuser):
        row = self._v3_delete(user)
        assert rollback_change(user=superuser, change_id=row.pk).name == "genuine"

    def test_without_a_key_v1_rows_still_roll_back(self, user, settings):
        settings.ACTIVITY_HASH_KEYS = {}
        tag = _tag_rows(user, "a", "b")
        row = _rows(tag).get(action="modify")
        assert row.hash_algorithm == "v1"
        assert rollback_change(user=user, change_id=row.pk).name == "a"


@pytest.mark.django_db
class TestErasureDoesNotLaunderATamperedRow:
    def test_a_rewritten_row_is_scrubbed_but_left_unsealed(self, user, make_user, caplog):
        tag = _tag_rows(user, "a", "b")
        row = _rows(tag).get(action="modify")
        ObjectChangeLog.objects.filter(pk=row.pk).update(performed_by=make_user())
        with caplog.at_level("WARNING", logger="epicurrents.security"):
            scrub_rows([RowScrub("library.tag", [str(tag.pk)], ["name"])], reason="test_scrub")
        row.refresh_from_db()
        assert row.erased_at is not None
        assert row.before_state.get("name") == "<erased>"
        assert row.erased_hash == ""
        assert not verify_change_hash(row)
        assert any(getattr(r, "security_event_type", None) == "audit.hash_verification_failed" for r in caplog.records)

    def test_erasing_an_account_seals_the_rows_it_performed(self, make_user):
        from activity.erasure import erase_subject

        subject = make_user()
        with _scope(actor=subject):
            subject.first_name = "Renamed"
            subject.save()
        pk = subject.pk
        subject.delete()
        erase_subject(pk)
        rows = ObjectChangeLog.objects.filter(content_type__model="user", object_id=str(pk), erased_at__isnull=False)
        assert rows.exists()
        assert all(row.erased_hash and verify_change_hash(row) for row in rows)


@pytest.mark.django_db
class TestMoreTamperShapes:
    @pytest.mark.parametrize(
        "field,value", [("changes", [1]), ("changes", {"name": "x"}), ("before_state", 5), ("before_state", [1, 2])]
    )
    def test_a_malformed_state_column_fails_without_raising(self, user, field, value):
        tag = _tag_rows(user, "a", "b")
        row = _rows(tag).get(action="modify")
        ObjectChangeLog.objects.filter(pk=row.pk).update(**{field: value})
        row.refresh_from_db()
        assert verify_change_hash(row) is False
        summary = run_integrity_check(derived_window_days=0)
        assert summary["verification_errors"] == 0
        assert summary["chain_breaks"] >= 1

    def test_a_chained_row_outside_its_chain_fails(self, user):
        tag = _tag_rows(user, "a", "b")
        tail = _rows(tag).last()
        ObjectChangeLog.objects.filter(pk=tail.pk).update(sequence_no=None)
        tail.refresh_from_db()
        assert not verify_change_hash(tail)
        assert run_integrity_check(derived_window_days=0)["unchained_failures"] >= 1

    def test_a_missing_key_on_one_row_does_not_hide_the_shard(self, user):
        tag = _tag_rows(user, "a", "b", "c")
        rows = list(_rows(tag))
        ObjectChangeLog.objects.filter(pk=rows[0].pk).update(hash_key_version=999)
        ObjectChangeLog.objects.filter(pk=rows[2].pk).update(before_state={"name": "forged"})
        result = verify_chain(rows[0].content_type)
        assert result.key_missing_rows == 1
        assert result.rows_checked == 3
        summary = run_integrity_check(derived_window_days=0)
        assert summary["key_missing"] == 1
        assert summary["chains_checked"] >= 1
        assert summary["chain_breaks"] >= 2


@pytest.mark.django_db
class TestNumbersSurviveAJsonbRoundTrip:
    def test_integral_and_negative_zero_floats_hash_as_jsonb_returns_them(self):
        from activity.audit import _canonical_numbers

        written = {"a": 1e16, "b": -0.0, "c": [1.23e17, 2.0], "d": 0.5, "e": True}
        read_back = {"a": 10000000000000000, "b": 0.0, "c": [123000000000000000, 2], "d": 0.5, "e": True}
        assert _canonical_numbers(written) == _canonical_numbers(read_back)
        assert _canonical_numbers(written)["e"] is True

    @pytest.mark.parametrize(
        ("value", "jsonb_returns"),
        [
            (1e23, 100000000000000000000000),
            (float(2**63), 9223372036854776000),
            (1.5e300, int("15" + "0" * 299)),
            (5e-324, 5e-324),
            (0.1, 0.1),
        ],
    )
    def test_large_floats_hash_as_their_decimal_spelling(self, value, jsonb_returns):
        from activity.audit import _canonical_numbers

        assert _canonical_numbers([value]) == _canonical_numbers([jsonb_returns])

    def test_integer_keys_sort_as_stored(self):
        import json

        from activity.audit import _canonical_numbers

        written = {10: "a", 2: "b"}
        stored = json.loads(json.dumps(written))
        assert json.dumps(_canonical_numbers(written), sort_keys=True) == json.dumps(
            _canonical_numbers(stored), sort_keys=True
        )
