"""Per-item read check shared by the library's mixed-type listings and the tag scope.

Collection, dataset and tag item rows point at objects of any content type
through a generic key, so a listing decides row by row whether the caller may
see what the row points at. ``user_can_read_item`` is that decision: the
superuser and author fast paths, soft-deleted and missing targets treated as
unreadable, and ``can_read_object`` for everything else, so every extension
registered with the permission layer (dataset membership, attached media)
applies without this module knowing about it.

The check costs several queries an object, so a walk over a set of rows that grows with the deployment narrows the
rows first with ``narrow_to_read_candidates`` and checks only what remains.
"""

from __future__ import annotations

from django.contrib.contenttypes.models import ContentType


def user_can_read_item(user, ct: ContentType, object_id: str) -> bool:
    """Return True if *user* may read the object referenced by *ct* + *object_id*.

    Fast paths (no AccessRight query):
    - superuser → always True
    - object author → True

    Falls back to ``can_read_object`` (which checks AccessRights and all
    registered extensions including Dataset membership). Soft-deleted or
    missing objects are treated as unreadable and return False.
    """
    from epicurrents.permissions import can_read_object

    if getattr(user, "is_superuser", False):
        return True

    model_class = ct.model_class()
    if model_class is None:
        return False

    qs = model_class.objects.filter(pk=object_id)
    if hasattr(model_class, "deleted_at"):
        qs = qs.filter(deleted_at__isnull=True)
    obj = qs.first()
    if obj is None:
        return False

    if getattr(obj, "author_id", None) == user.pk:
        return True

    return can_read_object(user=user, obj=obj)


def narrow_to_read_candidates(user, qs):
    """Narrow *qs*, rows naming an object by ``content_type`` and ``object_id``, to those *user* might read.

    Per content type in *qs*, a row stays when its object is among the type's read candidates
    (:func:`epicurrents.permissions.get_read_candidate_ids`) or was authored by *user*; every row of a type whose
    candidates are ``None`` stays, and a type with no model goes, since no check could pass it. ``user_can_read_item``
    still decides each remaining row, so a walk grows with what the caller holds rather than with the rows.
    """
    from django.db.models import CharField, Q
    from django.db.models.functions import Cast

    from epicurrents.permissions import get_read_candidate_ids

    kept = Q(pk__in=[])
    for ct_id in qs.order_by().values_list("content_type_id", flat=True).distinct():
        ct = ContentType.objects.get_for_id(ct_id)
        model = ct.model_class()
        if model is None:
            continue
        candidate_ids = get_read_candidate_ids(user, ct)
        if candidate_ids is None:
            kept |= Q(content_type_id=ct_id)
            continue
        kept |= Q(content_type_id=ct_id, object_id__in=candidate_ids)
        if any(field.name == "author" for field in model._meta.get_fields()):
            authored = model.objects.filter(author=user).annotate(key=Cast("pk", CharField())).values("key")
            kept |= Q(content_type_id=ct_id, object_id__in=authored)
    return qs.filter(kept)
