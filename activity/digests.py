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

Left out of the digest is what the platform itself changes later: ``archived_at``, and the metadata keys that hold a
person's digest, which an erasure and ``rekey_digests`` remove.
"""

import hashlib
import json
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
    """Recompute every sealed day; report each one that differs, and days that should have been sealed and were not.

    The sealed values are read from the change log, where the chain check vouches for them. Returns the number of days
    checked, of mismatches, and of missing days: those between the first sealed one and the last that is overdue. A
    deployment that has sealed nothing yet has none.
    """
    created = ObjectChangeLog.objects.filter(
        content_type=ContentType.objects.get_for_model(ActivityDigest), action=ObjectChangeLog.ACTION_CREATE
    ).order_by("pk")
    checked = mismatches = 0
    days: set[date] = set()
    for state in created.values_list("before_state", flat=True):
        try:
            day, sealed = date.fromisoformat(state["day"]), (state["row_count"], state["digest"])
        except (KeyError, TypeError, ValueError):
            # Not a row the platform writes; the chain check says whether it was changed.
            mismatches += 1
            log_security_event("audit.activity_digest_mismatch", day="", sealed_rows=None, found_rows=None)
            continue
        days.add(day)
        found = day_digest(day)
        checked += 1
        if found != sealed:
            mismatches += 1
            log_security_event(
                "audit.activity_digest_mismatch", day=day.isoformat(), sealed_rows=sealed[0], found_rows=found[0]
            )
    missing = 0
    if days:
        first = min(days)
        due = _last_day_due((now or timezone.now()) - OVERDUE_AFTER)
        absent = [d for n in range((due - first).days + 1) if (d := first + timedelta(days=n)) not in days]
        missing = len(absent)
        if absent:
            log_security_event("audit.activity_digest_missing", first_day=absent[0].isoformat(), days=missing)
    return {"checked": checked, "mismatches": mismatches, "missing": missing}


def refuse_digest_rollback(change, existing_obj) -> str:
    """Refuse the rollback of any change to a digest: undoing a seal is what it exists to show."""
    return "A digest of the activity record is never rolled back."
