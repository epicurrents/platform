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

A row whose own hash or seal holds with no performer is never touched, even when it fails for want of a legacy
seal: its hash does not name a performer (an erasure sealed under v1 or v2 leaves the key out), so any key would match.

A row older than the v4 hash that ``seal_audit_history`` passed over, because it failed then, still lacks a legacy seal
once its key is back. Such a row is restored only where it then verifies, which is while the floor
(``ACTIVITY_HASH_UNKEYED_THROUGH``) is unset; ``seal_audit_history`` seals it afterwards. ``--seal`` seals it under the
current key in the same run. Either is a trust step: a hash before v4 does not cover ``before_state`` or the "from"
values of ``changes``, so the seal certifies them as they stand. ``--seal`` is therefore refused while the floor is
set, as ``seal_audit_history`` seals nothing then (R1-01): otherwise a database writer could strip a seal, rewrite the
state of a deleted account's row and null its performer, and the documented remedy for that symptom would seal the
forgery. Taking the floor out of ``.env`` for the run is the operator's step, outside the database. Run this command
before ``rekey_digests``, whose scrub leaves a row that fails verification as it is.

The write touches ``performed_by_id`` and, for an older row, the seal columns, on rows that fail verification today;
the run is recorded with its counts.

Usage::

    python manage.py restore_performer_keys --dry-run
    python manage.py restore_performer_keys [--user-id 6 --user-id 9] [--seal]
"""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError

from epicurrents.permissions import is_integer_key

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
        parser.add_argument(
            "--seal",
            action="store_true",
            help="Seal the older rows restored under the current key, trusting their state as it stands. Refused while "
            "ACTIVITY_HASH_UNKEYED_THROUGH is set.",
        )

    def handle(self, *args, **options):
        from activity.audit import ActivityHashKeyMissing, compute_legacy_seal, unkeyed_floor, verify_change_hash
        from activity.models import Activity, ObjectChangeLog
        from activity.system_activity import with_system_activity

        dry_run = options["dry_run"]
        named = list(dict.fromkeys(options["user_id"]))
        live = set(get_user_model().objects.filter(pk__in=named).values_list("pk", flat=True))
        if live:
            raise CommandError(
                f"An account holds key {', '.join(str(key) for key in sorted(live))}; name deleted ones."
            )
        if options["seal"] and unkeyed_floor() is not None:
            raise CommandError(
                "ACTIVITY_HASH_UNKEYED_THROUGH is set, so --seal is refused: it would seal a row a database writer "
                "rewrote since the floor was set. Remove the floor from .env, recreate the containers "
                "(docker compose up -d, with COMPOSE_FILE set on production; a restart keeps the old value), run this "
                "command and seal_audit_history, then set the floor again."
            )
        candidates = _candidate_keys(named)
        seal_version = _seal_key_version() if options["seal"] else None
        restored = unresolved = sealed = held = 0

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
                    if verifies(row) or (not row.legacy_seal and verifies(row, seal_required=False)):
                        # Intact, or failing only for want of a legacy seal: the hash holds without a performer. A
                        # legacy seal covers the performer, so a sealed row goes on to be matched under it.
                        continue
                    match = _match(row, candidates, verifies)
                    if match is None:
                        unresolved += 1
                        continue
                    # Most recently matched first: an account's rows come in runs, so the next row is likely its too.
                    candidates.remove(match)
                    candidates.insert(0, match)
                    row.performed_by_id = match
                    fields = {"performed_by_id": match}
                    if seal_version is not None and _seal_eligible(row):
                        row.legacy_seal = compute_legacy_seal(row, hash_key_version=seal_version)
                        row.legacy_seal_key_version = seal_version
                        fields.update(legacy_seal=row.legacy_seal, legacy_seal_key_version=seal_version)
                    if not verifies(row):
                        # Written now it would still fail, and a later run looks only at rows with no performer.
                        held += 1
                        continue
                    restored += 1
                    sealed += "legacy_seal" in fields
                    if not dry_run:
                        ObjectChangeLog.objects.filter(pk=row.pk, performed_by_id__isnull=True).update(**fields)
            if activity is not None:
                activity.metadata = {
                    **(activity.metadata or {}),
                    "restored": restored,
                    "sealed": sealed,
                    "unresolved": unresolved,
                    "held": held,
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
        if held:
            self.stdout.write(
                self.style.WARNING(
                    f"{held} row(s) match a deleted account's key but predate the v4 hash and would still fail "
                    "verification without a legacy seal, so they were left as they are. On a deployment whose history "
                    "was sealed and whose floor was set, that is an integrity alarm unless a restore of a dump from "
                    "before the upgrade explains it: a stripped seal looks the same. Run verify_audit_integrity with "
                    "the floor set and account for every row it names. Only then remove the floor from .env, recreate "
                    "the containers (docker compose up -d, with COMPOSE_FILE set on production; a restart keeps the "
                    "old value), run this command and seal_audit_history, and set the floor again; the reseal certifies "
                    "whatever the rows hold."
                )
            )


def _match(row, candidates: list[int], verifies) -> int | None:
    """The key under which *row*'s own hash or erased seal recomputes, its legacy-seal requirement aside.

    A row that carries a legacy seal is matched only with the seal: one written while the key was null covers the
    null, and a key that disagrees with it is no match.
    """
    seal_required = bool(row.legacy_seal)
    for candidate in candidates:
        row.performed_by_id = candidate
        try:
            if verifies(row, seal_required=seal_required):
                return candidate
        finally:
            row.performed_by_id = None
    return None


def _seal_key_version() -> int | None:
    keys = getattr(settings, "ACTIVITY_HASH_KEYS", {}) or {}
    version = getattr(settings, "ACTIVITY_HASH_KEY_CURRENT", None)
    return version if version in keys else None


def _seal_eligible(row) -> bool:
    """Whether ``seal_audit_history`` would seal *row*: unsealed, and older than v4 or erased under a v1 or v2 seal."""
    from activity.audit import LEGACY_ERASED_ALGORITHMS, STATE_SEALING_ALGORITHMS

    if row.legacy_seal:
        return False
    if row.erased_at is not None:
        return row.erased_hash_algorithm in LEGACY_ERASED_ALGORITHMS
    return row.hash_algorithm not in STATE_SEALING_ALGORITHMS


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
        if is_integer_key(object_id):
            known.add(int(object_id))
    ceiling = max([*named, *known], default=0)
    rest = deleted_user_keys()
    if ceiling > (rest[-1] if rest else 0):
        # A sequence moved back can sit below a key the trail names; every key between is then live or deleted.
        rest = deleted_user_keys(ceiling=ceiling)
    others = set(rest)
    first = [*named, *sorted((known & others) - set(named))]
    taken = set(first)
    return [*first, *(key for key in rest if key not in taken)]
