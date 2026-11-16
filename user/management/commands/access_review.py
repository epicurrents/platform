"""Management command — produce the periodic access review.

Lists every account with its tier, sign-in means, last sign-in, groups, affiliations and project roles, what each
superuser and staff account did over the window, and the changes to accounts and groups in it. An operator reads
it beside the list of people who should have access. See ``user.access_review``.

Reads only. The run is recorded as an ``Activity`` row with the window and the counts, so the trail shows that a
review was produced and when; no account is named there.

Usage::

    python manage.py access_review                       # the last quarter
    python manage.py access_review --days 30
    python manage.py access_review --since 2026-08-01 --format json --output review.json
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from activity.models import Activity
from activity.system_activity import with_system_activity
from user.access_review import access_review, access_review_text

#: A quarter: the cadence a periodic access review usually runs at.
DEFAULT_DAYS = 92


class Command(BaseCommand):
    """List accounts, what they reach, and what changed over a window."""

    help = "Report accounts, their tiers, groups and roles, privileged activity and access changes over a window"

    def add_arguments(self, parser):
        parser.add_argument(
            "--days", type=int, default=DEFAULT_DAYS, help=f"Window length in days (default {DEFAULT_DAYS})"
        )
        parser.add_argument("--since", help="Window start, YYYY-MM-DD; overrides --days")
        parser.add_argument("--format", choices=("text", "json"), default="text")
        parser.add_argument(
            "--output",
            help="Write to this path instead of stdout. The file names accounts: keep it where the review is filed.",
        )

    def handle(self, *args, **options):
        since = self._since(options)
        with with_system_activity(
            "user.access_review",
            interface=Activity.Interface.COMMAND,
            metadata={"since": since.isoformat(), "format": options["format"]},
        ) as activity:
            report = access_review(since=since)
            if activity is not None:
                accounts = report["accounts"]
                activity.metadata.update(
                    {
                        "account_count": len(accounts),
                        "active_count": sum(account["active"] for account in accounts),
                        "superuser_count": sum(account["active"] and account["superuser"] for account in accounts),
                        "flagged_count": sum(bool(account["flags"]) for account in accounts),
                        "account_change_count": len(report["account_changes"]),
                        "group_change_count": len(report["group_changes"]),
                    }
                )
                activity.save(update_fields=["metadata"])
        payload = json.dumps(report, indent=2) if options["format"] == "json" else access_review_text(report)
        if options["output"]:
            with open(options["output"], "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.write("\n")
            self.stdout.write(self.style.SUCCESS(f"Wrote the access review to {options['output']}"))
        else:
            self.stdout.write(payload)

    @staticmethod
    def _since(options) -> datetime:
        if options.get("since"):
            try:
                day = date.fromisoformat(options["since"])
            except ValueError as exc:
                raise CommandError(f"--since must be YYYY-MM-DD, got {options['since']!r}") from exc
            return datetime.combine(day, datetime.min.time(), tzinfo=timezone.get_current_timezone())
        if options["days"] < 1:
            raise CommandError("--days must be at least 1")
        return timezone.now() - timedelta(days=options["days"])
