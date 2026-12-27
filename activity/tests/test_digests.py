"""Tests for activity.digests: sealing finished days of Activity rows and comparing them again.

The seal under test is the change-log row, so the tamper cases go through ``QuerySet.update`` and ``delete``, as a
database writer would, and one of them changes the ``ActivityDigest`` row to match.
"""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.management import CommandError, call_command

from activity.anchoring import build_bundle, chain_heads, mismatches
from activity.audit import rollback_refusal
from activity.digests import day_digest, seal_finished_days, verify_digests
from activity.erasure import erase_subject
from activity.integrity_check import run_integrity_check
from activity.models import Activity, ActivityDigest, ObjectChangeLog
from activity.system_activity import with_system_activity
from activity.tasks import archive_old_activity, seal_activity_days

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 3, 10, 12, tzinfo=UTC)
FIRST = date(2026, 3, 5)


@pytest.fixture(autouse=True)
def hash_key(settings):
    settings.ACTIVITY_HASH_KEYS = {1: b"k" * 32}
    settings.ACTIVITY_HASH_KEY_CURRENT = 1


def _row(day, hour=9, **kwargs):
    row = Activity.objects.create(**{"verb": "recording.download", "path": "/x", "method": "GET", **kwargs})
    Activity.objects.filter(pk=row.pk).update(created_at=datetime(day.year, day.month, day.day, hour, tzinfo=UTC))
    return row


def _seal(now=NOW):
    with (
        patch("django.utils.timezone.now", return_value=now),
        with_system_activity("activity.digest.seal", interface=Activity.Interface.CELERY),
    ):
        return seal_finished_days(now=now)


def _seals():
    return ObjectChangeLog.objects.filter(content_type__model="activitydigest").order_by("pk")


def _cut_seals_from(day):
    """What a database writer without the key can do: remove the seals from *day* to the end of the chain."""
    first = _seals().filter(before_state__day=day.isoformat()).first()
    _seals().filter(pk__gte=first.pk).delete()
    ActivityDigest.objects.filter(day__gte=day).delete()


@pytest.fixture
def sealed():
    """Three rows on the first day and one two days later, sealed; the day between them has none."""
    rows = [_row(FIRST, hour) for hour in (0, 9, 23)] + [_row(FIRST + timedelta(days=2))]
    assert _seal() == 4
    return rows


def _events(caplog, name):
    return [r for r in caplog.records if getattr(r, "security_event_type", None) == name]


class TestSealing:
    def test_seals_each_finished_day_and_leaves_the_last_full_day_waiting(self, sealed):
        counts = dict(ActivityDigest.objects.values_list("day", "row_count"))
        assert counts == {date(2026, 3, 5): 3, date(2026, 3, 6): 0, date(2026, 3, 7): 1, date(2026, 3, 8): 0}

    def test_a_second_run_seals_only_what_has_finished_since(self, sealed):
        assert _seal() == 0
        assert _seal(NOW + timedelta(days=1)) == 1

    def test_nothing_to_seal_without_activity(self):
        assert seal_finished_days(now=NOW) == 0

    def test_the_seal_is_a_chained_row_in_a_shard_the_anchors_publish(self, sealed):
        change = ObjectChangeLog.objects.filter(content_type__model="activitydigest").first()
        assert change.hash_algorithm.startswith("v4")
        assert change.before_state["row_count"] == 3
        assert "activity.activitydigest" in str(chain_heads())

    def test_the_task_seals_and_opens_an_activity(self):
        _row(FIRST)
        assert seal_activity_days()["sealed"] > 0
        assert Activity.objects.filter(verb="activity.digest.seal").exists()

    def test_a_seal_is_not_rolled_back(self, sealed):
        change = ObjectChangeLog.objects.filter(content_type__model="activitydigest").first()
        assert "never rolled back" in rollback_refusal(change)


