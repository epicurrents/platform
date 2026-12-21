"""Add ``SignalInfo.source_physical_unit``, the author-private original of the unit the pass canonicalises from version 11.

Rows written by an older pass keep it blank: their stored file still holds the unit as written, which the field
``physical_unit`` already shows.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("recordings", "0008_recording_lifecycle"),
    ]

    operations = [
        migrations.AddField(
            model_name="signalinfo",
            name="source_physical_unit",
            field=models.CharField(blank=True, default="", max_length=32),
        ),
    ]
