"""Daily sealed digests of the ``Activity`` table (0b-09).

``Activity`` rows are the only record of who read, downloaded or signed in, and nothing about a single row says that
it is as it was written. Once a day this module takes a digest over every row of a finished UTC day and records it as
an :class:`~activity.models.ActivityDigest`. The record is an audited creation, so its ``ObjectChangeLog`` row carries
the count and the digest inside the hash chain, under the chain's key, and the shard's head leaves the host with every
anchor (``activity.anchoring``). The integrity check recomputes each day against that row, not against the live
``ActivityDigest``, which a database writer could change as easily as the activity itself.

What it shows is that a day's rows were changed, removed or added to after it was sealed, and which day. It does not
name the row, and it says nothing of a row changed before the seal: a full chain over the table would, at the price of
serialising every request on its tail. The first run seals the whole history as it finds it.

A chain shows a change, not that rows were cut from its end. A database writer without the key can therefore remove the
newest seals and have the next run seal the changed days afresh. Two things show that: the anchors, which hold the head
that was cut, and the date of the new seal, which is why a seal made long after its day is reported. Without anchors
the removal of the whole shard passes for a first run.

Left out of the digest is what the platform itself changes later: ``archived_at``, and the metadata keys that hold a
person's digest, which an erasure and ``rekey_digests`` remove.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Max, Min
from django.utils import timezone

from epicurrents.security_log import log_security_event

from .erasure import ACTIVITY_METADATA_PII_KEYS
from .models import Activity, ActivityDigest, ObjectChangeLog

#: How long after a day ends it is sealed. A request fills its row in when it ends and a command when it finishes, and
#: a row is dated when it was written though its transaction may commit much later.
SEAL_DELAY = timedelta(hours=24)

#: How long past that a day may wait before the integrity check reports that nothing is sealing.
OVERDUE_AFTER = timedelta(days=2)

#: Metadata keys removed from old rows by the platform: by an erasure, and by ``rekey_digests``.
UNSEALED_METADATA_KEYS = ACTIVITY_METADATA_PII_KEYS | {"query_hash"}

_FIELDS = (
    "pk",
    "actor_id",
    "interface",
    "verb",
    "method",
    "path",
    "status_code",
    "target_content_type_id",
    "target_object_id",
    "target_identifier",
    "project",
    "metadata",
    "created_at",
)
_CHUNK = 2000


def day_digest(day: date) -> tuple[int, str]:
    """The number of ``Activity`` rows written on *day* (UTC), archived ones included, and the digest over them."""
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    rows = (
        Activity.including_archived.filter(created_at__gte=start, created_at__lt=start + timedelta(days=1))
        .order_by("pk")
        .values_list(*_FIELDS)
    )
    count, digest = 0, hashlib.sha256()
    for *values, metadata, created_at in rows.iterator(chunk_size=_CHUNK):
        if isinstance(metadata, dict):
            metadata = {key: value for key, value in metadata.items() if key not in UNSEALED_METADATA_KEYS}
        line = json.dumps([*values, metadata, created_at.astimezone(UTC).isoformat()], sort_keys=True)
        digest.update(line.encode() + b"\n")
        count += 1
    return count, digest.hexdigest()


@dataclass
class _Seal:
    """What the change log says one day held, and whether it was sealed later than a running scheduler would have."""

    day: date
    row_count: int
    digest: str
    late: bool

    def holds(self) -> bool:
        return day_digest(self.day) == (self.row_count, self.digest)


def _read_seals() -> tuple[dict[date, _Seal], int]:
    """The seal that counts for each day, and the number of seals that cannot be read.

    A day counts by its first seal, or by the last one an operator accepted. A second plain seal means that the digest
    table was emptied and the day sealed anew, so it never replaces the first. The days of the first run are never
    late: that run seals the history it finds.
    """
    created = ObjectChangeLog.objects.filter(
        content_type=ContentType.objects.get_for_model(ActivityDigest), action=ObjectChangeLog.ACTION_CREATE
    ).order_by("pk")
    seals: dict[date, _Seal] = {}
    unreadable, first_run = 0, None
    for state, sealed_at, run in created.values_list("before_state", "created_at", "activity_id"):
        first_run = first_run or run
        try:
            day, accepted = date.fromisoformat(state["day"]), state["accepted"]
            seal = _Seal(day, state["row_count"], state["digest"], late=False)
        except (KeyError, TypeError, ValueError):
            unreadable += 1
            continue
        if accepted is True:
            seals[day] = seal
        elif day not in seals:
            seal.late = run != first_run and day <= _last_day_due(sealed_at - OVERDUE_AFTER)
            seals[day] = seal
    return seals, unreadable


def _last_day_due(now: datetime) -> date:
    return (now - SEAL_DELAY).astimezone(UTC).date() - timedelta(days=1)


def seal_finished_days(*, now: datetime | None = None) -> int:
    """Seal every finished day that has no digest, oldest first; returns how many.

    A day without rows is sealed too, so that rows added to it later show. Call it inside an audited scope: the
    change log row of each record is what makes it a seal.
    """
    last = _last_day_due(now or timezone.now())
    day = ActivityDigest.objects.aggregate(last=Max("day"))["last"]
    if day is None:
        first = Activity.including_archived.aggregate(first=Min("created_at"))["first"]
        if first is None:
            return 0
        day = first.astimezone(UTC).date() - timedelta(days=1)
    sealed = 0
    while (day := day + timedelta(days=1)) <= last:
        with transaction.atomic():
            count, digest = day_digest(day)
            ActivityDigest.objects.create(day=day, row_count=count, digest=digest)
        sealed += 1
    return sealed


def verify_digests(*, now: datetime | None = None) -> dict[str, int]:
    """Recompute every sealed day; report each one that differs, days sealed late, and days that nothing sealed.

    The sealed values are read from the change log, where the chain check vouches for them. Returns the number of days
    checked, of mismatches, of late seals, and of missing days: those between the first sealed one and the last that
    is overdue. A deployment that has sealed nothing yet has none.
    """
    seals, unreadable = _read_seals()
    for _ in range(unreadable):
        # Not a row the platform writes; the chain check says whether it was changed.
        log_security_event("audit.activity_digest_mismatch", day="", sealed_rows=None, found_rows=None)
    mismatches = unreadable
    for seal in seals.values():
        found = day_digest(seal.day)
        if found != (seal.row_count, seal.digest):
            mismatches += 1
            log_security_event(
                "audit.activity_digest_mismatch",
                day=seal.day.isoformat(),
                sealed_rows=seal.row_count,
                found_rows=found[0],
            )
    late = sorted(day for day, seal in seals.items() if seal.late)
    if late:
        log_security_event("audit.activity_digest_late", first_day=late[0].isoformat(), days=len(late))
    absent: list[date] = []
    if seals:
        first = min(seals)
        due = _last_day_due((now or timezone.now()) - OVERDUE_AFTER)
        absent = [d for n in range((due - first).days + 1) if (d := first + timedelta(days=n)) not in seals]
        if absent:
            log_security_event("audit.activity_digest_missing", first_day=absent[0].isoformat(), days=len(absent))
    return {"checked": len(seals), "mismatches": mismatches, "late": len(late), "missing": len(absent)}


def accept_days(first: date, last: date) -> list[date]:
    """Seal again, as they are now, the days from *first* to *last* that differ from their seal or were sealed late.

    For a day an operator has looked into: a command that ran for more than a day finished its row after the seal, a
    scheduler stood still, a content type was removed. The first seal stays in the chain beside the new one, and each
    acceptance is reported once. Call it inside an audited scope; days that hold are left alone.
    """
    seals, _unreadable = _read_seals()
    accepted = []
    for day in sorted(day for day in seals if first <= day <= last):
        seal = seals[day]
        if not seal.late and seal.holds():
            continue
        with transaction.atomic():
            count, digest = day_digest(day)
            ActivityDigest.objects.create(day=day, row_count=count, digest=digest, accepted=True)
        accepted.append(day)
        log_security_event(
            "audit.activity_digest_accepted", day=day.isoformat(), sealed_rows=seal.row_count, found_rows=count
        )
    return accepted


def refuse_digest_rollback(change, existing_obj) -> str:
    """Refuse the rollback of any change to a digest: undoing a seal is what it exists to show."""
    return "A digest of the activity record is never rolled back."
