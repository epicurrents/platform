"""Put back the performer key that deleting an account nulled in its change rows, where the row's hash names it (S-H9).

Before the key was kept, ``ObjectChangeLog.performed_by`` was ``on_delete=SET_NULL``. Erasing or otherwise deleting an
account nulled ``performed_by_id`` on every row the account performed, and since the key is in every hash payload and
erased seal, each of those rows stopped verifying for good. Every shard the account wrote then reported a chain break
on every integrity run, and a later real break was lost among them.

The column now keeps the key, so this happens no more. This command repairs a deployment where it already happened.
For each row with no performer that does not verify, it tries the keys no live account holds and writes back the one
under which the row's own hash or erased seal recomputes. The hash is the evidence, so the list of keys changes the
cost and nothing else. Keys the trail names as gone come first (the erasure record in the maintenance spool, the user
shard's erase and delete rows, and any ``--user-id``), then every other key up to the user sequence's last value, since
an account deleted from a shell or by the admin outside an audited scope left no row naming it. A row none of them
verifies is left as it is and counted. A row that held no performer verifies as it stands and is never touched.

A row older than the v4 hash that ``seal_audit_history`` passed over, because it failed then, is matched by its own
hash and sealed here under the current key once its key is back, as ``seal_audit_history`` would have sealed it. So the
floor never has to come off, and the order of the two commands on an upgrade does not matter: ``seal_audit_history``
skips what this command sealed. The exposure that remains is a row with no performer whose hash names a deleted
account: an unkeyed v1 row of that shape could have been written by anyone who read the code.

The write touches ``performed_by_id`` and, for an older row, the seal columns, on rows that fail verification today;
the run is recorded with its counts.

Usage::

    python manage.py restore_performer_keys --dry-run
    python manage.py restore_performer_keys [--user-id 6 --user-id 9]
"""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError

_CHUNK = 1000


class Command(BaseCommand):
    help = "Write back the performer key a deleted account's change rows lost, where the row's hash names it."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Count what would be restored and write nothing.")
        parser.add_argument(
            "--user-id",
            type=int,
            action="append",
            default=[],
            help="A deleted account's key to try first; repeatable. Refused for a live account.",
        )

    def handle(self, *args, **options):
        from activity.audit import ActivityHashKeyMissing, verify_change_hash
        from activity.models import Activity, ObjectChangeLog
        from activity.system_activity import with_system_activity

        dry_run = options["dry_run"]
        named = list(dict.fromkeys(options["user_id"]))
        live = set(get_user_model().objects.filter(pk__in=named).values_list("pk", flat=True))
        if live:
            raise CommandError(
                f"An account holds key {', '.join(str(key) for key in sorted(live))}; name deleted ones."
            )
        candidates = _candidate_keys(named)
        seal_version = _seal_key_version()
        restored = unresolved = sealed = unsealed = 0

        def verifies(row, **kwargs) -> bool:
            try:
                return verify_change_hash(row, **kwargs)
            except ActivityHashKeyMissing:
                return False

        with with_system_activity(
            "activity.history.restore_performers", interface=Activity.Interface.COMMAND, metadata={"dry_run": dry_run}
        ) as activity:
            rows = ObjectChangeLog.objects.filter(performed_by_id__isnull=True).order_by("pk")
            last_pk = 0
            while True:
                batch = list(rows.filter(pk__gt=last_pk)[:_CHUNK])
                if not batch:
                    break
                last_pk = batch[-1].pk
                for row in batch:
                    if verifies(row):
                        continue
                    match, complete = _match(row, candidates, verifies)
                    if match is None:
                        unresolved += 1
                        continue
                    # Most recently matched first: an account's rows come in runs, so the next row is likely its too.
                    candidates.remove(match)
                    candidates.insert(0, match)
                    restored += 1
                    fields = {"performed_by_id": match}
                    if not complete:
                        row.performed_by_id = match
                        seal = _seal(row, seal_version, verifies)
                        if seal is None:
                            unsealed += 1
                        else:
                            fields.update(seal)
                            sealed += 1
                    if not dry_run:
                        ObjectChangeLog.objects.filter(pk=row.pk, performed_by_id__isnull=True).update(**fields)
            if activity is not None:
                activity.metadata = {
                    **(activity.metadata or {}),
                    "restored": restored,
                    "sealed": sealed,
                    "unresolved": unresolved,
                    "unsealed": unsealed,
                }
                activity.save(update_fields=["metadata"])

        verb = "would be restored" if dry_run else "restored"
        self.stdout.write(f"{restored} change row(s) {verb} to the key of a deleted account, {sealed} of them sealed.")
        if unresolved:
            self.stdout.write(
                self.style.WARNING(
                    f"{unresolved} row(s) with no performer do not verify under any key a live account does not hold; "
                    "they were left as they are. Run verify_audit_integrity to see which shards they are in."
                )
            )
        if unsealed:
            self.stdout.write(
                self.style.WARNING(
                    f"{unsealed} restored row(s) predate the v4 hash and could not be sealed, since no current "
                    "ACTIVITY_HASH_KEY is configured. Run this command again once one is."
                )
            )


