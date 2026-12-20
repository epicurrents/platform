"""Record who added each dataset member, and backfill the existing members.

A membership conveys read only while its adder may still share the member, so every row needs an adder. Existing rows
take the dataset's author, which keeps a dataset conveying what its author may share and leaves the rest to the
read-time check. A submission pool's recordings were added by the ingest as the system user and take their author, the
system user, so a pool keeps conveying to its curators' grantees. ``manage.py lapsed_dataset_members`` lists the
memberships that convey to nobody after the backfill.

The backfill is two bulk updates with no audit rows: a migration runs outside any audited scope, and the change log of
a membership starts from the state the migration leaves.
"""

from django.conf import settings
from django.db import migrations, models
from django.db.models import BigIntegerField, OuterRef, Subquery
from django.db.models.functions import Cast


def backfill_added_by(apps, schema_editor):
    """Set ``added_by`` on every member: a pool's recordings to their author, everything else to the dataset's."""
    ContentType = apps.get_model("contenttypes", "ContentType")
    Dataset = apps.get_model("library", "Dataset")
    DatasetItem = apps.get_model("library", "DatasetItem")
    Recording = apps.get_model("recordings", "Recording")

    recording_ct = ContentType.objects.filter(app_label="recordings", model="recording").first()
    if recording_ct is not None:
        DatasetItem.objects.filter(
            added_by__isnull=True, content_type=recording_ct, object_id__regex=r"^[0-9]+$"
        ).exclude(dataset__submission_profile="").update(
            added_by_id=Subquery(
                Recording.objects.filter(pk=Cast(OuterRef("object_id"), BigIntegerField())).values("author_id")[:1]
            )
        )
    DatasetItem.objects.filter(added_by__isnull=True).update(
        added_by_id=Subquery(Dataset.objects.filter(pk=OuterRef("dataset_id")).values("author_id")[:1])
    )


class Migration(migrations.Migration):
    dependencies = [
        ("library", "0007_dataset_item_position"),
        ("recordings", "0002_deidentification_record_and_submissions"),
        ("contenttypes", "0002_remove_content_type_name"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="datasetitem",
            name="added_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=models.deletion.SET_NULL,
                related_name="dataset_items_added",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RunPython(backfill_added_by, migrations.RunPython.noop),
    ]
