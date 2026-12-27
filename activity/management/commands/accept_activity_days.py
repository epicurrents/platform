"""Accept days of the activity record that fail against their digest, after looking into them.

The daily integrity check reports a day whose ``Activity`` rows are not as they were sealed, and a day sealed late, on
every run until it is settled. This command settles the failing days of a range by sealing them again as they are now
(``activity.digests.accept_days``). It runs from a shell only, never from the web interface, since accepting a day is
what somebody who had changed it would want.
"""

from datetime import date

from django.core.management.base import BaseCommand, CommandError


def _day(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise CommandError(f"{value!r} is not a date like 2026-03-05.") from error


class Command(BaseCommand):
    help = "Seal again, as they are now, the days of activity rows that fail against their digest."

    def add_arguments(self, parser):
        parser.add_argument("first", help="The first day, in UTC, as YYYY-MM-DD.")
        parser.add_argument("last", nargs="?", help="The last day of the range. Default: the first.")

    def handle(self, *args, **options):
        from activity.digests import accept_days
        from activity.models import Activity
        from activity.system_activity import with_system_activity

        first = _day(options["first"])
        last = _day(options["last"]) if options["last"] else first
        if last < first:
            raise CommandError("The last day is before the first.")
        with with_system_activity(
            "activity.digest.accept",
            interface=Activity.Interface.COMMAND,
            metadata={"first_day": first.isoformat(), "last_day": last.isoformat()},
        ):
            accepted = accept_days(first, last)
        for day in accepted:
            self.stdout.write(f"Accepted {day.isoformat()}.")
        if not accepted:
            self.stdout.write("No sealed day in that range fails.")
