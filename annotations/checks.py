"""System checks on what projects registered with the annotation export.

A row source's ``get_queryset`` receives no caller, so the export can hold a source's rows to the
recording rules only when the registration names the foreign key. These checks read each source's
model off the queryset it offers, which is lazy and touches no table.
"""

from __future__ import annotations

from django.core import checks


def _recording_keys(model) -> list[str]:
    """Return the names of *model*'s foreign keys and one-to-one fields to ``recordings.Recording``."""
    from recordings.models import Recording

    return [
        field.name
        for field in model._meta.get_fields()
        if (field.many_to_one or field.one_to_one) and field.concrete and field.related_model is Recording
    ]


def _targets_primary_key(model, name: str) -> bool:
    """True when the foreign key *name* stores the recording's primary key, which the export reads it as."""
    return model._meta.get_field(name).target_field.primary_key


@checks.register()
def check_export_row_sources(app_configs, **kwargs):
    """Warn about a row source with an unnamed recording key, and refuse a named field that is none."""
    from annotations.export import _ROW_SOURCES

    messages = []
    for type_name, source in sorted(_ROW_SOURCES.items()):
        model = source.get_queryset().model
        keys = _recording_keys(model)
        if source.recording_field is None:
            if keys:
                messages.append(
                    checks.Warning(
                        f"Export row source {type_name!r} names no recording_field, but {model._meta.label} has "
                        f"a foreign key to a recording ({', '.join(keys)}).",
                        hint=(
                            "Pass recording_field= to register_export_row_source, so the export leaves out rows on "
                            "a recording that is trashed, hidden from the caller or no longer readable."
                        ),
                        obj=model,
                        id="annotations.W001",
                    )
                )
        elif source.recording_field not in keys or not _targets_primary_key(model, source.recording_field):
            messages.append(
                checks.Error(
                    f"Export row source {type_name!r} names recording_field={source.recording_field!r}, which is "
                    f"no foreign key from {model._meta.label} to a recording's primary key.",
                    obj=model,
                    id="annotations.E001",
                )
            )
        elif len(keys) > 1:
            others = ", ".join(key for key in keys if key != source.recording_field)
            messages.append(
                checks.Warning(
                    f"Export row source {type_name!r} names recording_field={source.recording_field!r}, but "
                    f"{model._meta.label} has further foreign keys to a recording ({others}).",
                    hint=(
                        "The export checks the named key only. Keep what the other keys point at out of the "
                        "source's columns, or silence this check once that is so."
                    ),
                    obj=model,
                    id="annotations.W002",
                )
            )
    return messages
