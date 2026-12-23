"""Management command: reapply_closures — after a database restore, undo what the restore undid.

Usage::

    manage.py reapply_closures [--dry-run] [--notify] [--discard-after TIME]

Erases again the accounts erased since the restored database was taken (``maintenance.erasures``), then closes again
what was revoked, deactivated, trashed or deleted (``maintenance.closures``), files a restore put back included, and
names the accounts whose earlier password or second factor works again. ``scripts/restore.sh`` and
``update.sh --rollback`` run it before the application starts, so it is run by hand only after a restore made some
other way, or again after a failure. It changes nothing when no restore undid anything.

``--discard-after`` is for a restore meant to bring something back: what was closed after TIME (ISO 8601, UTC unless it
has an offset) is left as the restored database has it, now and in every later replay. Account erasures are applied
whatever TIME is. ``--dry-run`` prints what would be done. ``--notify`` tells every active superuser what was done, for
a restore nobody watches the output of. The exit status is non-zero when something could not be applied; the log names
it, and the next run tries it again.
"""

from django.core.management.base import BaseCommand, CommandError

from activity.models import Activity
from maintenance import closures
from maintenance.lock import parse_timestamp
from maintenance.notify import restore_report, send_restore_report


class Command(BaseCommand):
    help = "After a database restore, erase, delete, trash and revoke again what was closed since the backup was taken."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Print what would be done, and do nothing.")
        parser.add_argument("--notify", action="store_true", help="Also notify every active superuser.")
        parser.add_argument("--discard-after", metavar="TIME", help="Leave open what was closed after TIME, for good.")

    def handle(self, *args, **options):
        dry_run, cut = options["dry_run"], options["discard_after"]
        if cut is not None:
            moment = parse_timestamp(cut)
            if moment is None:
                raise CommandError("--discard-after takes an ISO 8601 time, such as 2026-12-23T08:30.")
            if dry_run:
                raise CommandError("--discard-after is recorded for good, so it cannot be combined with --dry-run.")
            closures.discard_after(moment)
        result = closures.reapply_all(interface=Activity.Interface.COMMAND, dry_run=dry_run)
        report = restore_report(result)
        self.stdout.write(report or "Nothing to re-apply: the database holds every recorded closure.")
        if dry_run:
            return
        if options["notify"]:
            send_restore_report(result)
        if result["closures"]["credentials"]:
            closures.mark_credentials_reported()
        failed = result["erasures"]["failed"] + result["closures"]["failed"]
        if failed:
            raise CommandError(f"{failed} could not be applied again; see the log, then run this command again.")
