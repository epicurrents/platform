"""Per-item read check shared by the library's mixed-type listings and the tag scope.

Collection, dataset and tag item rows point at objects of any content type
through a generic key, so a listing decides row by row whether the caller may
see what the row points at. ``user_can_read_item`` is that decision: the
superuser and author fast paths, soft-deleted and missing targets treated as
unreadable, and ``can_read_object`` for everything else, so every extension
registered with the permission layer (dataset membership, attached media)
applies without this module knowing about it.

The check costs several queries an object, so a walk over a set of rows that grows with the deployment narrows the
rows first with ``narrow_to_read_candidates`` and decides what remains through ``readable_item_refs``, the same
decision for many rows at a fixed number of queries for each content type among them.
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
    (:func:`epicurrents.permissions.read_candidate_filter`) or was authored by *user*; every row of a type whose
    candidates are ``None`` stays, and a type with no model goes, since no check could pass it. The rows that remain
    are still decided one by one or through :func:`readable_item_refs`, so a walk grows with what the caller holds
    rather than with the rows.
    """
    from django.db.models import CharField, Q
    from django.db.models.functions import Cast

    from epicurrents.permissions import read_candidate_filter

    kept = Q(pk__in=[])
    for ct_id in qs.order_by().values_list("content_type_id", flat=True).distinct():
        ct = ContentType.objects.get_for_id(ct_id)
        model = ct.model_class()
        if model is None:
            continue
        candidates = read_candidate_filter(user, ct, "object_id")
        if candidates is None:
            kept |= Q(content_type_id=ct_id)
            continue
        if any(field.name == "author" for field in model._meta.get_fields()):
            authored = model.objects.filter(author=user).annotate(key=Cast("pk", CharField())).values("key")
            candidates |= Q(object_id__in=authored)
        kept |= Q(content_type_id=ct_id) & candidates
    return qs.filter(kept)


def readable_item_refs(user, refs) -> set[tuple[int, str]]:
    """The pairs among *refs*, each a content type id and an object id, whose object *user* reads.

    The batch form of :func:`user_can_read_item` and held to it by ``TestItemRefs`` in
    ``library/tests/test_batch_read_parity.py``: the objects of each type are loaded together and decided through
    :func:`epicurrents.listings.readable_keys`, a chunk at a time, so a page of rows costs a fixed number of queries
    for each type on it. A type with no model, an object that
    is missing or soft-deleted, and an object id no row of the type could have are unreadable.
    """
    from itertools import batched

    from django.core.exceptions import ValidationError

    from epicurrents.listings import READ_PAGE_CHUNK, readable_keys

    refs = set(refs)
    if getattr(user, "is_superuser", False):
        return refs
    by_type: dict[int, set[str]] = {}
    for ct_id, object_id in refs:
        by_type.setdefault(ct_id, set()).add(object_id)

    readable: set[tuple[int, str]] = set()
    for ct_id, object_ids in by_type.items():
        model = ContentType.objects.get_for_id(ct_id).model_class()
        if model is None:
            continue
        # One object can be named by more than one spelling of its key, and each row naming it is decided by it.
        spellings: dict = {}
        for object_id in object_ids:
            try:
                spellings.setdefault(model._meta.pk.to_python(object_id), []).append(object_id)
            except (ValidationError, ValueError, TypeError):
                continue
        for keys in batched(spellings, READ_PAGE_CHUNK):
            objects = model.objects.filter(pk__in=keys)
            if hasattr(model, "deleted_at"):
                objects = objects.filter(deleted_at__isnull=True)
            for pk in readable_keys(user, objects):
                readable.update((ct_id, object_id) for object_id in spellings[pk])
    return readable
