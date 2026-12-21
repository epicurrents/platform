"""User keys that outlive their accounts: where the user key sequence stands, and what the audit trail still holds.

``ObjectChangeLog.performed_by``, ``Activity.actor`` and ``MaintenancePackage.uploaded_by`` keep a deleted account's
key (S-H9). That is safe only while no new account can be given the same key. A database sequence does not hand a key
out twice, but a sequence moved back does: ``loaddata`` resets it to the highest key the table holds, and a restore
resets it to the dump's. A new account then takes a deleted account's key, with its reads and changes. The integrity
run compares the two values here and reports a sequence that has fallen behind a key still held.
"""

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.models import Max


def user_key_ceiling(*, raise_errors: bool = False) -> int | None:
    """The highest key the user table has handed out, from its sequence; ``None`` where it cannot be read.

    On PostgreSQL the sequence's last value, on SQLite the ``sqlite_sequence`` row. Not the highest live key: an
    account deleted after it was the newest leaves its key above every live one. A database without a readable
    sequence gives ``None``; so does a query that fails, unless *raise_errors* asks for the error, which the
    integrity run reports rather than taking the check as passed.
    """
    model = get_user_model()
    table = model._meta.db_table
    column = model._meta.pk.column
    try:
        with connection.cursor() as cursor:
            if connection.vendor == "postgresql":
                cursor.execute("SELECT pg_get_serial_sequence(%s, %s)", [table, column])
                (sequence,) = cursor.fetchone()
                if not sequence:
                    return None
                # The name comes from the catalogue, already quoted where it needs to be.
                cursor.execute(f"SELECT last_value, is_called FROM {sequence}")
                last_value, is_called = cursor.fetchone()
                return last_value if is_called else last_value - 1
            if connection.vendor == "sqlite":
                cursor.execute("SELECT seq FROM sqlite_sequence WHERE name = %s", [table])
                row = cursor.fetchone()
                return row[0] if row else 0
    except Exception:
        if raise_errors:
            raise
        return None
    return None


def highest_kept_user_key() -> int:
    """The highest user key the audit trail and the package rows hold, live account or not; 0 when none."""
    from activity.models import Activity, ObjectChangeLog
    from maintenance.models import MaintenancePackage

    values = [
        ObjectChangeLog.objects.aggregate(top=Max("performed_by_id"))["top"],
        Activity.including_archived.aggregate(top=Max("actor_id"))["top"],
        MaintenancePackage.objects.aggregate(top=Max("uploaded_by_id"))["top"],
    ]
    return max((value for value in values if value is not None), default=0)


def deleted_user_keys(*, ceiling: int | None = None) -> list[int]:
    """Every key up to the sequence's ceiling that no live account holds, in ascending order.

    These are the keys a deleted account could have held. Without a readable sequence the ceiling is the highest
    of the live keys and the keys the trail holds, which misses an account deleted while it was the newest and never
    named by a kept key; pass *ceiling* to widen it.
    """
    model = get_user_model()
    live = set(model.objects.values_list("pk", flat=True))
    top = ceiling if ceiling is not None else user_key_ceiling()
    if top is None:
        top = max([*live, highest_kept_user_key()], default=0)
    return [key for key in range(1, top + 1) if key not in live]
