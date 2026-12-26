"""List, and with ``--delete`` remove, the annotations whose target has been deleted.

An annotation is deleted with its target through the reverse ``GenericRelation`` the target model declares. Media files
and DICOM studies did not declare one until 0.4.0, so purging or erasing them left every annotation on them in the
database, with the text its author typed and nothing it can be reached through. This command finds those rows.

Only annotations on a model that declares the relations are removed. A model may leave them out on purpose, to keep what
people wrote about rows it can regenerate (docs/agent-rules/cross-cutting-rules.md, "GenericFK target cascade pattern").
The annotations on deleted rows of such a model are listed apart, for the operator to judge.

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


def _on_deleted_rows(model, rows: QuerySet) -> Iterator[QuerySet]:
    """Yield, in batches, those of *rows* whose target, a row of *model*, no longer exists."""
    named = list(rows.order_by().values_list("target_object_id", flat=True).distinct())
    for start in range(0, len(named), _CHUNK):
        keys = _primary_keys(model, named[start : start + _CHUNK])
        live = set(model._base_manager.filter(pk__in=keys.values()).values_list("pk", flat=True))
        gone = [name for name, key in keys.items() if key not in live]
        if gone:
            yield rows.filter(target_object_id__in=gone)


def _declared() -> Iterator[tuple[type, type, ContentType]]:
    """Yield each target model, a type of annotation it declares a relation for, and the content type that names it."""
    for model in apps.get_models():
        for relation in model._meta.private_fields:
            if isinstance(relation, GenericRelation) and relation.related_model in _TYPES:
                content_type = ContentType.objects.get_for_model(model, for_concrete_model=relation.for_concrete_model)
                yield model, relation.related_model, content_type


def orphans() -> Iterator[tuple[str, QuerySet]]:
    """Yield a target model's label and a queryset of the annotations of one type on its deleted rows."""
    for model, kind, content_type in _declared():
        for rows in _on_deleted_rows(model, kind._base_manager.filter(target_content_type=content_type)):
            yield model._meta.label, rows


def undeclared_orphans() -> Iterator[tuple[str, QuerySet]]:
    """Yield the same for the models that declare no relation. The annotations on those are not ours to remove."""
    declared = {(kind, content_type.pk) for _, kind, content_type in _declared()}
    for kind in _TYPES:
        for pk in kind._base_manager.order_by().values_list("target_content_type", flat=True).distinct():
            model = ContentType.objects.get_for_id(pk).model_class()
            if model is None or (kind, pk) in declared:
                continue  # A model of a project that is not active cannot be asked which of its rows are left.
            for rows in _on_deleted_rows(model, kind._base_manager.filter(target_content_type=pk)):
                yield model._meta.label, rows


def _counted(batches: list[tuple[str, QuerySet]]) -> dict[tuple[str, str], int]:
    found: dict[tuple[str, str], int] = {}
    for label, rows in batches:
        key = (label, rows.model._meta.model_name)
        found[key] = found.get(key, 0) + rows.count()
    return dict(sorted(found.items()))


class Command(BaseCommand):
    help = "Count the annotations whose target has been deleted; --delete removes them."

    def add_arguments(self, parser):
        parser.add_argument("--delete", action="store_true", help="Remove the rows instead of counting them.")

    def handle(self, *args, **options):
        batches = list(orphans())
        found = _counted(batches)
        for (label, kind), count in found.items():
            self.stdout.write(f"{count} {kind}(s) on a deleted {label}")
        for (label, kind), count in _counted(list(undeclared_orphans())).items():
            self.stdout.write(
                f"{count} {kind}(s) on a deleted {label}: never removed here, since the model declares no annotation "
                "relations"
            )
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
