"""The audit trail keeps no unkeyed digest of personal data (S-H3: 0b-05, 0b-11, 5d-05, 6c-04, 6c-09).

Credentials are masked with a keyed digest; personal data is withheld as a constant; registrations accumulate; and
``rekey_digests`` scrubs what rows written before still hold.
"""

import hashlib
from datetime import timedelta

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.utils import timezone
from model_bakery import baker

from activity.audit import (
    _MASKED_FIELDS,
    _WITHHELD_FIELDS,
    MASK_PREFIX,
    WITHHELD_SENTINEL,
    _mask_value,
    compute_audit_hash,
    hash_payload_state,
    register_masked_fields,
    verify_change_hash,
)
from activity.erasure import ERASED_SENTINEL
from activity.models import Activity, ObjectChangeLog
from activity.system_activity import with_system_activity

MARK = "Alice-Lindqvist-1957"

#: Fields that hold personal data and are withheld, never masked, by the platform's own registrations.
PERSONAL_DATA = {
    "recordings.recording": {"original_name", "processing_error", "file_path"},
    "recordings.importjob": {"source_path"},
    "recordings.importjobfile": {"relative_path", "error"},
    "recordings.submissionfile": {"error"},
    "recordings.signalinfo": {
        "source_label",
        "source_transducer_type",
        "source_prefiltering",
        "source_physical_unit",
        "source_index",
    },
    "media.mediafile": {"original_name"},
}


def _rows_containing(text):
    return [row for row in ObjectChangeLog.objects.all() if text in str(row.before_state) or text in str(row.changes)]


def _scope():
    return with_system_activity("review.test", interface=Activity.Interface.COMMAND)


class TestRegistry:
    @pytest.mark.parametrize(("label", "fields"), sorted(PERSONAL_DATA.items()))
    def test_personal_data_is_withheld_not_masked(self, label, fields):
        assert fields <= _WITHHELD_FIELDS.get(label, frozenset())
        assert not fields & _MASKED_FIELDS.get(label, frozenset())

    def test_a_second_registration_adds_to_the_first(self, monkeypatch):
        monkeypatch.setitem(_MASKED_FIELDS, "x.model", frozenset({"one"}))
        register_masked_fields("x.model", {"two"})
        assert _MASKED_FIELDS["x.model"] == {"one", "two"}

    def test_the_mask_is_keyed(self):
        mask = _mask_value("1957-01-01")
        assert mask.startswith(MASK_PREFIX)
        assert hashlib.sha256(b"1957-01-01").hexdigest()[:12] not in mask
        assert mask == _mask_value("1957-01-01")


@pytest.mark.django_db
class TestWriteTime:
    def test_an_uploaded_filename_is_withheld(self, user):
        with _scope():
            recording = baker.make("recordings.Recording", author=user, original_name=f"{MARK}.edf")
            recording.display_name = "renamed"
            recording.save()
        assert not _rows_containing(MARK)
        rows = ObjectChangeLog.objects.filter(object_id=str(recording.pk))
        assert any(row.before_state.get("original_name") == WITHHELD_SENTINEL for row in rows)

    def test_a_purge_writes_no_source_label(self, user, tmp_path):
        """6c-04: the purge's cascade serialises SignalInfo one row at a time."""
        recording = baker.make("recordings.Recording", author=user, status="ready", file_path=str(tmp_path / "x.edf"))
        meta = baker.make(
            "recordings.RecordingMeta",
            content_type=ContentType.objects.get_for_model(recording),
            object_id=str(recording.pk),
        )
        baker.make(
            "recordings.SignalInfo",
            meta=meta,
            index=0,
            label="MISC_1",
            source_label=f"EEG {MARK}",
            source_transducer_type=f"site {MARK}",
        )
        recording.deleted_at = timezone.now() - timedelta(days=400)
        recording.save(update_fields=["deleted_at"])

        from recordings.tasks import purge_deleted_recordings

        purge_deleted_recordings()
        signal_ct = ContentType.objects.get(app_label="recordings", model="signalinfo")
        deletes = ObjectChangeLog.objects.filter(content_type=signal_ct, action="delete")
        assert deletes.exists()
        assert not _rows_containing(MARK)


