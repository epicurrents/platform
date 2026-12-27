"""Add ``AccessRight.can_annotate``, given to every user and group grant that reads.

Reading an object was enough to annotate it before the right existed, so each of those grants keeps what it allowed.
Share-token and peer grants are left without it: neither could annotate, and the constraint refuses it.
"""

from django.db import migrations, models
from django.db.models import Q


def keep_annotating_for_readers(apps, schema_editor):
    """Set the flag on the user and group rows that read."""
    AccessRight = apps.get_model("epicurrents", "AccessRight")
    AccessRight.objects.filter(
        Q(access_target__isnull=False) | Q(access_target_group__isnull=False), can_read=True
    ).update(can_annotate=True)


class Migration(migrations.Migration):
    dependencies = [
        ("epicurrents", "0003_accessright_include_media"),
    ]

    operations = [
        migrations.AddField(
            model_name="accessright",
            name="can_annotate",
            field=models.BooleanField(
                default=False,
                help_text=(
                    "Add annotations to the object, which the target must also be able to read. "
                    "Only a user or group grant can carry it."
                ),
            ),
        ),
        migrations.AddConstraint(
            model_name="accessright",
            constraint=models.CheckConstraint(
                condition=Q(can_annotate=False)
                | Q(("federated_peer__isnull", True), ("public_share_token__isnull", True)),
                name="access_right_annotate_needs_account",
            ),
        ),
        migrations.RunPython(keep_annotating_for_readers, migrations.RunPython.noop),
    ]
