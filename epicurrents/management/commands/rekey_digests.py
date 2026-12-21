"""Recompute annotation digests under the digest key and scrub the trail of values it must not keep (S-H3).

Three things a release before keyed digests left behind, which this command settles once:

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
  ``erase`` record per shard. Only the values themselves are scrubbed: a row that holds none, such as every row
  written after the upgrade, is left as it is, with its rollback.

  **A scrubbed row can no longer be rolled back**, as with any erased row: its state is incomplete. A model whose
  withheld field is always set (a recording's or media file's filename, a DICOM header value, an import path) has
  that value on every row, so this ends the rollback of every change row written before the upgrade on those
  models; on others (channels, access rights) only the rows that held a value are scrubbed. ``--dry-run`` names how many objects are affected per model. ``--no-scrub`` recomputes the
  annotation digests only and leaves the trail as it is, for an operator who needs those rollbacks first.

- **Activity metadata.** ``user.search`` rows carried ``query_hash``, a 64-bit unsalted digest of the search text
  (6c-08), and password-reset rows ``email_hash``, an unsalted digest of the address. New rows carry the keyed
  ``query_digest`` and ``email_digest`` instead, so the old keys are unambiguous and are removed. Nothing recomputes
  them: the text is gone. The removal touches no change-log row and no rollback.

Dataset snapshots sealed before keyed digests name an annotation member by its old text digest. They are not
rewritten, because the manifest hash pins them; the snapshot route serves that identity as ``withheld`` instead.
The command counts such snapshots.

A row that holds such a value but does not verify is left unscrubbed and counted. Scrubbing it would leave it unsealed
and failing for good, and two kinds of row fail only until the operator repairs them: a row whose performer a
deletion nulled before the upgrade, which ``restore_performer_keys`` repairs, and an older row a restore brought back
while the unkeyed floor was set, which ``seal_audit_history`` seals with the floor taken out (R1-02). Run both before
this command; it scrubs the rows on its next run. Unlike an erasure, which scrubs a failing row unsealed because the
personal data must go now, the values here were already in the trail before the upgrade. A row that still fails after
the repair keeps its value until it verifies or until ``--scrub-unverified``, run once the alarm has been investigated,
scrubs it unsealed as an erasure would.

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


def _held_fields(row, fields) -> set[str]:
    """The fields among *fields* whose value *row* still holds in ``before_state`` or either side of ``changes``."""
    before = row.before_state or {}
    changes = row.changes or {}
    hit = set()
    for field in fields:
        if _holds_value(before.get(field)):
            hit.add(field)
        change = changes.get(field)
        if isinstance(change, dict) and (_holds_value(change.get("from")) or _holds_value(change.get("to"))):
            hit.add(field)
    return hit


def unverified_stale_rows(stale: dict[str, tuple[set[str], set[str]]]) -> dict[str, int]:
    """Per model label, the change-log rows holding a stale value that fail verification, so a scrub would skip them.

    What ``scrub_rows`` counts into ``unverified`` on a real run, for ``--dry-run``.
    """
    from activity.erasure import _verified_before_scrub
    from activity.models import ObjectChangeLog

    found: dict[str, int] = {}
    for label, (ids, fields) in sorted(stale.items()):
        content_type = ContentType.objects.get_for_model(apps.get_model(label), for_concrete_model=False)
        ids = sorted(ids)
        for start in range(0, len(ids), _CHUNK):
            rows = ObjectChangeLog.objects.filter(
                content_type=content_type, object_id__in=ids[start : start + _CHUNK]
            ).exclude(action=ObjectChangeLog.ACTION_ERASE)
            for row in rows.iterator(chunk_size=_CHUNK):
                if _held_fields(row, fields) and not _verified_before_scrub(row, ()):
                    found[label] = found.get(label, 0) + 1
    return found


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
            hit = _held_fields(row, fields)
            if hit:
                ids, hit_fields = found.setdefault(label, (set(), set()))
                ids.add(str(row.object_id))
                hit_fields.update(hit)
    return found


# Activity metadata keys that held an unkeyed digest of typed text, by the verb that wrote them.
_LEGACY_METADATA_KEYS = (("user.search", "query_hash"), ("user.password.reset.request", "email_hash"))


def drop_legacy_metadata_digests(*, dry_run: bool) -> int:
    """Remove the unkeyed ``query_hash`` / ``email_hash`` from Activity metadata; the number of rows changed."""
    from activity.models import Activity

    changed = 0
    for verb, key in _LEGACY_METADATA_KEYS:
        rows = Activity.objects.filter(verb=verb, metadata__has_key=key).only("pk", "metadata").order_by("pk")
        last_pk = 0
        while True:
            batch = list(rows.filter(pk__gt=last_pk)[:_CHUNK])
            if not batch:
                break
            last_pk = batch[-1].pk
            changed += len(batch)
            if dry_run:
                continue
            for row in batch:
                row.metadata.pop(key, None)
            with transaction.atomic():
                Activity.objects.bulk_update(batch, ["metadata"])
    return changed


def legacy_snapshot_count() -> int:
    """How many dataset snapshots name an annotation member by an unkeyed text digest."""
    from library.api.v1.ninja import served_manifest
    from library.models import DatasetSnapshot

    count = 0
    for manifest in DatasetSnapshot.objects.values_list("manifest", flat=True).iterator(chunk_size=_CHUNK):
        if served_manifest(manifest or []) != (manifest or []):
            count += 1
    return count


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
            "--scrub-unverified",
            action="store_true",
            help="Scrub rows that do not verify as well, leaving them unsealed; for after the alarm is investigated.",
        )
        parser.add_argument(
            "--no-scrub",
            action="store_true",
            help="Recompute annotation digests only; leave the change log, and its rollbacks, as they are.",
        )

    def handle(self, *args, **options):
        from activity.erasure import RowScrub, scrub_rows
        from activity.models import Activity
        from activity.system_activity import with_system_activity
        from epicurrents.digests import digest_key_configured

        dry_run = options["dry_run"]
        scrub = not options["no_scrub"]
        scrub_unverified = options["scrub_unverified"]
        if not digest_key_configured():
            self.stdout.write(
                self.style.WARNING(
                    "DIGEST_KEY is not set: digests are computed under the key derived from SECRET_KEY. "
                    "Run this command again once DIGEST_KEY is set."
                )
            )
        with with_system_activity(
            "epicurrents.digests.rekey",
            interface=Activity.Interface.COMMAND,
            metadata={"dry_run": dry_run, "scrub": scrub},
        ) as activity:
            rekeyed = rekey_annotation_digests(dry_run=dry_run)
            metadata_dropped = drop_legacy_metadata_digests(dry_run=dry_run)
            stale = stale_withheld_values() if scrub else {}
            scrubbed: dict[str, int] = {}
            unverified: dict[str, int] = {}
            if stale and dry_run:
                # Counted whatever the flags; with --scrub-unverified these are the rows a real run scrubs unsealed.
                unverified = unverified_stale_rows(stale)
            elif stale:
                scrubbed = scrub_rows(
                    [RowScrub(label, sorted(ids), sorted(fields)) for label, (ids, fields) in sorted(stale.items())],
                    reason="unkeyed_mask",
                    keep=lambda value: not _holds_value(value),
                    unverified=None if scrub_unverified else unverified,
                )
            if activity is not None:
                activity.metadata = {
                    **(activity.metadata or {}),
                    "annotations_rekeyed": sum(rekeyed.values()),
                    "objects_with_stale_values": sum(len(ids) for ids, _ in stale.values()),
                    "rows_scrubbed": sum(scrubbed.values()),
                    "rows_unverified": sum(unverified.values()),
                    "activity_digests_dropped": metadata_dropped,
                }
                activity.save(update_fields=["metadata"])

        for label, count in rekeyed.items():
            verb = "would be recomputed" if dry_run else "recomputed"
            self.stdout.write(f"{label}: {count} digest(s) {verb}")
        snapshots = legacy_snapshot_count()
        if snapshots:
            self.stdout.write(
                f"library.datasetsnapshot: {snapshots} snapshot(s) name an annotation by its old text digest; "
                "it is served as 'withheld' and the snapshot is left as sealed"
            )
        verb = "would lose" if dry_run else "lost"
        self.stdout.write(f"activity.activity: {metadata_dropped} row(s) {verb} an unkeyed query_hash or email_hash")
        for label, (ids, fields) in sorted(stale.items()):
            if dry_run:
                self.stdout.write(
                    f"{label}: {len(ids)} object(s) hold {', '.join(sorted(fields))} in the trail; "
                    "the rows holding it could no longer be rolled back"
                )
            else:
                self.stdout.write(f"{label}: {scrubbed.get(label, 0)} change-log row(s) scrubbed")
        if unverified and scrub_unverified:
            self.stdout.write(
                self.style.WARNING(
                    f"{sum(unverified.values())} change-log row(s) holding a withheld value do not verify and would "
                    "be scrubbed unsealed (--scrub-unverified); they would fail verification for good."
                )
            )
        elif unverified:
            verb = "would be left" if dry_run else "were left"
            self.stdout.write(
                self.style.WARNING(
                    f"{sum(unverified.values())} change-log row(s) holding a withheld value do not verify and {verb} "
                    "unscrubbed, since a scrubbed row can never be sealed. Straight after the upgrade or a restore of "
                    "a dump from before it, they wait for restore_performer_keys and seal_audit_history (with the "
                    "unkeyed floor out of .env); run those, then this command again. Otherwise they are an integrity "
                    "alarm: run verify_audit_integrity with the floor set and account for every row it names before "
                    "taking the floor out for any reseal, which would seal whatever the rows now hold."
                )
            )
        if not scrub:
            self.stdout.write("The change log was not scrubbed (--no-scrub).")
        elif not stale:
            self.stdout.write("No change-log row holds a withheld value.")
