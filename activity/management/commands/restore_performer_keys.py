"""Put back the performer key that deleting an account nulled in its change rows, where the row's hash names it (S-H9).

Before the key was kept, ``ObjectChangeLog.performed_by`` was ``on_delete=SET_NULL``. Erasing or otherwise deleting an
account nulled ``performed_by_id`` on every row the account performed, and since the key is in every hash payload and
erased seal, each of those rows stopped verifying for good. Every shard the account wrote then reported a chain break
on every integrity run, and a later real break was lost among them.

The column now keeps the key, so this happens no more. This command repairs a deployment where it already happened.
For each row with no performer that does not verify, it tries the keys of accounts that no longer exist (those in the
erasure record in the maintenance spool, and those the trail records as erased or deleted) and writes back the one
under which the row's own hash or erased seal recomputes. The hash is the evidence: a row none of them verifies is left
as it is and counted. A row that held no performer verifies as it stands and is never touched.

Once the unkeyed floor is set, a row older than the v4 hash verifies only with a legacy seal, and these rows were left
unsealed because they failed when ``seal_audit_history`` ran. The command recognises them by their own hash all the
same and prints how many still need a seal; run it before ``seal_audit_history`` on an upgrade, or remove the floor,
run ``seal_audit_history`` and set the floor again afterwards.

The write is a plain update of one column on rows that fail verification today; nothing else on the row changes, and
the run is recorded with its counts.

Usage::

    python manage.py restore_performer_keys --dry-run
    python manage.py restore_performer_keys
"""

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand

_CHUNK = 1000


class Command(BaseCommand):
    help = "Write back the performer key a deleted account's change rows lost, where the row's hash names it."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Count what would be restored and write nothing.")

    def handle(self, *args, **options):
        from activity.audit import ActivityHashKeyMissing, unkeyed_floor, verify_change_hash
        from activity.models import Activity, ObjectChangeLog
        from activity.system_activity import with_system_activity

        dry_run = options["dry_run"]
        candidates = _deleted_account_keys()
        restored = unresolved = need_seal = 0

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
                    match, sealed = _match(row, candidates, verifies)
                    if match is None:
                        unresolved += 1
                        continue
                    # Most recently matched first: an account's rows come in runs, so the next row is likely its too.
                    candidates.remove(match)
                    candidates.insert(0, match)
                    restored += 1
                    if not sealed:
                        need_seal += 1
                    if not dry_run:
                        ObjectChangeLog.objects.filter(pk=row.pk, performed_by_id__isnull=True).update(
                            performed_by_id=match
                        )
            if activity is not None:
                activity.metadata = {
                    **(activity.metadata or {}),
                    "restored": restored,
                    "unresolved": unresolved,
                    "need_seal": need_seal,
                }
                activity.save(update_fields=["metadata"])

        verb = "would be restored" if dry_run else "restored"
        self.stdout.write(f"{restored} change row(s) {verb} to the key of a deleted account.")
        if unresolved:
            self.stdout.write(
                self.style.WARNING(
                    f"{unresolved} row(s) with no performer do not verify under any deleted account's key; they were "
                    "left as they are. Run verify_audit_integrity to see which shards they are in."
                )
            )
        if need_seal and unkeyed_floor() is not None:
            self.stdout.write(
                self.style.WARNING(
                    f"{need_seal} restored row(s) predate the v4 hash and carry no legacy seal, so they still fail "
                    "verification while ACTIVITY_HASH_UNKEYED_THROUGH is set. Remove the floor from .env, run "
                    "seal_audit_history, and set the floor again."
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


def _deleted_account_keys() -> list[int]:
    """Keys of accounts that no longer exist, from the erasure record and the trail's erase and delete rows."""
    from activity.models import ObjectChangeLog
    from maintenance.erasures import read_records

    user_model = get_user_model()
    user_ct = ContentType.objects.get_for_model(user_model)
    keys = {record["user_id"] for record in read_records()}
    gone = ObjectChangeLog.objects.filter(
        content_type=user_ct, action__in=(ObjectChangeLog.ACTION_ERASE, ObjectChangeLog.ACTION_DELETE)
    ).values_list("object_id", flat=True)
    for object_id in gone.iterator():
        if str(object_id).isdigit():
            keys.add(int(object_id))
    # A live account is never a candidate: its rows were never nulled, and a key a restore handed to a new account
    # must not attribute the old one's rows to it.
    live = set(user_model.objects.filter(pk__in=keys).values_list("pk", flat=True))
    return sorted(keys - live)
