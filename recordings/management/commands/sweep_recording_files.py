"""List, and with ``--delete`` remove, the files in permanent storage that no recording accounts for.

A worker killed during an ingest could leave the file as uploaded in ``RECORDINGS_UPLOAD_PATH``, and until the
deletion paths learned to look for it (``recordings.leftovers.working_files``) removing the row left the file there,
outside every purge and erasure. This command finds those files.

It reports only, unless told to delete, because a missing row is not always a leftover: after a database restored from
a backup, every recording uploaded since that backup is a file without a row, and may be the only copy of it.

Files whose name the platform did not make are never listed. The names listed are random tokens.

Usage::

    python manage.py sweep_recording_files             # list
    python manage.py sweep_recording_files --delete    # remove what the list shows
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from recordings.leftovers import stray_files


class Command(BaseCommand):
    help = "List files in RECORDINGS_UPLOAD_PATH that no recording accounts for; --delete removes them."

    def add_arguments(self, parser):
        parser.add_argument("--delete", action="store_true", help="Remove the files instead of listing them.")
        parser.add_argument(
            "--min-age-hours",
            type=float,
            default=24,
            help="Leave out files written more recently than this (default 24).",
        )

    def handle(self, *args, **options):
        from activity.models import Activity
        from activity.system_activity import with_system_activity

        if options["min_age_hours"] < 1:
            raise CommandError("--min-age-hours must be at least 1: a running import has a file before it has a row.")
        files = list(stray_files(min_age_hours=options["min_age_hours"]))
        if not options["delete"]:
            for path in files:
                self.stdout.write(str(path))
            self.stdout.write(f"{len(files)} file(s) no recording accounts for.")
            if files:
                self.stdout.write(
                    "After a database restore these can be recordings uploaded since the backup. If they are not, "
                    "run again with --delete."
                )
            return

        removed = errors = 0
        with with_system_activity(
            "recordings.files.sweep", interface=Activity.Interface.COMMAND, metadata={"file_count": len(files)}
        ):
            for path in files:
                try:
                    path.unlink(missing_ok=True)
                    removed += 1
                except OSError as exc:
                    errors += 1
                    self.stderr.write(self.style.ERROR(f"  {path}: {exc}"))
        self.stdout.write(self.style.SUCCESS(f"Removed {removed} file(s)."))
        if errors:
            raise CommandError(f"{errors} file(s) could not be removed.")
