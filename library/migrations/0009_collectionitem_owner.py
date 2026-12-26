"""Record the collection's author on each collection item, so that filing is unique per author.

A constraint cannot reach through the foreign key, so the row repeats the author. The column is filled here and made
required in the next migration: PostgreSQL refuses to alter a table that has pending foreign key checks from an update
in the same transaction.
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.models import OuterRef, Subquery


def backfill_owner(apps, schema_editor):
    """Set ``owner`` on every item, trashed ones included, to the author of its collection."""
    Collection = apps.get_model("library", "Collection")
    CollectionItem = apps.get_model("library", "CollectionItem")
    CollectionItem.objects.filter(owner__isnull=True).update(
        owner_id=Subquery(Collection.objects.filter(pk=OuterRef("collection_id")).values("author_id")[:1])
    )


class Migration(migrations.Migration):
    dependencies = [
        ("library", "0008_datasetitem_added_by"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="collectionitem",
            name="owner",
            field=models.ForeignKey(
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="collection_items",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RunPython(backfill_owner, migrations.RunPython.noop),
    ]