class TestVerifying:
    def test_an_untouched_history_is_clean(self, sealed):
        assert verify_digests(now=NOW) == {"checked": 4, "mismatches": 0, "late": 0, "missing": 0}

    @pytest.mark.parametrize(
        "change",
        [
            {"actor_id": 4242},
            {"path": "/y"},
            {"verb": "recording.list"},
            {"status_code": 403},
            {"interface": Activity.Interface.COMMAND},
            {"method": "POST"},
            {"target_object_id": "7"},
            {"target_identifier": "other"},
            {"project": "other"},
            {"metadata": {"rows": 1}},
            {"created_at": datetime(2026, 3, 5, 10, tzinfo=UTC)},
        ],
        ids=lambda change: next(iter(change)),
    )
    def test_a_changed_row_is_reported(self, sealed, caplog, change):
        Activity.objects.filter(pk=sealed[1].pk).update(**change)
        with caplog.at_level("WARNING", logger="epicurrents.security"):
            assert verify_digests(now=NOW)["mismatches"] == 1
        (event,) = _events(caplog, "audit.activity_digest_mismatch")
        assert (event.day, event.sealed_rows, event.found_rows) == ("2026-03-05", 3, 3)

    def test_every_column_but_archived_at_is_covered(self):
        from activity.digests import _FIELDS

        columns = {"pk" if f.primary_key else f.attname for f in Activity._meta.concrete_fields}
        assert columns - set(_FIELDS) == {"archived_at"}

    def test_a_deleted_row_is_reported(self, sealed):
        Activity.objects.filter(pk=sealed[0].pk).delete()
        assert verify_digests(now=NOW)["mismatches"] == 1

    def test_a_row_moved_to_another_day_is_reported_on_both(self, sealed):
        Activity.objects.filter(pk=sealed[0].pk).update(created_at=datetime(2026, 3, 6, 1, tzinfo=UTC))
        assert verify_digests(now=NOW)["mismatches"] == 2

    def test_a_row_added_to_an_empty_day_is_reported(self, sealed):
        _row(date(2026, 3, 6))
        assert verify_digests(now=NOW)["mismatches"] == 1

    def test_changing_the_digest_row_as_well_does_not_hide_it(self, sealed):
        Activity.objects.filter(pk=sealed[0].pk).delete()
        count, digest = day_digest(FIRST)
        ActivityDigest.objects.filter(day=FIRST).update(row_count=count, digest=digest)
        assert verify_digests(now=NOW)["mismatches"] == 1

    def test_days_nothing_sealed_are_reported_once_overdue(self, sealed, caplog):
        assert verify_digests(now=NOW + timedelta(days=2))["missing"] == 0
        with caplog.at_level("WARNING", logger="epicurrents.security"):
            assert verify_digests(now=NOW + timedelta(days=5))["missing"] == 3
        (event,) = _events(caplog, "audit.activity_digest_missing")
        assert (event.first_day, event.days) == ("2026-03-09", 3)

    def test_the_integrity_check_counts_them(self, sealed):
        Activity.objects.filter(pk=sealed[0].pk).delete()
        summary = run_integrity_check()
        assert summary["activity_days_checked"] == 4
        assert summary["activity_day_mismatches"] == 1
        assert summary["chain_breaks"] == 0


class TestSealingAgain:
    """A chain does not show that its end was cut off, and the platform then seals the changed days anew."""

    def test_seals_cut_from_the_end_and_made_again_are_late(self, sealed, caplog):
        Activity.objects.filter(pk=sealed[3].pk).delete()
        _cut_seals_from(FIRST + timedelta(days=2))
        assert _seal(NOW + timedelta(days=2)) == 4
        with caplog.at_level("WARNING", logger="epicurrents.security"):
            summary = verify_digests(now=NOW + timedelta(days=2))
        assert (summary["mismatches"], summary["late"]) == (0, 2)
        (event,) = _events(caplog, "audit.activity_digest_late")
        assert (event.first_day, event.days) == ("2026-03-07", 2)

    def test_an_anchor_contradicts_them(self, sealed):
        head = _seals().last()
        receiver = {"activity.activitydigest": {"sequence_no": head.sequence_no, "after_hash": head.after_hash}}
        Activity.objects.filter(pk=sealed[0].pk).delete()
        _cut_seals_from(FIRST)
        _seal()
        assert verify_digests(now=NOW)["mismatches"] == 0
        (mismatch,) = mismatches(receiver, build_bundle(receiver, interval_seconds=300))
        assert mismatch["kind"] == "history_rewritten"

    def test_a_day_sealed_twice_is_held_to_its_first_seal(self, sealed):
        """Emptying the digest table alone makes the platform seal the days again, behind the first seals."""
        Activity.objects.filter(pk=sealed[0].pk).delete()
        ActivityDigest.objects.all().delete()
        assert _seal() == 4
        assert verify_digests(now=NOW)["mismatches"] == 1

    def test_the_seals_of_a_run_on_time_are_not_late(self, sealed):
        _seal(NOW + timedelta(days=1))
        _seal(NOW + timedelta(days=3))
        assert verify_digests(now=NOW + timedelta(days=3))["late"] == 0