def _match(row, candidates: list[int], verifies) -> tuple[int | None, bool]:
    """The key under which *row* verifies, and whether it verified with every seal it needs.

    The row is tried with its seal requirement first. Without it, only a row that carries no legacy seal is tried:
    a seal written while the key was null covers the null, and a key that disagrees with it is no match.
    """
    for relaxed in (False, True):
        if relaxed and row.legacy_seal:
            break
        for candidate in candidates:
            row.performed_by_id = candidate
            try:
                if verifies(row, seal_required=not relaxed):
                    return candidate, not relaxed
            finally:
                row.performed_by_id = None
    return None, False


def _seal_key_version() -> int | None:
    keys = getattr(settings, "ACTIVITY_HASH_KEYS", {}) or {}
    version = getattr(settings, "ACTIVITY_HASH_KEY_CURRENT", None)
    return version if version in keys else None


def _seal(row, key_version: int | None, verifies) -> dict | None:
    """The legacy-seal columns for *row*, its key restored, as ``seal_audit_history`` writes them; ``None`` if unkeyed.

    Only a row the restore matched by its own hash reaches here, so the seal states what that hash already shows. The
    row is checked again with the seal in place, so a seal that would not verify is never written.
    """
    from activity.audit import compute_legacy_seal

    if key_version is None:
        return None
    row.legacy_seal = compute_legacy_seal(row, hash_key_version=key_version)
    row.legacy_seal_key_version = key_version
    if not verifies(row):
        return None
    return {"legacy_seal": row.legacy_seal, "legacy_seal_key_version": key_version}


def _candidate_keys(named: list[int]) -> list[int]:
    """Keys no live account holds: those named, then those the trail names as gone, then every other one."""
    from activity.models import ObjectChangeLog
    from activity.user_keys import deleted_user_keys
    from maintenance.erasures import read_records

    user_ct = ContentType.objects.get_for_model(get_user_model())
    known = {record["user_id"] for record in read_records()}
    gone = ObjectChangeLog.objects.filter(
        content_type=user_ct, action__in=(ObjectChangeLog.ACTION_ERASE, ObjectChangeLog.ACTION_DELETE)
    ).values_list("object_id", flat=True)
    for object_id in gone.iterator():
        if str(object_id).isdigit():
            known.add(int(object_id))
    ceiling = max([*named, *known], default=0)
    rest = deleted_user_keys()
    if rest and ceiling > rest[-1]:
        rest = deleted_user_keys(ceiling=ceiling)
    others = set(rest)
    first = [*named, *sorted((known & others) - set(named))]
    return [*first, *(key for key in rest if key not in set(first))]
