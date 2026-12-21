"""The audit upgrade steps hold whatever order an operator runs them in, and seal nothing a database writer forged.

``restore_performer_keys --seal`` is refused while the unkeyed floor is set (R1-01), ``rekey_digests`` leaves a row that
fails verification unscrubbed rather than scrubbing it unsealed for good (R1-02), and rows erased under the keyed ``v2``
seal are sealed and held to it (R1-03).
"""

import hashlib
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from model_bakery import baker

from activity.audit import MASK_PREFIX, compute_audit_hash, compute_erased_hash, hash_payload_state, verify_change_hash
from activity.erasure import ERASED_SENTINEL, RowScrub, scrub_rows
from activity.models import Activity, ObjectChangeLog
from activity.system_activity import with_system_activity


def _tag_rows(actor, make_user):
    with with_system_activity("tests.upgrade", interface=Activity.Interface.COMMAND, actor=actor):
        tag = baker.make("library.Tag", author=make_user(), name="a")
        tag.name = "b"
        tag.save()
        tag_pk = tag.pk
        tag.delete()
    return list(ObjectChangeLog.objects.filter(content_type__model="tag", object_id=str(tag_pk)).order_by("pk"))


def _as_v2(row, performer_pk):
    """Rewrite *row* as a keyed v2 row from before v4, never sealed, as a deployment keyed before v3 holds it."""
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
        hash_algorithm="v2", after_hash=after, sequence_no=None, prev_hash=""
    )
    row.refresh_from_db()


def _erase_v2(row):
    """Mark *row* erased under the v2 seal, which leaves out its performer, timestamp, request and project."""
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


def _legacy_recording(actor, author):
    """A recording whose v3 trail, performed by *actor*, holds its filename as the old unkeyed mask."""
    with with_system_activity("tests.upgrade", interface=Activity.Interface.COMMAND, actor=actor):
        recording = baker.make("recordings.Recording", author=author, original_name="scan.edf")
        recording.display_name = "renamed"
        recording.save()
    legacy = f"{MASK_PREFIX}{hashlib.sha256(b'scan.edf').hexdigest()[:12]}>"
    rows = list(ObjectChangeLog.objects.filter(object_id=str(recording.pk)).order_by("pk"))
    prev_hash = rows[0].prev_hash
    for row in rows:
        if "original_name" in row.before_state:
            row.before_state["original_name"] = legacy
        after_hash = compute_audit_hash(
            hash_payload_state(row.action, row.before_state, row.changes),
            performed_by_id=row.performed_by_id,
            content_type_id=row.content_type_id,
            object_id=row.object_id,
            action=row.action,
            timestamp=row.created_at.isoformat(),
            algorithm="v3",
            hash_key_version=row.hash_key_version,
            prev_hash=prev_hash,
        )
        ObjectChangeLog.objects.filter(pk=row.pk).update(
            before_state=row.before_state, hash_algorithm="v3", prev_hash=prev_hash, after_hash=after_hash
        )
        prev_hash = after_hash
    return recording, rows


@pytest.mark.django_db
class TestRestoreSealObeysTheFloor:
    def test_seal_is_refused_while_the_floor_is_set_and_the_forgery_stays_failing(self, make_user, settings):
        actor = make_user()
        row = _tag_rows(actor, make_user)[-1]
        actor_pk = actor.pk
        _as_v2(row, actor_pk)
        actor.delete()
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = None
        call_command("seal_audit_history", stdout=StringIO())
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0

        # A database writer rewrites the snapshot a rollback restores, strips the seal and nulls the key.
        forged = {**row.before_state, "name": "forged"}
        ObjectChangeLog.objects.filter(pk=row.pk).update(
            before_state=forged, legacy_seal="", legacy_seal_key_version=None, performed_by=None
        )
        with pytest.raises(CommandError, match="ACTIVITY_HASH_UNKEYED_THROUGH is set"):
            call_command("restore_performer_keys", "--seal", stdout=StringIO())
        call_command("restore_performer_keys", stdout=StringIO())
        row.refresh_from_db()
        assert row.performed_by_id is None and not row.legacy_seal and not verify_change_hash(row)

    def test_a_dry_run_with_seal_is_refused_too(self, settings):
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0
        with pytest.raises(CommandError):
            call_command("restore_performer_keys", "--seal", "--dry-run", stdout=StringIO())


