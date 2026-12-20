"""List the dataset memberships that convey read to nobody, because their adder may no longer share the member.

Adding an object to a dataset shares it, so a membership conveys read only while the account that added it may still
share the object (``library.permissions._conveyed_memberships``). A membership lapses when that account loses its
``can_share`` or ``can_read`` row on the member, the rows expire, the account is erased, or a share guard holds the
member. The row stays, listed to the dataset's managers, until one of them removes it or adds the object again as
someone who may share it.

Run once after the upgrade that introduced ``DatasetItem.added_by`` (migration ``library.0008``), which backfilled every
existing membership with the dataset's author: the memberships listed then are the ones a dataset conveyed before the
upgrade and no longer does. It lists the memberships that convey to nobody whenever it is run.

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
from library.models import Dataset, DatasetItem
from library.permissions import lapsed_member_ids


def lapsed_memberships() -> list[dict]:
    """Every membership of a live dataset that conveys read to nobody, as a row of the report."""
    rows = []
    pairs = (
        DatasetItem.objects.filter(dataset__deleted_at__isnull=True)
        .values_list("dataset_id", "content_type_id")
        .distinct()
        .order_by("dataset_id", "content_type_id")
    )
    datasets = {dataset.pk: dataset for dataset in Dataset.objects.filter(deleted_at__isnull=True)}
    for dataset_id, content_type_id in pairs:
        dataset = datasets.get(dataset_id)
        if dataset is None:
            continue
        member_ct = ContentType.objects.get_for_id(content_type_id)
        lapsed = lapsed_member_ids(dataset, member_ct)
        if not lapsed:
            continue
        public_ids = _public_ids(member_ct, lapsed)
        adders = dict(
            DatasetItem.objects.filter(
                dataset=dataset, content_type=member_ct, object_id__in=sorted(lapsed)
            ).values_list("object_id", "added_by_id")
        )
        for object_id in sorted(lapsed):
            rows.append(
                {
                    "dataset": dataset.object_hash,
                    "member_type": f"{member_ct.app_label}.{member_ct.model}",
                    "member": public_ids.get(object_id, object_id),
                    "added_by": adders.get(object_id),
                }
            )
    return rows


def _public_ids(member_ct: ContentType, object_ids: set[str]) -> dict[str, str]:
    """The public identifier of each of *object_ids*, for a model that has one."""
    model = member_ct.model_class()
    if model is None:
        return {}
    field_names = {field.name for field in model._meta.concrete_fields}
    keys = [key for key in object_ids if key.isdigit()]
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
            rows = lapsed_memberships()
            if activity is not None:
                activity.metadata.update(
                    {"membership_count": len(rows), "dataset_count": len({row["dataset"] for row in rows})}
                )
                activity.save(update_fields=["metadata"])
        if options["format"] == "json":
            self.stdout.write(json.dumps(rows, indent=2))
            return
        if not rows:
            self.stdout.write("Every dataset membership conveys read.")
            return
        self.stdout.write(f"{'dataset':<34} {'member type':<24} {'member':<34} added by")
        for row in rows:
            adder = "-" if row["added_by"] is None else str(row["added_by"])
            self.stdout.write(f"{row['dataset']:<34} {row['member_type']:<24} {row['member']:<34} {adder}")
        datasets = len({row["dataset"] for row in rows})
        self.stdout.write(f"{len(rows)} memberships in {datasets} datasets convey read to nobody.")
