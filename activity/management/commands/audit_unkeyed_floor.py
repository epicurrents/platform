"""Print the ``ACTIVITY_HASH_UNKEYED_THROUGH`` value for this deployment's audit trail (0b-02).

An unkeyed (v1) hash or erased seal is a bare SHA-256 that anyone who has read the code can compute, so a database
writer could rewrite any row as v1 and every check passed. ``ACTIVITY_HASH_UNKEYED_THROUGH`` names the highest row id
that may still carry one; rows past it must be keyed. This command finds that id: the largest id among rows hashed
or sealed under v1, or ``0`` when there are none, which is the case for a deployment keyed from its first row.

Run it once after upgrading and put the value in ``.env``. Run it before anyone could have written to the database
unobserved: the value trusts the rows as they stand, and a row rewritten as v1 before it is run is counted as legacy.
Writes nothing.

Usage::

    python manage.py audit_unkeyed_floor
"""

from django.core.management.base import BaseCommand
from django.db.models import Max, Q

from activity.models import ObjectChangeLog


class Command(BaseCommand):
    help = "Print the ACTIVITY_HASH_UNKEYED_THROUGH value: the highest audit row id with an unkeyed hash or seal."

    def handle(self, *args, **options):
        from django.conf import settings

        unkeyed = ObjectChangeLog.objects.filter(Q(hash_algorithm="v1") | Q(erased_hash_algorithm="v1"))
        highest = unkeyed.aggregate(highest=Max("pk"))["highest"] or 0
        count = unkeyed.count()
        self.stdout.write(f"{count} audit row(s) carry an unkeyed hash or seal; the highest id is {highest}.")
        self.stdout.write(f"ACTIVITY_HASH_UNKEYED_THROUGH={highest}")
        current = getattr(settings, "ACTIVITY_HASH_UNKEYED_THROUGH", None)
        if current is not None and current != highest:
            self.stdout.write(
                self.style.WARNING(
                    f"The deployment has ACTIVITY_HASH_UNKEYED_THROUGH={current}. An unkeyed row past it is one "
                    "the floor refuses, which no release writes while a key is configured."
                )
            )
