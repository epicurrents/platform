"""The periodic access review: who holds an account, what it reaches, and what changed since the last review.

An operator reads this beside the list of people who should have access and deactivates what is no longer needed.
It gathers what that comparison takes and what is otherwise spread over the account surface and the audit trail:

- every account, with its tier, how it signs in, when it last did, the groups and affiliations it belongs to and
  the project roles those groups carry (``user.roles``);
- what each superuser and staff account did over the window, as request counts from the ``Activity`` trail;
- the changes to access over the window: accounts created and deleted, changes of tier or activation and of group
  membership from ``ObjectChangeLog``, and groups created, changed and deleted from the ``Activity`` trail.

Reads only, and decides nothing: the flags mark accounts worth a look, and an account that carries none is not
thereby in order. Archived activity rows are read as well as live ones, since the archiver's window may be shorter
than the review's. The report names accounts, so it is personal data wherever it is written.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.db.models import Count, Max, Q
from django.utils import timezone

from activity.models import Activity, ObjectChangeLog
from epicurrents.permissions import is_integer_key
from user.audit_digests import GROUP_MEMBERSHIP_DIGEST_KEY
from user.models import Affiliation
from user.roles import read_group_roles

#: The account fields whose change is a change of access.
ACCESS_FIELDS = ("is_active", "is_staff", "is_superuser")
#: The group administration verbs that change what a group is or carries. Membership is read from the change log.
GROUP_VERBS = ("user.group.create", "user.group.update", "user.group.delete")
_READ_METHODS = ("", "GET", "HEAD", "OPTIONS")

FLAG_NEVER_SIGNED_IN = "never_signed_in"
FLAG_DORMANT = "dormant"


def _day(value: datetime | None) -> str | None:
    return timezone.localtime(value).date().isoformat() if value else None


def _accounts(since: datetime) -> list[dict[str, Any]]:
    groups = list(Group.objects.all())
    roles = read_group_roles(groups)
    affiliations = set(Affiliation.objects.values_list("group_id", flat=True))
    users = (
        get_user_model()
        .objects.prefetch_related("groups", "external_identities")
        .select_related("two_factor")
        .order_by("username")
    )
    rows = []
    for user in users:
        member_of = sorted(user.groups.all(), key=lambda group: group.name)
        carried: dict[str, set[str]] = defaultdict(set)
        for group in member_of:
            for key, value in roles.get(group.pk, {}).items():
                if value:
                    carried[key].add(value)
        credential = getattr(user, "two_factor", None)
        flags = []
        if user.is_active and user.last_login is None:
            flags.append(FLAG_NEVER_SIGNED_IN)
        elif user.is_active and user.last_login < since:
            flags.append(FLAG_DORMANT)
        rows.append(
            {
                "id": user.pk,
                "username": user.get_username(),
                "active": user.is_active,
                "superuser": user.is_superuser,
                "staff": user.is_staff,
                "joined": _day(user.date_joined),
                "last_login": _day(user.last_login),
                "password": user.has_usable_password(),
                "second_factor": bool(credential and credential.confirmed_at),
                "external_login": bool(user.external_identities.all()),
                "groups": [group.name for group in member_of if group.pk not in affiliations],
                "affiliations": [group.name for group in member_of if group.pk in affiliations],
                "roles": {key: sorted(values) for key, values in sorted(carried.items())},
                "flags": flags,
            }
        )
    return rows


def _privileged_activity(accounts: list[dict[str, Any]], since: datetime) -> list[dict[str, Any]]:
    privileged = [account for account in accounts if account["superuser"] or account["staff"]]
    counts = {
        row["actor_id"]: row
        for row in Activity.including_archived.filter(
            actor_id__in=[account["id"] for account in privileged], created_at__gte=since
        )
        .values("actor_id")
        .annotate(
            requests=Count("pk"),
            writes=Count("pk", filter=~Q(method__in=_READ_METHODS)),
            last=Max("created_at"),
        )
    }
    return [
        {
            "id": account["id"],
            "username": account["username"],
            "active": account["active"],
            "superuser": account["superuser"],
            "requests": counts.get(account["id"], {}).get("requests", 0),
            "writes": counts.get(account["id"], {}).get("writes", 0),
            "last_activity": _day(counts.get(account["id"], {}).get("last")),
        }
        for account in privileged
    ]


def _account_changes(since: datetime, names: dict[int, str]) -> list[dict[str, Any]]:
    """Accounts created and deleted, and changes of tier, activation or membership, oldest first."""
    content_type = ContentType.objects.get_for_model(get_user_model(), for_concrete_model=False)
    rows = []
    for change in ObjectChangeLog.objects.filter(content_type=content_type, created_at__gte=since).order_by(
        "created_at", "pk"
    ):
        fields = {
            field: (change.changes or {}).get(field, {}).get("to")
            for field in ACCESS_FIELDS
            if field in (change.changes or {})
        }
        membership = GROUP_MEMBERSHIP_DIGEST_KEY in (change.extra_payload or {})
        if change.action == ObjectChangeLog.ACTION_MODIFY and not fields and not membership:
            continue
        subject = int(change.object_id) if is_integer_key(change.object_id) else None
        rows.append(
            {
                "date": _day(change.created_at),
                "action": change.action,
                "account_id": subject,
                "account": names.get(subject),
                "fields": fields,
                "membership": membership,
                "by_id": change.performed_by_id,
                "by": names.get(change.performed_by_id),
            }
        )
    return rows


def _group_changes(since: datetime, names: dict[int, str]) -> list[dict[str, Any]]:
    """Groups created, changed and deleted, oldest first. A refused request changed nothing and is left out."""
    rows = Activity.including_archived.filter(verb__in=GROUP_VERBS, created_at__gte=since).exclude(status_code__gte=400)
    return [
        {
            "date": _day(row.created_at),
            "verb": row.verb,
            "target": row.target_identifier,
            "by_id": row.actor_id,
            "by": names.get(row.actor_id),
        }
        for row in rows.order_by("created_at", "pk")
    ]


def access_review(*, since: datetime) -> dict[str, Any]:
    """The review over the window that opened at *since*. See the module docstring for what it holds."""
    accounts = _accounts(since)
    names = {account["id"]: account["username"] for account in accounts}
    return {
        "generated": timezone.now().isoformat(),
        "since": since.isoformat(),
        "accounts": accounts,
        "privileged": _privileged_activity(accounts, since),
        "account_changes": _account_changes(since, names),
        "group_changes": _group_changes(since, names),
    }


def _yes(value: bool) -> str:
    return "yes" if value else "-"


def _name(name: str | None, pk: int | None) -> str:
    if name:
        return name
    return f"#{pk} (gone)" if pk is not None else "-"


def access_review_text(report: dict[str, Any]) -> str:
    """The review as the plain-text document an operator reads and files."""
    accounts = report["accounts"]
    active = [account for account in accounts if account["active"]]
    flagged = [account for account in accounts if account["flags"]]
    lines = [
        f"Access review, generated {report['generated'][:10]}, window since {report['since'][:10]}",
        (
            f"{len(accounts)} accounts, {len(active)} active, "
            f"{sum(account['superuser'] for account in active)} active superusers, {len(flagged)} flagged"
        ),
        "",
        "ACCOUNTS",
    ]
    for account in accounts:
        tier = "superuser" if account["superuser"] else "staff" if account["staff"] else "user"
        sign_in = [
            name
            for name, held in (
                ("password", account["password"]),
                ("second factor", account["second_factor"]),
                ("external login", account["external_login"]),
            )
            if held
        ]
        roles = "; ".join(f"{key}: {', '.join(values)}" for key, values in account["roles"].items())
        lines += [
            f"{account['username']} (#{account['id']}): {tier}, {'active' if account['active'] else 'INACTIVE'}"
            + (f"  [{', '.join(account['flags'])}]" if account["flags"] else ""),
            (
                f"    joined {account['joined']}, last sign-in {account['last_login'] or 'never'}, "
                f"signs in with: {', '.join(sign_in) or 'nothing'}"
            ),
            f"    affiliations: {', '.join(account['affiliations']) or '-'}",
            f"    groups: {', '.join(account['groups']) or '-'}",
            f"    roles: {roles or '-'}",
        ]
    lines += ["", "SUPERUSER AND STAFF ACTIVITY IN THE WINDOW"]
    lines.append(f"{'account':<32} {'superuser':<9} {'active':<6} {'requests':>8} {'writes':>6} last")
    for row in report["privileged"]:
        lines.append(
            f"{row['username']:<32} {_yes(row['superuser']):<9} {_yes(row['active']):<6} {row['requests']:>8} "
            f"{row['writes']:>6} {row['last_activity'] or '-'}"
        )
    lines += ["", "ACCOUNT CHANGES IN THE WINDOW"]
    for change in report["account_changes"]:
        what = [f"{field} -> {value}" for field, value in change["fields"].items()]
        if change["membership"]:
            what.append("group membership")
        lines.append(
            f"{change['date']} {change['action']:<8} {_name(change['account'], change['account_id'])}"
            f"{': ' + ', '.join(what) if what else ''} (by {_name(change['by'], change['by_id'])})"
        )
    if not report["account_changes"]:
        lines.append("none")
    lines += ["", "GROUP CHANGES IN THE WINDOW"]
    for change in report["group_changes"]:
        lines.append(
            f"{change['date']} {change['verb']} {change['target'] or '-'} (by {_name(change['by'], change['by_id'])})"
        )
    if not report["group_changes"]:
        lines.append("none")
    return "\n".join(lines)
