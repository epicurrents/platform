"""Seal every change row written before the v4 hash, once, so it may still be rolled back (S-H8).

Through v3 a row's hash left out ``before_state`` and the "from" values of ``changes``, which are what a rollback
restores, and a v1 hash needs no key. While a key is configured, ``rollback_change`` therefore refuses a row older
than v4 unless it carries ``legacy_seal``: a keyed HMAC over the whole row as the database holds it when this command
runs (``activity.audit.compute_legacy_seal``). From then on a rewrite of such a row fails verification.

The command trusts the rows as they stand, as ``audit_unkeyed_floor`` does, so run it once right after upgrading,
before setting the floor and before anyone could have written to the database unobserved. It seals only rows that
verify now: a row that fails is listed by count and stays unsealed, so it cannot be rolled back. Rows erased before
the upgrade are sealed as well: under the unkeyed v1 seal nothing else would tell them from a sealed row rewritten as
erased, and the keyed v2 seal leaves out the performer, timestamp, request and project, which a database writer could
otherwise change (R1-03). That holds for a v4 row erased under v2 too, which a database that followed the development
branch between the two can hold. Rows erased under v3, which covers those, are skipped.

Once ``ACTIVITY_HASH_UNKEYED_THROUGH`` is set, an older row without a seal fails verification, so this command seals
nothing: otherwise a database writer could strip a seal, rewrite the row and have the next run seal the forgery. To
seal rows a restore brought back, remove the floor from ``.env``, run the command, and set the floor again; that step
is the operator's, outside the database. The reseal certifies whatever an unsealed row holds, and a stripped seal looks
like a restored row, so on a deployment whose history was sealed run ``verify_audit_integrity`` with the floor set first
and account for every row it names; after restoring a dump from before the upgrade there is nothing to compare.

Usage::

    python manage.py seal_audit_history --dry-run
    python manage.py seal_audit_history
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

_CHUNK = 1000


class Command(BaseCommand):
    help = "Seal change rows older than the v4 hash under the current key, so they may still be rolled back."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Count what would be sealed and write nothing.")

    def handle(self, *args, **options):
        from activity.audit import (
            LEGACY_ERASED_ALGORITHMS,
            STATE_SEALING_ALGORITHMS,
            ActivityHashKeyMissing,
            compute_legacy_seal,
            unkeyed_floor,
            verify_change_hash,
        )
        from activity.models import Activity, ObjectChangeLog
        from activity.system_activity import with_system_activity

        keys = getattr(settings, "ACTIVITY_HASH_KEYS", {}) or {}
        key_version = getattr(settings, "ACTIVITY_HASH_KEY_CURRENT", None)
        if key_version not in keys:
            raise CommandError("No current ACTIVITY_HASH_KEY is configured; there is nothing to seal under.")

        dry_run = options["dry_run"]
        if unkeyed_floor() is not None:
            self.stdout.write(
                self.style.WARNING(
                    "ACTIVITY_HASH_UNKEYED_THROUGH is set, so an unsealed older row fails verification and none is "
                    "sealed. To seal rows a restore brought back, remove the floor from .env, run this command, and "
                    "set the floor again."
                )
            )
        sealed = failed = 0
        rows = (
            # A v1 or v2 erasure needs the seal whatever its row's own hash: verification asks for it on any row
            # erased under either once the floor is set, and a database that followed main between v4 and the v3
            # erased seal holds v4 rows erased under v2.
            ObjectChangeLog.objects.filter(
                Q(erased_at__isnull=True) & ~Q(hash_algorithm__in=STATE_SEALING_ALGORITHMS)
                | Q(erased_hash_algorithm__in=LEGACY_ERASED_ALGORITHMS),
                legacy_seal="",
            ).order_by("pk")
        )
        with with_system_activity(
            "activity.history.seal", interface=Activity.Interface.COMMAND, metadata={"dry_run": dry_run}
        ) as activity:
            last_pk = 0
            while True:
                batch = list(rows.filter(pk__gt=last_pk)[:_CHUNK])
                if not batch:
                    break
                last_pk = batch[-1].pk
                ready = []
                for row in batch:
                    try:
                        intact = verify_change_hash(row)
                    except ActivityHashKeyMissing:
                        intact = False
                    if not intact:
                        failed += 1
                        continue
                    row.legacy_seal = compute_legacy_seal(row, hash_key_version=key_version)
                    row.legacy_seal_key_version = key_version
                    ready.append(row)
                sealed += len(ready)
                if ready and not dry_run:
                    with transaction.atomic():
                        ObjectChangeLog.objects.bulk_update(ready, ["legacy_seal", "legacy_seal_key_version"])
            if activity is not None:
                activity.metadata = {**(activity.metadata or {}), "sealed": sealed, "unverified": failed}
                activity.save(update_fields=["metadata"])

        verb = "would be sealed" if dry_run else "sealed"
        self.stdout.write(f"{sealed} change row(s) {verb}.")
        if failed:
            self.stdout.write(
                self.style.WARNING(
                    f"{failed} row(s) do not verify and were left unsealed; they cannot be rolled back. "
                    "Run verify_audit_integrity to see which shards they are in."
                )
            )