@pytest.mark.django_db
class TestRekeyLeavesFailingRowsForTheRepair:
    def test_a_nulled_performer_row_is_left_until_its_key_is_back(self, make_user):
        actor, author = make_user(), make_user()
        recording, rows = _legacy_recording(actor, author)
        actor_pk = actor.pk
        actor.delete()
        # A deployment that deleted the account before the key was kept (SET_NULL).
        ObjectChangeLog.objects.filter(pk__in=[row.pk for row in rows]).update(performed_by=None)

        out = StringIO()
        call_command("rekey_digests", "--dry-run", stdout=out)
        assert "would be left unscrubbed" in out.getvalue()
        out = StringIO()
        call_command("rekey_digests", stdout=out)
        assert "were left unscrubbed" in out.getvalue()
        assert not ObjectChangeLog.objects.filter(object_id=str(recording.pk), erased_at__isnull=False).exists()
        run = Activity.objects.filter(verb="epicurrents.digests.rekey").latest("pk")
        assert run.metadata["rows_unverified"] >= 1

        call_command("restore_performer_keys", stdout=StringIO())
        call_command("rekey_digests", stdout=StringIO())
        scrubbed = ObjectChangeLog.objects.filter(object_id=str(recording.pk), erased_at__isnull=False)
        assert scrubbed.exists()
        for row in ObjectChangeLog.objects.filter(pk__in=[row.pk for row in rows]):
            assert row.performed_by_id == actor_pk and verify_change_hash(row)
        for row in scrubbed:
            assert row.before_state["original_name"] == ERASED_SENTINEL

    def test_an_unsealed_restored_row_is_left_until_it_is_sealed(self, make_user, settings):
        actor = make_user()
        rows = _tag_rows(actor, make_user)
        for row in rows:
            _as_v2(row, actor.pk)
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0
        unverified = {}
        with with_system_activity("tests.upgrade.scrub", interface=Activity.Interface.COMMAND):
            done = scrub_rows(
                [RowScrub("library.tag", [rows[0].object_id], ["name"])], reason="unkeyed_mask", unverified=unverified
            )
        assert done == {"library.tag": 0} and unverified["library.tag"] >= 1
        assert not ObjectChangeLog.objects.filter(pk__in=[row.pk for row in rows], erased_at__isnull=False).exists()

        # The documented repair: floor off, seal, then the scrub, then the floor back on.
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = None
        call_command("seal_audit_history", stdout=StringIO())
        unverified = {}
        with with_system_activity("tests.upgrade.scrub", interface=Activity.Interface.COMMAND):
            scrub_rows(
                [RowScrub("library.tag", [rows[0].object_id], ["name"])], reason="unkeyed_mask", unverified=unverified
            )
        assert not unverified
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0
        for row in ObjectChangeLog.objects.filter(pk__in=[row.pk for row in rows]):
            assert verify_change_hash(row)

    def test_an_erasure_still_scrubs_a_failing_row(self, make_user):
        actor = make_user()
        rows = _tag_rows(actor, make_user)
        ObjectChangeLog.objects.filter(pk__in=[row.pk for row in rows]).update(performed_by=None)
        with with_system_activity("tests.upgrade.scrub", interface=Activity.Interface.COMMAND):
            done = scrub_rows([RowScrub("library.tag", [rows[0].object_id], ["name"])], reason="unkeyed_mask")
        assert done["library.tag"] >= 1


@pytest.mark.django_db
class TestV2ErasuresAreSealed:
    def test_seal_audit_history_seals_a_v2_erasure_and_a_rewrite_then_fails(self, make_user, settings):
        actor, scapegoat = make_user(), make_user()
        row = _tag_rows(actor, make_user)[0]
        _as_v2(row, actor.pk)
        _erase_v2(row)
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = None
        call_command("seal_audit_history", stdout=StringIO())
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0
        row.refresh_from_db()
        assert row.legacy_seal and verify_change_hash(row)

        ObjectChangeLog.objects.filter(pk=row.pk).update(
            performed_by_id=scapegoat.pk, created_at=timezone.now(), activity=None, project="other"
        )
        row.refresh_from_db()
        assert not verify_change_hash(row)

    @pytest.mark.parametrize("field", ["performed_by_id", "project"])
    def test_a_single_field_rewrite_of_a_sealed_v2_erasure_fails(self, make_user, settings, field):
        actor, scapegoat = make_user(), make_user()
        row = _tag_rows(actor, make_user)[0]
        _as_v2(row, actor.pk)
        _erase_v2(row)
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = None
        call_command("seal_audit_history", stdout=StringIO())
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0
        value = scapegoat.pk if field == "performed_by_id" else "other"
        ObjectChangeLog.objects.filter(pk=row.pk).update(**{field: value})
        row.refresh_from_db()
        assert not verify_change_hash(row)

    def test_an_unsealed_v2_erasure_fails_once_the_floor_is_set(self, make_user, settings):
        row = _tag_rows(make_user(), make_user)[0]
        _erase_v2(row)
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = None
        assert verify_change_hash(row)
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0
        assert not verify_change_hash(row)
        assert verify_change_hash(row, seal_required=False)

    def test_a_v3_erasure_needs_no_legacy_seal(self, make_user, settings):
        actor = make_user()
        rows = _tag_rows(actor, make_user)
        with with_system_activity("tests.upgrade.scrub", interface=Activity.Interface.COMMAND):
            scrub_rows([RowScrub("library.tag", [rows[0].object_id], ["name"])], reason="unkeyed_mask")
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0
        erased = ObjectChangeLog.objects.filter(pk__in=[row.pk for row in rows], erased_at__isnull=False)
        assert erased.exists()
        for row in erased:
            assert row.erased_hash_algorithm == "v3" and not row.legacy_seal and verify_change_hash(row)


