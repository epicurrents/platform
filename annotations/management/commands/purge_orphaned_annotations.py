"""List, and with ``--delete`` remove, the annotations whose target has been deleted.

An annotation is deleted with its target through the reverse ``GenericRelation`` the target model declares. Media files
and DICOM studies did not declare one until 0.4.0, so purging or erasing them left every annotation on them in the
database, with the text its author typed and nothing it can be reached through. This command finds those rows.

Only targets of a model that declares the relations count. A model may leave them out on purpose, to keep what people
wrote about rows it can regenerate (docs/agent-rules/cross-cutting-rules.md, "GenericFK target cascade pattern"), and
the annotations on those are neither listed nor removed.

Usage::

    python manage.py purge_orphaned_annotations             # count
    python manage.py purge_orphaned_annotations --delete    # remove what was counted
"""

from __future__ import annotations

from collections.abc import Iterator

from django.apps import apps
from django.contrib.contenttypes.fields import GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand
from django.db.models import QuerySet

from annotations.models import Annotation, Event, Interruption, Label

_TYPES = (Annotation, Event, Interruption, Label)
_CHUNK = 500


def _primary_keys(model, names: list[str]) -> dict[str, object]:
    """Map each of *names* to the primary key of *model* it spells, leaving out one that spells none."""
    keys = {}
    for name in names:
        try:
            keys[name] = model._meta.pk.to_python(name)
        except (ValidationError, ValueError, TypeError):
            continue
    return keys


def orphans() -> Iterator[tuple[str, QuerySet]]:
    """Yield a target model's label and a queryset of the annotations of one type on its deleted rows."""
    for model in apps.get_models():
        for relation in model._meta.private_fields:
            if not isinstance(relation, GenericRelation) or relation.related_model not in _TYPES:
                continue
            content_type = ContentType.objects.get_for_model(model, for_concrete_model=relation.for_concrete_model)
            rows = relation.related_model._base_manager.filter(target_content_type=content_type)
            named = list(rows.order_by().values_list("target_object_id", flat=True).distinct())
            for start in range(0, len(named), _CHUNK):
                keys = _primary_keys(model, named[start : start + _CHUNK])
                live = set(model._base_manager.filter(pk__in=keys.values()).values_list("pk", flat=True))
                gone = [name for name, key in keys.items() if key not in live]
                if gone:
                    yield model._meta.label, rows.filter(target_object_id__in=gone)


class Command(BaseCommand):
    help = "Count the annotations whose target has been deleted; --delete removes them."

    def add_arguments(self, parser):
        parser.add_argument("--delete", action="store_true", help="Remove the rows instead of counting them.")

    def handle(self, *args, **options):
        found: dict[tuple[str, str], int] = {}
        batches = list(orphans())
        for label, rows in batches:
            key = (label, rows.model._meta.model_name)
            found[key] = found.get(key, 0) + rows.count()
        for (label, kind), count in sorted(found.items()):
            self.stdout.write(f"{count} {kind}(s) on a deleted {label}")
        total = sum(found.values())
        if not options["delete"]:
            self.stdout.write(f"{total} orphaned annotation(s)." + (" Run again with --delete." if total else ""))
            return

        from activity.models import Activity
        from activity.system_activity import with_system_activity

        with with_system_activity(
            "annotations.orphans.purge", interface=Activity.Interface.COMMAND, metadata={"row_count": total}
        ):
            for _, rows in batches:
                # One at a time, so that each deletion is recorded and takes the codes on the row with it.
                for row in rows.iterator(chunk_size=_CHUNK):
                    row.delete()
        self.stdout.write(self.style.SUCCESS(f"Removed {total} orphaned annotation(s)."))
