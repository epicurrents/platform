"""List the dataset memberships that convey read to nobody, because their adder may no longer share the member.

Adding an object to a dataset shares it, so a membership conveys read only while the account that added it may still
share the object (``library.permissions._conveyed_memberships``). A membership lapses when that account loses its
``can_share`` or ``can_read`` row on the member, the rows expire, the account is erased, or a share guard holds the
member. The row stays, listed to the dataset's managers, until one of them removes it or adds the object again as
someone who may share it.

Run once after the upgrade that introduced ``DatasetItem.added_by`` (migration ``library.0008``), which backfilled every
existing membership with the dataset's author: the memberships listed then are the ones a dataset conveyed before the
upgrade and no longer does. It lists the memberships that convey to nobody whenever it is run.

It also lists, separately, the memberships that convey only because their adder is a superuser who did not write the
member and holds no rows on it. The upgrade credited every existing member to its dataset's author, so where a
superuser authored a dataset those are the members whose real adder is unknown and may not have been able to share
them, and they are the ones that lapse if the adder stops being a superuser. JSON rows carry ``reason``, ``lapsed`` or
``superuser_only``.

Each line names the dataset by hash, the member by its type and its public hash where the model has one (its primary
key otherwise; a recording's and a media file's is its stored name's stem) and the adder by account id. No one is named. Reads only; the run is recorded as an ``Activity`` row
with the counts.

Usage::

    python manage.py lapsed_dataset_members
    python manage.py lapsed_dataset_members --format json
"""

from __future__ import annotations

import json

from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand

from activity.models import Activity
from activity.system_activity import with_system_activity
from epicurrents.permissions import is_integer_key
from library.models import Dataset, DatasetItem


def lapsed_memberships() -> list[dict]:
    """Every membership of a live dataset that conveys read to nobody, as a row of the report."""
    from library.permissions import conveying_memberships

    memberships = DatasetItem.objects.filter(dataset__deleted_at__isnull=True)
    return _report_rows(memberships.exclude(pk__in=conveying_memberships(memberships).values("pk")), "lapsed")


def superuser_conveyed_memberships() -> list[dict]:
    """Every membership of a live dataset that conveys only because its adder is a superuser, as a row of the report.

    The adder is not the member's author and holds no standing ``can_share`` and ``can_read`` rows on it: their superuser
    status alone shares it. The upgrade credited every existing member to its dataset's author, so a dataset a
    superuser authored conveys whatever anyone put in it before, including a member its real adder could only read.
    These are the memberships to check by hand, and the ones that lapse when the adder stops being a superuser.
    """
    from library.permissions import delegation_conditions

    conditions = delegation_conditions()
    memberships = (
        DatasetItem.objects.filter(dataset__deleted_at__isnull=True, added_by__isnull=False)
        .filter(conditions["superuser"])
        .exclude(conditions["author"])
    )
    # Rows count only where they stand; settled per member type, as the resolver does.
    standing = _standing_without_superuser(memberships.filter(conditions["held"]))
    memberships = memberships.exclude(pk__in=standing) if standing else memberships
    return _report_rows(memberships, "superuser_only")


def _standing_without_superuser(memberships) -> list[int]:
    """The ids of *memberships* whose adder holds standing ``can_share`` and ``can_read`` rows on the member, so that
    it would convey without the adder being a superuser.

    Per member type, one query for the rows on every member that target an adder or a group of one, one for the
    adders' groups, and the settling's own: a fixed number whatever the number of memberships.
    """
    from django.contrib.auth import get_user_model
    from django.db.models import Q

    from epicurrents.models import AccessRight
    from epicurrents.permissions import ROW_FIELDS, settle_rows

    by_type: dict[int, list[tuple[int, str, int]]] = {}
    for pk, content_type_id, object_id, adder in memberships.values_list(
        "pk", "content_type_id", "object_id", "added_by_id"
    ):
        by_type.setdefault(content_type_id, []).append((pk, str(object_id), adder))
    if not by_type:
        return []
    adders = {adder for found in by_type.values() for _, _, adder in found}
    groups_of: dict[int, set[int]] = {}
    for user_id, group_id in (
        get_user_model().groups.through.objects.filter(user_id__in=adders).values_list("user_id", "group_id")
    ):
        groups_of.setdefault(group_id, set()).add(user_id)
    standing: list[int] = []
    for content_type_id, found in by_type.items():
        member_ct = ContentType.objects.get_for_id(content_type_id)
        targets = Q(access_target_id__in=adders)
        if groups_of:
            targets |= Q(access_target_group_id__in=list(groups_of))
        rows = list(
            AccessRight.objects.active()
            .filter(content_type=member_ct, object_id__in={object_id for _, object_id, _ in found})
            .filter(targets)
            .values(*ROW_FIELDS)
        )
        effects = settle_rows(member_ct, rows)
        shares: set[tuple[str, int]] = set()
        reads: set[tuple[str, int]] = set()
        for row in rows:
            effect = effects.get(row["pk"])
            if effect is None:
                continue
            target, group = row["access_target_id"], row["access_target_group_id"]
            for adder in {target} if target in adders else groups_of.get(group, set()):
                pair = (str(row["object_id"]), adder)
                if effect.can_share:
                    shares.add(pair)
                if effect.can_read:
                    reads.add(pair)
        both = shares & reads
        standing.extend(pk for pk, object_id, adder in found if (object_id, adder) in both)
    return standing


