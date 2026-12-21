"""The performer and actor keys outlive the account (S-H9, 6c-07), and ``restore_performer_keys`` repairs old rows."""

from io import StringIO

import pytest
from django.core.management import call_command
from model_bakery import baker

from activity.audit import verify_chain, verify_change_hash
from activity.integrity_check import run_integrity_check
from activity.models import Activity, ObjectChangeLog
from activity.system_activity import with_system_activity


def _tag_rows(actor, make_user):
    with with_system_activity("tests.performer", interface=Activity.Interface.COMMAND, actor=actor):
        tag = baker.make("library.Tag", author=make_user(), name="a")
        tag.name = "b"
        tag.save()
    rows = list(ObjectChangeLog.objects.filter(content_type__model="tag", object_id=str(tag.pk)).order_by("pk"))
    assert rows and all(row.performed_by_id == actor.pk for row in rows)
    return rows


@pytest.mark.django_db
class TestKeysOutliveTheAccount:
    def test_deleting_the_performer_leaves_its_rows_verifying(self, make_user):
        actor = make_user()
        rows = _tag_rows(actor, make_user)
        actor_pk = actor.pk
        actor.delete()
        for row in rows:
            row.refresh_from_db()
            assert row.performed_by_id == actor_pk
            assert verify_change_hash(row)
            assert str(row)
        assert verify_chain(rows[0].content_type).ok
        assert run_integrity_check(derived_window_days=0)["chain_breaks"] == 0

    def test_erase_user_keeps_the_reader_and_the_performer(self, make_user):
        reader = make_user()
        rows = _tag_rows(reader, make_user)
        read = Activity.objects.create(actor=reader, verb="recordings.read", method="GET", path="/x")
        reader_pk = reader.pk
        call_command("erase_user", reader.username, "--yes", stdout=StringIO())
        read.refresh_from_db()
        assert read.actor_id == reader_pk
        assert "deleted user" in str(read)
        for row in rows:
            row.refresh_from_db()
            assert row.performed_by_id == reader_pk and verify_change_hash(row)


