"""Narrowing the change log to the entries a caller might roll back.

The change-log listing serves the entries :func:`activity.audit.can_rollback_change` allows its caller, and the log
holds every tracked write in the deployment. Deciding each entry would make a caller's page grow with the log and
not with what they hold, so the listing first narrows to the entries the rule could allow
(:func:`rollback_candidates`) and decides those a chunk at a time through
:func:`activity.audit.rollbackable_change_ids`. The candidates are a superset: the decision stays with the rule,
which also applies the rollback guards.
"""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db.models import CharField, Exists, OuterRef, Q, QuerySet
from django.db.models.functions import Cast

from activity.models import ObjectChangeLog
from epicurrents.models import AccessRight


def rollback_candidates(user: Any, queryset: QuerySet) -> QuerySet:
    """Narrow *queryset*, change-log entries, to those *user*, who is no superuser, might roll back.

    The rule has two halves and each names its rows. A CREATE entry is rolled back by the author of the object it
    created, so it is a candidate when the object is among those *user* authored, one clause for each model with an
    ``author``; a CREATE entry on a model with none is rolled back by nobody but a superuser. Every other entry
    needs an active write row on its object targeting *user* or one of their groups. Both are matched inside the
    listing's query, so no id list is sent with it.
    """
    write_rows = (
        AccessRight.objects.active()
        .for_target(user)
        .filter(can_write=True, content_type_id=OuterRef("content_type_id"), object_id=OuterRef("object_id"))
    )
    kept = Q(Exists(write_rows)) & ~Q(action=ObjectChangeLog.ACTION_CREATE)
    for model in apps.get_models():
        author = next((field for field in model._meta.concrete_fields if field.name == "author"), None)
        content_type = ContentType.objects.get_for_model(model, for_concrete_model=False)
        created = Q(action=ObjectChangeLog.ACTION_CREATE, content_type_id=content_type.pk)
        if author is None:
            if hasattr(model, "author"):
                # An author the database cannot be asked about: keep the model's entries and let the rule decide.
                kept |= created
            continue
        own = (
            model._default_manager.filter(**{author.attname: user.pk})
            .annotate(rollback_candidate_key=Cast("pk", CharField()))
            .values("rollback_candidate_key")
        )
        kept |= created & Q(object_id__in=own)
    return queryset.filter(kept)