@pytest.mark.django_db
class TestRekeyScrubsTheTrail:
    def _legacy_rows(self, user):
        """A recording whose trail holds its filename as the old unkeyed mask and in the clear."""
        with _scope():
            recording = baker.make("recordings.Recording", author=user, original_name="scan.edf")
            recording.display_name = "renamed"
            recording.save()
        legacy = f"{MASK_PREFIX}{hashlib.sha256(b'scan.edf').hexdigest()[:12]}>"
        rows = list(ObjectChangeLog.objects.filter(object_id=str(recording.pk)).order_by("pk"))
        prev_hash = rows[0].prev_hash
        for row in rows:
            # Rewritten as the v3 row an older release wrote, so the rows verify as genuine history does.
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
        return recording, legacy

    def test_scrubs_legacy_masks_and_seals_the_rows(self, user):
        recording, legacy = self._legacy_rows(user)
        assert _rows_containing(legacy)

        call_command("rekey_digests", "--dry-run")
        assert _rows_containing(legacy)

        call_command("rekey_digests")
        assert not _rows_containing(legacy)
        scrubbed = ObjectChangeLog.objects.filter(object_id=str(recording.pk), erased_at__isnull=False)
        assert scrubbed.exists()
        for row in scrubbed:
            assert row.before_state.get("original_name") == ERASED_SENTINEL
            assert verify_change_hash(row)
        assert Activity.objects.filter(verb="epicurrents.digests.rekey").exists()

    def test_leaves_rows_that_hold_only_the_constant(self, user):
        with _scope():
            recording = baker.make("recordings.Recording", author=user, original_name="scan.edf")
        call_command("rekey_digests")
        assert not ObjectChangeLog.objects.filter(object_id=str(recording.pk), erased_at__isnull=False).exists()

    def test_spares_the_rows_of_the_same_object_that_hold_no_stale_value(self, user):
        recording, legacy = self._legacy_rows(user)
        with _scope():
            recording.display_name = "renamed again"
            recording.save()
        later = ObjectChangeLog.objects.filter(object_id=str(recording.pk)).order_by("-pk").first()
        assert legacy not in str(later.before_state)

        call_command("rekey_digests")
        later.refresh_from_db()
        assert later.erased_at is None
        assert later.before_state.get("original_name") == WITHHELD_SENTINEL
        assert ObjectChangeLog.objects.filter(object_id=str(recording.pk), erased_at__isnull=False).exists()

    def test_scrubs_a_clear_value_of_a_field_withheld_since(self, user):
        """Rows from before a field was withheld hold it in the clear, as DICOM dates and source labels do."""
        recording, _ = self._legacy_rows(user)
        row = ObjectChangeLog.objects.filter(object_id=str(recording.pk)).first()
        row.before_state["processing_error"] = f"header of {MARK}"
        ObjectChangeLog.objects.filter(pk=row.pk).update(before_state=row.before_state)

        call_command("rekey_digests")
        assert not _rows_containing(MARK)

    def test_no_scrub_leaves_the_trail(self, user):
        recording, legacy = self._legacy_rows(user)
        call_command("rekey_digests", "--no-scrub")
        assert _rows_containing(legacy)
        assert not ObjectChangeLog.objects.filter(object_id=str(recording.pk), erased_at__isnull=False).exists()


@pytest.mark.django_db
class TestRekeyDropsUnkeyedActivityDigests:
    def test_removes_query_hash_and_email_hash_and_keeps_the_keyed_forms(self):
        search = Activity.objects.create(verb="user.search", metadata={"query_hash": "ab" * 8, "query_length": 5})
        reset = Activity.objects.create(
            verb="user.password.reset.request", metadata={"email_hash": "cd" * 32, "found": True}
        )
        keyed = Activity.objects.create(verb="user.search", metadata={"query_digest": "ef" * 8, "query_length": 5})

        call_command("rekey_digests", "--dry-run")
        search.refresh_from_db()
        assert "query_hash" in search.metadata

        call_command("rekey_digests", "--no-scrub")
        for row in (search, reset, keyed):
            row.refresh_from_db()
        assert search.metadata == {"query_length": 5}
        assert reset.metadata == {"found": True}
        assert keyed.metadata == {"query_digest": "ef" * 8, "query_length": 5}
