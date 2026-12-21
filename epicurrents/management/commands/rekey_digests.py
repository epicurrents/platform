"""Recompute annotation digests under the digest key and scrub the trail of values it must not keep (S-H3).

Two things a release before keyed digests left behind, which this command settles once:

- **Annotation ``content_hash``.** Rows written before were an unkeyed SHA-256 over the row's text and its target's
  primary key, so a reader who sees the digest beside text they were not given, or with no unknown text at all,
  recovers the key or confirms a guess offline (6b-01). Every row of the four annotation types is recomputed with
  ``build_content_hash``, which is keyed. The write is a queryset ``update`` of the one column, as
  ``recompute_content_hash`` does on every code change: the digest is derived from the row, any rollback restores it
  by recomputing, and a MODIFY row per annotation would copy each one's text into the trail again for nothing.
- **Change-log values of withheld fields.** A field registered with ``withhold`` is written as a constant from now on.
  Rows written before hold its value in the clear or as the unkeyed 48-bit mask, which a guess recovers (0b-05,
  5d-05, 6c-04, 6c-09). Every change-log row on such a model that still holds one is scrubbed with
  ``activity.erasure.scrub_rows`` under the reason ``unkeyed_mask``, which tombstones and seals it and appends one
  ``erase`` record per shard. Rows already carrying the constant or a tombstone are left as they are.

  **A scrubbed row can no longer be rolled back**, as with any erased row: its state is incomplete. Every recording
  and media file carried its filename as a mask, so this ends the rollback of most change rows written before the
  upgrade on those models. ``--dry-run`` names how many objects are affected per model. ``--no-scrub`` recomputes the
  annotation digests only and leaves the trail as it is, for an operator who needs those rollbacks first.

Idempotent: a second run recomputes nothing that changed and finds nothing to scrub. ``--dry-run`` counts both and
writes nothing. Run it once after upgrading, and again after setting or changing ``DIGEST_KEY``.

Usage::

    python manage.py rekey_digests --dry-run
    python manage.py rekey_digests
"""

from __future__ import annotations

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand
from django.db import transaction

_ANNOTATION_MODELS = ("annotations.annotation", "annotations.event", "annotations.interruption", "annotations.label")
_CHUNK = 1000


def _holds_value(value) -> bool:
    """True when a serialised field value is something the trail must not keep: not empty, withheld or tombstoned."""
    from activity.audit import WITHHELD_SENTINEL
    from activity.erasure import ERASED_SENTINEL

    return value not in (None, "", WITHHELD_SENTINEL, ERASED_SENTINEL)


def stale_withheld_values() -> dict[str, tuple[set[str], set[str]]]:
    """Per withheld model label, the object ids whose change-log rows still hold a withheld field, and those fields.

    Reads every change-log row of every model that has withheld fields, a few columns at a time. The result is what
    :func:`activity.erasure.scrub_rows` takes.
    """
    from activity.audit import _WITHHELD_FIELDS
    from activity.models import ObjectChangeLog

    found: dict[str, tuple[set[str], set[str]]] = {}
    for label, fields in sorted(_WITHHELD_FIELDS.items()):
        try:
            model = apps.get_model(label)
        except LookupError:
            continue
        content_type = ContentType.objects.get_for_model(model, for_concrete_model=False)
        rows = (
            ObjectChangeLog.objects.filter(content_type=content_type)
            .exclude(action=ObjectChangeLog.ACTION_ERASE)
            .only("object_id", "before_state", "changes")
        )
        for row in rows.iterator(chunk_size=_CHUNK):
            before = row.before_state or {}
            changes = row.changes or {}
            hit = set()
            for field in fields:
                if _holds_value(before.get(field)):
                    hit.add(field)
                change = changes.get(field)
                if isinstance(change, dict) and (_holds_value(change.get("from")) or _holds_value(change.get("to"))):
                    hit.add(field)
            if hit:
                ids, hit_fields = found.setdefault(label, (set(), set()))
                ids.add(str(row.object_id))
                hit_fields.update(hit)
    return found


def rekey_annotation_digests(*, dry_run: bool) -> dict[str, int]:
    """Recompute ``content_hash`` on every annotation row whose stored value differs; the count per model label."""
    changed: dict[str, int] = {}
    for label in _ANNOTATION_MODELS:
        model = apps.get_model(label)
        count = 0
        queryset = model.objects.order_by("pk")
        if hasattr(model, "codes"):
            queryset = queryset.prefetch_related("codes")
        last_pk = 0
        while True:
            batch = list(queryset.filter(pk__gt=last_pk)[:_CHUNK])
            if not batch:
                break
            last_pk = batch[-1].pk
            stale = []
            for row in batch:
                digest = row.build_content_hash(extra=row._codes_hash_extra())
                if digest != row.content_hash:
                    row.content_hash = digest
                    stale.append(row)
            count += len(stale)
            if stale and not dry_run:
                with transaction.atomic():
                    model.objects.bulk_update(stale, ["content_hash"])
        changed[label] = count
    return changed


class Command(BaseCommand):
    help = "Recompute annotation digests under DIGEST_KEY and scrub change-log values of withheld fields."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Count what would change and write nothing.")
        parser.add_argument(
            "--no-scrub",
            action="store_true",
            help="Recompute annotation digests only; leave the change log, and its rollbacks, as they are.",
        )

    def handle(self, *args, **options):
        from activity.erasure import RowScrub, scrub_rows
        from activity.models import Activity
        from activity.system_activity import with_system_activity

        dry_run = options["dry_run"]
        scrub = not options["no_scrub"]
        with with_system_activity(
            "epicurrents.digests.rekey",
            interface=Activity.Interface.COMMAND,
            metadata={"dry_run": dry_run, "scrub": scrub},
        ) as activity:
            rekeyed = rekey_annotation_digests(dry_run=dry_run)
            stale = stale_withheld_values() if scrub else {}
            scrubbed: dict[str, int] = {}
            if stale and not dry_run:
                scrubbed = scrub_rows(
                    [RowScrub(label, sorted(ids), sorted(fields)) for label, (ids, fields) in sorted(stale.items())],
                    reason="unkeyed_mask",
                )
            if activity is not None:
                activity.metadata = {
                    **(activity.metadata or {}),
                    "annotations_rekeyed": sum(rekeyed.values()),
                    "objects_with_stale_values": sum(len(ids) for ids, _ in stale.values()),
                    "rows_scrubbed": sum(scrubbed.values()),
                }
                activity.save(update_fields=["metadata"])

        for label, count in rekeyed.items():
            verb = "would be recomputed" if dry_run else "recomputed"
            self.stdout.write(f"{label}: {count} digest(s) {verb}")
        for label, (ids, fields) in sorted(stale.items()):
            if dry_run:
                self.stdout.write(
                    f"{label}: {len(ids)} object(s) hold {', '.join(sorted(fields))} in the trail; "
                    "their scrubbed rows could no longer be rolled back"
                )
            else:
                self.stdout.write(f"{label}: {scrubbed.get(label, 0)} change-log row(s) scrubbed")
        if not scrub:
            self.stdout.write("The change log was not scrubbed (--no-scrub).")
        elif not stale:
            self.stdout.write("No change-log row holds a withheld value.")
