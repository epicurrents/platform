"""Management command: reapply_closures — after a database restore, undo what the restore undid.

Usage::

    manage.py reapply_closures [--dry-run] [--end-sessions] [--notify] [--discard-after TIME]
    manage.py reapply_closures --check-time TIME

Erases again the accounts erased since the restored database was taken (``maintenance.erasures``), then closes again
what was revoked, deactivated, trashed or deleted (``maintenance.closures``), files a restore put back included, and
names the accounts whose earlier password or second factor works again. ``scripts/restore.sh`` and
``update.sh --rollback`` run it before the application starts, so it is run by hand only after a restore made some
other way, or again after a failure. It changes nothing when no restore undid anything.

``--discard-after`` is for a restore meant to bring something back: what was closed after TIME (ISO 8601, UTC unless it
has an offset) is left as the restored database has it, now and in every later replay. Account erasures are applied
whatever TIME is, and changed passwords are still named. ``--check-time`` only says whether TIME can be read, so that a
script can ask before it replaces the database. ``--end-sessions`` signs everybody out first: a session that a sign-out
or a changed password ended is valid again after a restore. ``--dry-run`` prints what would be done. ``--notify`` tells
every active superuser what was done, for a restore nobody watches the output of.

The exit status is 3 when the replay ran and something could not be applied; the log names it, and the next run tries it
again. Any other non-zero status means that the replay did not run to its end.
"""

from django.core.management.base import BaseCommand, CommandError

from activity.models import Activity
from maintenance import closures
from maintenance.lock import parse_timestamp
from maintenance.notify import restore_report, send_restore_report

# Told apart from 1, which any refusal or crash exits with, by the scripts that call this.
INCOMPLETE = 3


def _moment(value: str):
    moment = parse_timestamp(value)
    if moment is None:
        raise CommandError(f"{value!r} is not an ISO 8601 time, such as 2026-12-23T08:30.")
    return moment


class Command(BaseCommand):
    help = "After a database restore, erase, delete, trash and revoke again what was closed since the backup was taken."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Print what would be done, and do nothing.")
        parser.add_argument("--notify", action="store_true", help="Also notify every active superuser.")
        parser.add_argument("--discard-after", metavar="TIME", help="Leave open what was closed after TIME, for good.")

        parser.add_argument("--end-sessions", action="store_true", help="Sign everybody out before anything else.")
        parser.add_argument("--check-time", metavar="TIME", help="Only check that TIME can be read, and do nothing.")

    def handle(self, *args, **options):
        dry_run, cut = options["dry_run"], options["discard_after"]
        if options["check_time"] is not None:
            _moment(options["check_time"])
            return
        if cut is not None:
            moment = _moment(cut)
            if dry_run:
                raise CommandError("--discard-after is recorded for good, so it cannot be combined with --dry-run.")
            closures.discard_after(moment)
        if options["end_sessions"] and not dry_run:
            self.stdout.write(f"Sessions ended: {closures.end_sessions()}.")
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
            raise CommandError(
                f"{failed} could not be applied again; see the log, then run this command again.",
                returncode=INCOMPLETE,
            )
