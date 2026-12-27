"""Add the daily digests of the activity record."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("activity", "0003_keep_user_keys"),
    ]

    operations = [
        migrations.CreateModel(
            name="ActivityDigest",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("day", models.DateField()),
                ("row_count", models.PositiveIntegerField()),
                ("digest", models.CharField(max_length=64)),
                ("accepted", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("accepted", False)),
                        fields=("day",),
                        name="activity_digest_unique_day",
                    )
                ],
            },
        ),
    ]
