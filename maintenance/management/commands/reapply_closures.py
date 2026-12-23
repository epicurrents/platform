"""Management command: reapply_closures — after a database restore, undo what the restore undid.

Usage::

    manage.py reapply_closures [--notify]

Erases again the accounts erased since the restored database was taken (``maintenance.erasures``), then closes again
what was revoked, deactivated, trashed or deleted (``maintenance.closures``), files a restore put back included, and
names the accounts whose earlier password or second factor works again. ``scripts/restore.sh`` runs it before the
application starts and ``update.sh --rollback`` once it has, so it is run by hand only after a restore made some other
way, or again after a failure. It changes nothing when no restore undid anything.

``--notify`` tells every active superuser what was done, for a restore nobody watches the output of. The exit status is
non-zero when something could not be applied; the log names it, and the next run tries it again.
"""

from django.core.management.base import BaseCommand, CommandError

from activity.models import Activity
from maintenance import closures
from maintenance.notify import restore_report, send_restore_report


class Command(BaseCommand):
    help = "After a database restore, erase, delete, trash and revoke again what was closed since the backup was taken."

    def add_arguments(self, parser):
        parser.add_argument("--notify", action="store_true", help="Also notify every active superuser.")

    def handle(self, *args, **options):
        result = closures.reapply_all(interface=Activity.Interface.COMMAND)
        report = restore_report(result)
        self.stdout.write(report or "Nothing to re-apply: the database holds every recorded closure.")
        if options["notify"]:
            send_restore_report(result)
        failed = result["erasures"]["failed"] + result["closures"]["failed"]
        if failed:
            raise CommandError(f"{failed} could not be applied again; see the log, then run this command again.")
