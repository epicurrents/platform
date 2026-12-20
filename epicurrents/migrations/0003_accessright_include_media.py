"""Add ``AccessRight.include_media`` and keep the federated grants already given on a media file serving.

A federated grant serves media only when its giver acknowledged it on the row. A direct grant on a media file
named the file, so the acknowledgement is taken as given for those that exist; a grant on a dataset did not, so its
media members stop reaching the peer until the giver grants again with the flag.
"""

from django.db import migrations, models


def acknowledge_direct_media_grants(apps, schema_editor):
    """Set the flag on existing federated rows that target a media file."""
    ContentType = apps.get_model("contenttypes", "ContentType")
    AccessRight = apps.get_model("epicurrents", "AccessRight")
    media_type = ContentType.objects.filter(app_label="media", model="mediafile").first()
    if media_type is None:
        return
    AccessRight.objects.filter(content_type=media_type, federated_peer__isnull=False).update(include_media=True)


class Migration(migrations.Migration):
    dependencies = [
        ("contenttypes", "0002_remove_content_type_name"),
        ("epicurrents", "0002_accessright_assessment"),
    ]

    operations = [
        migrations.AddField(
            model_name="accessright",
            name="include_media",
            field=models.BooleanField(
                default=False,
                help_text=(
                    "Federated grants only: serve media files to the peer under this grant, unchanged. A dataset "
                    "granted to a peer without it conveys its signals and none of its media."
                ),
            ),
        ),
        migrations.RunPython(acknowledge_direct_media_grants, migrations.RunPython.noop),
    ]