@pytest.mark.django_db
class TestRestorePerformerKeys:
    def _nulled(self, make_user):
        """Rows as a deployment holds them after an erasure under ``SET_NULL``."""
        actor = make_user()
        rows = _tag_rows(actor, make_user)
        actor_pk = actor.pk
        call_command("erase_user", actor.username, "--yes", stdout=StringIO())
        nulled = ObjectChangeLog.objects.filter(performed_by_id=actor_pk).update(performed_by=None)
        for row in rows:
            row.refresh_from_db()
            assert not verify_change_hash(row)
        return rows, actor_pk, nulled

    def test_rows_are_given_back_the_key_their_hash_names(self, make_user):
        rows, actor_pk, nulled = self._nulled(make_user)
        out = StringIO()
        call_command("restore_performer_keys", stdout=out)
        assert f"{nulled} change row(s) restored" in out.getvalue()
        for row in rows:
            row.refresh_from_db()
            assert row.performed_by_id == actor_pk and verify_change_hash(row)
        assert verify_chain(rows[0].content_type).ok
        run = Activity.objects.get(verb="activity.history.restore_performers")
        assert run.metadata["restored"] == nulled and run.metadata["unresolved"] == 0

    def test_a_dry_run_writes_nothing(self, make_user):
        rows, _, nulled = self._nulled(make_user)
        out = StringIO()
        call_command("restore_performer_keys", "--dry-run", stdout=out)
        assert f"{nulled} change row(s) would be restored" in out.getvalue()
        assert not ObjectChangeLog.objects.filter(pk__in=[row.pk for row in rows], performed_by__isnull=False).exists()

    def test_a_row_no_deleted_key_verifies_is_left_alone(self, make_user):
        rows, _, _ = self._nulled(make_user)
        ObjectChangeLog.objects.filter(pk=rows[-1].pk).update(changes={"name": {"from": "x", "to": "y"}})
        out = StringIO()
        call_command("restore_performer_keys", stdout=out)
        rows[0].refresh_from_db()
        rows[-1].refresh_from_db()
        assert rows[0].performed_by_id is not None and rows[-1].performed_by_id is None
        assert "1 row(s) with no performer do not verify" in out.getvalue()

    def test_an_account_deleted_outside_any_scope_is_found(self, make_user):
        # A shell or admin delete writes no trail row, so only the user sequence names the key.
        actor = make_user()
        rows = _tag_rows(actor, make_user)
        actor_pk = actor.pk
        actor.delete()
        ObjectChangeLog.objects.filter(pk__in=[row.pk for row in rows]).update(performed_by=None)
        call_command("restore_performer_keys", stdout=StringIO())
        for row in rows:
            row.refresh_from_db()
            assert row.performed_by_id == actor_pk and verify_change_hash(row)

    def test_a_named_key_must_be_a_deleted_account(self, make_user):
        from django.core.management.base import CommandError

        live = make_user()
        with pytest.raises(CommandError, match="An account holds key"):
            call_command("restore_performer_keys", "--user-id", str(live.pk), stdout=StringIO())

    def _as_v2(self, row, performer_pk):
        """Rewrite *row* as a v2 row from before v4 with no performer, its legacy seal never written."""
        from activity.audit import compute_audit_hash, hash_payload_state

        after = compute_audit_hash(
            hash_payload_state(row.action, row.before_state, row.changes),
            performed_by_id=performer_pk,
            content_type_id=row.content_type_id,
            object_id=row.object_id,
            action=row.action,
            timestamp=row.created_at.isoformat(),
            algorithm="v2",
            hash_key_version=row.hash_key_version,
            prev_hash=None,
            extra_payload=row.extra_payload or None,
        )
        ObjectChangeLog.objects.filter(pk=row.pk).update(
            hash_algorithm="v2", after_hash=after, sequence_no=None, prev_hash="", performed_by=None
        )
        row.refresh_from_db()

    def test_an_older_row_waits_for_the_floor_to_come_off_while_it_is_set(self, make_user, settings):
        # --seal with the floor set would seal whatever a database writer left in the row (R1-01).
        from django.core.management.base import CommandError

        actor = make_user()
        row = _tag_rows(actor, make_user)[0]
        actor_pk = actor.pk
        self._as_v2(row, actor_pk)
        actor.delete()
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0
        assert not verify_change_hash(row)
        out = StringIO()
        call_command("restore_performer_keys", stdout=out)
        assert "Remove the floor from .env" in out.getvalue()
        row.refresh_from_db()
        assert row.performed_by_id is None and not row.legacy_seal
        with pytest.raises(CommandError, match="--seal is refused"):
            call_command("restore_performer_keys", "--seal", stdout=StringIO())
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = None
        out = StringIO()
        call_command("restore_performer_keys", "--seal", stdout=out)
        assert "1 of them sealed" in out.getvalue()
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0
        row.refresh_from_db()
        assert row.performed_by_id == actor_pk and row.legacy_seal and verify_change_hash(row)

    def test_without_a_floor_an_older_row_is_restored_and_left_for_the_seal_command(self, make_user, settings):
        actor = make_user()
        row = _tag_rows(actor, make_user)[0]
        actor_pk = actor.pk
        self._as_v2(row, actor_pk)
        actor.delete()
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = None
        call_command("restore_performer_keys", stdout=StringIO())
        row.refresh_from_db()
        assert row.performed_by_id == actor_pk and not row.legacy_seal and verify_change_hash(row)

    def test_with_seal_an_older_row_is_sealed_whether_or_not_the_floor_is_set(self, make_user, settings):
        actor = make_user()
        row = _tag_rows(actor, make_user)[0]
        actor_pk = actor.pk
        self._as_v2(row, actor_pk)
        actor.delete()
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = None
        call_command("restore_performer_keys", "--seal", stdout=StringIO())
        row.refresh_from_db()
        assert row.performed_by_id == actor_pk and row.legacy_seal
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0
        assert verify_change_hash(row)

    def test_a_v1_erasure_that_does_not_hash_its_performer_is_left_alone(self, make_user, settings):
        # The v1 erased seal leaves the key out, so any deleted key would match it (Copilot on PR 48).
        from django.utils import timezone

        from activity.audit import compute_erased_hash

        gone = make_user()
        call_command("erase_user", gone.username, "--yes", stdout=StringIO())
        row = _tag_rows(make_user(), make_user)[0]
        erased_at = timezone.now()
        seal = compute_erased_hash(
            before_state=row.before_state,
            changes=row.changes,
            after_hash=row.after_hash,
            content_type_id=row.content_type_id,
            object_id=row.object_id,
            action=row.action,
            erased_at=erased_at.isoformat(),
            algorithm="v1",
            hash_key_version=None,
        )
        ObjectChangeLog.objects.filter(pk=row.pk).update(
            performed_by=None, erased_at=erased_at, erased_hash=seal, erased_hash_algorithm="v1"
        )
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = row.pk
        row.refresh_from_db()
        assert not verify_change_hash(row) and verify_change_hash(row, seal_required=False)
        call_command("restore_performer_keys", stdout=StringIO())
        row.refresh_from_db()
        assert row.performed_by_id is None and not row.legacy_seal
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = None
        call_command("restore_performer_keys", "--seal", stdout=StringIO())
        row.refresh_from_db()
        assert row.performed_by_id is None and not row.legacy_seal

    def test_a_v1_erasure_with_a_legacy_seal_is_matched_under_the_seal(self, make_user, settings):
        # The legacy seal covers the performer although the v1 erased seal does not (Copilot on PR 49).
        from django.utils import timezone

        from activity.audit import compute_erased_hash, compute_legacy_seal

        actor = make_user()
        row = _tag_rows(actor, make_user)[0]
        actor_pk = actor.pk
        erased_at = timezone.now()
        row.erased_at, row.erased_hash_algorithm = erased_at, "v1"
        row.erased_hash = compute_erased_hash(
            before_state=row.before_state,
            changes=row.changes,
            after_hash=row.after_hash,
            content_type_id=row.content_type_id,
            object_id=row.object_id,
            action=row.action,
            erased_at=erased_at.isoformat(),
            algorithm="v1",
            hash_key_version=None,
        )
        version = settings.ACTIVITY_HASH_KEY_CURRENT
        seal = compute_legacy_seal(row, hash_key_version=version)
        ObjectChangeLog.objects.filter(pk=row.pk).update(
            erased_at=erased_at,
            erased_hash=row.erased_hash,
            erased_hash_algorithm="v1",
            legacy_seal=seal,
            legacy_seal_key_version=version,
            performed_by=None,
        )
        actor.delete()
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = row.pk
        row.refresh_from_db()
        assert not verify_change_hash(row)
        call_command("restore_performer_keys", stdout=StringIO())
        row.refresh_from_db()
        assert row.performed_by_id == actor_pk and verify_change_hash(row)

    def test_a_key_the_trail_names_above_the_sequence_is_still_tried(self, make_user):
        from unittest import mock

        from activity.management.commands import restore_performer_keys as command

        calls = []

        def fake(*, ceiling=None):
            calls.append(ceiling)
            return [] if ceiling is None else [ceiling]

        with (
            mock.patch("activity.user_keys.deleted_user_keys", side_effect=fake),
            mock.patch("maintenance.erasures.read_records", return_value=[{"user_id": 4242}]),
        ):
            assert command._candidate_keys([]) == [4242]
        assert calls == [None, 4242]

    def test_a_live_account_is_never_a_candidate(self, make_user):
        actor = make_user()
        rows = _tag_rows(actor, make_user)
        ObjectChangeLog.objects.filter(pk__in=[row.pk for row in rows]).update(performed_by=None)
        call_command("restore_performer_keys", stdout=StringIO())
        assert not ObjectChangeLog.objects.filter(pk__in=[row.pk for row in rows], performed_by__isnull=False).exists()

    def test_rows_that_verify_without_a_performer_are_untouched(self, make_user):
        with with_system_activity("tests.system", interface=Activity.Interface.COMMAND):
            baker.make("library.Tag", author=make_user(), name="system")
        gone = make_user()
        call_command("erase_user", gone.username, "--yes", stdout=StringIO())
        call_command("restore_performer_keys", stdout=StringIO())
        tag_rows = ObjectChangeLog.objects.filter(content_type__model="tag")
        assert tag_rows.exists() and not tag_rows.filter(performed_by__isnull=False).exists()


@pytest.mark.django_db
class TestUserSequence:
    def test_a_sequence_behind_a_kept_key_is_reported(self, make_user, caplog):
        from activity.integrity_check import _user_sequence_check
        from activity.user_keys import user_key_ceiling

        actor = make_user()
        _tag_rows(actor, make_user)
        assert user_key_ceiling() is not None and _user_sequence_check() == (False, 0)
        ObjectChangeLog.objects.filter(performed_by_id=actor.pk).update(performed_by_id=actor.pk + 1000)
        with caplog.at_level("WARNING"):
            assert _user_sequence_check() == (True, 0)
        assert "audit.user_sequence_behind" in caplog.text

    def test_an_unreadable_sequence_is_an_error_not_a_pass(self, caplog):
        from unittest import mock

        from activity.integrity_check import _user_sequence_check

        with (
            mock.patch("activity.user_keys.user_key_ceiling", side_effect=PermissionError("no select")),
            caplog.at_level("WARNING"),
        ):
            assert _user_sequence_check() == (False, 1)
        assert "audit.verification_error" in caplog.text