@pytest.mark.django_db
class TestScrubUnverified:
    def test_scrub_unverified_scrubs_a_failing_row_unsealed(self, make_user):
        actor, author = make_user(), make_user()
        recording, rows = _legacy_recording(actor, author)
        actor.delete()
        ObjectChangeLog.objects.filter(pk__in=[row.pk for row in rows]).update(performed_by=None)
        call_command("rekey_digests", "--scrub-unverified", stdout=StringIO())
        scrubbed = ObjectChangeLog.objects.filter(object_id=str(recording.pk), erased_at__isnull=False)
        assert scrubbed.exists()
        for row in scrubbed:
            assert row.before_state["original_name"] == ERASED_SENTINEL and not row.erased_hash


@pytest.mark.django_db
class TestReviewFollowUps:
    def _failing_recording(self, make_user):
        actor, author = make_user(), make_user()
        recording, rows = _legacy_recording(actor, author)
        actor.delete()
        ObjectChangeLog.objects.filter(pk__in=[row.pk for row in rows]).update(performed_by=None)
        return recording

    def test_dry_run_with_scrub_unverified_writes_nothing(self, make_user):
        recording = self._failing_recording(make_user)
        before = list(ObjectChangeLog.objects.order_by("pk").values_list("pk", "erased_at", "before_state"))
        out = StringIO()
        call_command("rekey_digests", "--dry-run", "--scrub-unverified", stdout=out)
        assert "would be scrubbed unsealed" in out.getvalue()
        assert list(ObjectChangeLog.objects.order_by("pk").values_list("pk", "erased_at", "before_state")) == before
        assert not ObjectChangeLog.objects.filter(object_id=str(recording.pk), erased_at__isnull=False).exists()

    def test_a_run_that_leaves_rows_appends_no_empty_erase_record(self, make_user):
        self._failing_recording(make_user)
        erase = ObjectChangeLog.objects.filter(action=ObjectChangeLog.ACTION_ERASE)
        count = erase.count()
        call_command("rekey_digests", stdout=StringIO())
        call_command("rekey_digests", stdout=StringIO())
        assert erase.count() == count

    def test_a_partial_run_records_what_it_left(self, make_user):
        actor = make_user()
        rows = _tag_rows(actor, make_user)
        ObjectChangeLog.objects.filter(pk=rows[0].pk).update(performed_by=None)
        unverified = {}
        with with_system_activity("tests.upgrade.scrub", interface=Activity.Interface.COMMAND):
            scrub_rows(
                [RowScrub("library.tag", [rows[0].object_id], ["name"])], reason="unkeyed_mask", unverified=unverified
            )
        record = ObjectChangeLog.objects.filter(action=ObjectChangeLog.ACTION_ERASE).latest("pk")
        assert record.before_state["unverified"] == {"library.tag": 1}
        assert record.before_state["erased"]["library.tag"] >= 1

    def test_a_v4_row_erased_under_v2_is_sealed(self, make_user, settings):
        row = _tag_rows(make_user(), make_user)[0]
        assert row.hash_algorithm == "v4"
        _erase_v2(row)
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = None
        call_command("seal_audit_history", stdout=StringIO())
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0
        row.refresh_from_db()
        assert row.legacy_seal and verify_change_hash(row)

    def test_held_rows_are_reported_as_an_alarm_not_a_reason_to_reseal(self, make_user, settings):
        actor = make_user()
        row = _tag_rows(actor, make_user)[-1]
        _as_v2(row, actor.pk)
        actor.delete()
        ObjectChangeLog.objects.filter(pk=row.pk).update(performed_by=None)
        settings.ACTIVITY_HASH_UNKEYED_THROUGH = 0
        out = StringIO()
        call_command("restore_performer_keys", stdout=out)
        assert "integrity alarm" in out.getvalue() and "verify_audit_integrity" in out.getvalue()