class TestAccepting:
    def test_a_day_accepted_counts_as_it_is_and_is_reported_once(self, sealed, caplog):
        Activity.objects.filter(pk=sealed[0].pk).delete()
        with caplog.at_level("WARNING", logger="epicurrents.security"):
            call_command("accept_activity_days", "2026-03-05")
        (event,) = _events(caplog, "audit.activity_digest_accepted")
        assert (event.day, event.sealed_rows, event.found_rows) == ("2026-03-05", 3, 2)
        assert verify_digests(now=NOW)["mismatches"] == 0
        assert _seals().filter(before_state__day="2026-03-05").count() == 2
        assert Activity.objects.filter(verb="activity.digest.accept").exists()

    def test_a_change_after_it_is_reported_again(self, sealed):
        Activity.objects.filter(pk=sealed[0].pk).delete()
        call_command("accept_activity_days", "2026-03-05")
        Activity.objects.filter(pk=sealed[1].pk).delete()
        assert verify_digests(now=NOW)["mismatches"] == 1

    def test_late_days_are_settled_by_range_and_sealing_goes_on(self, sealed):
        later = NOW + timedelta(days=10)
        _seal(later)
        assert verify_digests(now=later)["late"] == 8
        call_command("accept_activity_days", "2026-03-01", "2026-03-31")
        assert verify_digests(now=later) == {"checked": 14, "mismatches": 0, "late": 0, "missing": 0}
        assert _seal(later + timedelta(days=1)) == 1

    def test_a_day_that_holds_is_left_alone(self, sealed):
        before = _seals().count()
        call_command("accept_activity_days", "2026-03-05", "2026-03-08")
        assert _seals().count() == before

    @pytest.mark.parametrize("days", [("yesterday",), ("2026-03-05", "2026-03-04")])
    def test_a_wrong_range_is_refused(self, days):
        with pytest.raises(CommandError):
            call_command("accept_activity_days", *days)


class TestWhatThePlatformChangesLater:
    def test_archiving(self, sealed, settings):
        settings.ACTIVITY_ARCHIVE_AFTER_DAYS = 1
        assert archive_old_activity()["archived"] >= 4
        assert verify_digests(now=NOW)["mismatches"] == 0

    def test_erasing_a_subject(self, user):
        target = ContentType.objects.get_for_model(user)
        row = _row(
            FIRST, target_content_type=target, target_object_id=str(user.pk), metadata={"email_digest": "ab", "rows": 2}
        )
        _seal()
        with with_system_activity("user.erase", interface=Activity.Interface.COMMAND):
            erase_subject(user.pk)
        row.refresh_from_db()
        assert row.metadata == {"email_digest": "<erased>", "rows": 2}
        assert verify_digests(now=NOW)["mismatches"] == 0

    def test_removing_the_unkeyed_digests(self):
        from epicurrents.management.commands import rekey_digests

        rows = [
            _row(FIRST, verb=verb, metadata={key: "a" * 64, "rows": 1})
            for verb, key in rekey_digests._LEGACY_METADATA_KEYS
        ]
        _seal()
        for row in rows:
            Activity.objects.filter(pk=row.pk).update(metadata={"rows": 1})
        assert verify_digests(now=NOW)["mismatches"] == 0