def _report_rows(memberships, reason: str) -> list[dict]:
    """*memberships* as rows of the report, ordered by dataset, member type and member."""
    datasets = {dataset.pk: dataset.object_hash for dataset in Dataset.objects.filter(deleted_at__isnull=True)}
    found = list(memberships.values_list("dataset_id", "content_type_id", "object_id", "added_by_id"))
    ids_of: dict[int, set[str]] = {}
    for _dataset_id, content_type_id, object_id, _adder in found:
        ids_of.setdefault(content_type_id, set()).add(str(object_id))
    public = {
        content_type_id: _public_ids(ContentType.objects.get_for_id(content_type_id), object_ids)
        for content_type_id, object_ids in ids_of.items()
    }
    rows = []
    for dataset_id, content_type_id, object_id, adder in found:
        if dataset_id not in datasets:
            continue
        member_ct = ContentType.objects.get_for_id(content_type_id)
        rows.append(
            {
                "dataset": datasets[dataset_id],
                "member_type": f"{member_ct.app_label}.{member_ct.model}",
                "member": public[content_type_id].get(str(object_id), str(object_id)),
                "added_by": adder,
                "reason": reason,
            }
        )
    rows.sort(key=lambda row: (row["dataset"], row["member_type"], row["member"]))
    return rows


def _public_ids(member_ct: ContentType, object_ids: set[str]) -> dict[str, str]:
    """The public identifier of each of *object_ids*, for a model that has one."""
    model = member_ct.model_class()
    if model is None:
        return {}
    field_names = {field.name for field in model._meta.concrete_fields}
    keys = [key for key in object_ids if is_integer_key(key)]
    if "object_hash" in field_names:
        return {
            str(pk): value for pk, value in model._base_manager.filter(pk__in=keys).values_list("pk", "object_hash")
        }
    if "stored_name" in field_names:
        # A recording's public hash, and a media file's, is its stored name without the extension.
        rows = model._base_manager.filter(pk__in=keys).values_list("pk", "stored_name")
        return {str(pk): stored_name.split(".", 1)[0] for pk, stored_name in rows}
    return {}


class Command(BaseCommand):
    """List the dataset memberships whose adder may no longer share the member."""

    help = "List dataset memberships that convey read to nobody because their adder may no longer share the member"

    def add_arguments(self, parser):
        parser.add_argument("--format", choices=("text", "json"), default="text")

    def handle(self, *args, **options):
        with with_system_activity(
            "library.dataset.lapsed_report",
            interface=Activity.Interface.COMMAND,
            metadata={"format": options["format"]},
        ) as activity:
            lapsed = lapsed_memberships()
            superuser_only = superuser_conveyed_memberships()
            if activity is not None:
                activity.metadata.update(
                    {
                        "membership_count": len(lapsed),
                        "dataset_count": len({row["dataset"] for row in lapsed}),
                        "superuser_only_count": len(superuser_only),
                    }
                )
                activity.save(update_fields=["metadata"])
        if options["format"] == "json":
            self.stdout.write(json.dumps(lapsed + superuser_only, indent=2))
            return
        if lapsed:
            self._table(lapsed)
            datasets = len({row["dataset"] for row in lapsed})
            self.stdout.write(f"{len(lapsed)} memberships in {datasets} datasets convey read to nobody.")
        else:
            self.stdout.write("Every dataset membership conveys read.")
        if superuser_only:
            self.stdout.write("")
            self._table(superuser_only)
            datasets = len({row["dataset"] for row in superuser_only})
            self.stdout.write(
                f"{len(superuser_only)} memberships in {datasets} datasets convey only because their adder is a "
                "superuser who did not write the member. Check each one: the upgrade took the dataset's author as "
                "its adder, and whoever really added it may not have been able to share it."
            )

    def _table(self, rows: list[dict]) -> None:
        self.stdout.write(f"{'dataset':<34} {'member type':<24} {'member':<34} added by")
        for row in rows:
            adder = "-" if row["added_by"] is None else str(row["added_by"])
            self.stdout.write(f"{row['dataset']:<34} {row['member_type']:<24} {row['member']:<34} {adder}")
