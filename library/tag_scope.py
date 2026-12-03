"""Which tags a caller can reach, and who may create one.

Tags used to be listed to every authenticated user regardless of access, and a
tag name is free text typed by whoever created it. The scope here is what the
tag endpoints consult before listing, reading or applying a tag:

- a superuser reaches every tag;
- everyone else reaches the curated tags (created by staff, the deployment's
  vocabulary), the tags they authored, the tags on objects they can read, and
  the ancestors of all of those, so the tree stays browsable from its root.

Reach through a readable object is decided as the item listings decide their
rows, in batches, over the distinct objects that carry a tag not already in
reach and are among the caller's read candidates, so the walk grows with what
the caller holds rather than with what has been tagged, which a bulk tagging
makes as large as a dataset.

A surface that shows the tags on a set of objects, such as the dataset browser,
asks ``tags_on_objects`` instead, which reads only the tagged objects of that set:
every tag on an object the caller can read is in their reach by the rule above.

Creation is reserved for staff while ``LIBRARY_TAG_CREATION_REQUIRES_STAFF`` is
on, which is the default; a tag a staff member creates is stamped curated.
"""

from __future__ import annotations

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q

from library.item_access import narrow_to_read_candidates, readable_item_refs
from library.models import Tag, TaggedItem


def is_staff(user) -> bool:
    """Whether *user* is on the staff tier (staff or superuser)."""
    return bool(getattr(user, "is_staff", False) or getattr(user, "is_superuser", False))


def can_create_tag(user) -> bool:
    """Whether *user* may create a tag under the deployment's creation policy."""
    if not getattr(settings, "LIBRARY_TAG_CREATION_REQUIRES_STAFF", True):
        return True
    return is_staff(user)


def visible_tag_ids(user) -> set[int] | None:
    """Return the ids of the tags *user* can reach, or ``None`` for a superuser (no restriction)."""
    if getattr(user, "is_superuser", False):
        return None

    visible = set(Tag.objects.filter(Q(author=user) | Q(curated=True)).values_list("pk", flat=True))

    by_object: dict[tuple[int, str], set[int]] = {}
    rows = narrow_to_read_candidates(user, TaggedItem.objects.exclude(tag_id__in=visible)).values_list(
        "tag_id", "content_type_id", "object_id"
    )
    for tag_id, ct_id, object_id in rows:
        by_object.setdefault((ct_id, object_id), set()).add(tag_id)
    for ref in readable_item_refs(user, by_object):
        visible |= by_object[ref]

    if not visible:
        return visible

    parent_of = dict(Tag.objects.filter(parent__isnull=False).values_list("pk", "parent_id"))
    frontier = list(visible)
    while frontier:
        parent_id = parent_of.get(frontier.pop())
        if parent_id is not None and parent_id not in visible:
            visible.add(parent_id)
            frontier.append(parent_id)
    return visible


def tags_on_objects(user, content_type: ContentType, object_ids, *, readable=None) -> dict[str, list[Tag]]:
    """The tags on each object of *content_type* among *object_ids* that *user* can read, keyed by ``object_id``.

    The bounded form of :func:`visible_tag_ids`. Every tag on an object a caller can read is in their reach, so the
    answer needs the per-item check for the tagged objects among *object_ids* and nothing else. An object the caller
    cannot read is absent from the answer, and so is one without tags, so the two cannot be told apart. Each list
    is in display order: curated tags, then the caller's own, then the rest, each by name.

    *readable* is the set of ``object_id`` strings a caller has already decided *user* can read, and replaces the
    check here: a listing that has read-checked its whole membership passes it so no tagged object is decided twice.
    Without it the tagged objects are decided together through :func:`library.item_access.readable_item_refs`.
    """
    tags_by_object: dict[str, dict[int, Tag]] = {}
    rows = TaggedItem.objects.filter(
        content_type=content_type, object_id__in=[str(object_id) for object_id in object_ids]
    ).select_related("tag")
    for item in rows:
        tags_by_object.setdefault(item.object_id, {})[item.tag_id] = item.tag
    if getattr(user, "is_superuser", False):
        kept = set(tags_by_object)
    elif readable is not None:
        kept = {object_id for object_id in tags_by_object if object_id in readable}
    else:
        refs = [(content_type.pk, object_id) for object_id in tags_by_object]
        kept = {object_id for _, object_id in readable_item_refs(user, refs)}

    def rank(tag: Tag) -> tuple:
        return (0 if tag.curated else 1 if tag.author_id == user.pk else 2, tag.name.casefold(), tag.pk)

    return {
        object_id: sorted(tags.values(), key=rank) for object_id, tags in tags_by_object.items() if object_id in kept
    }


def tag_reachable(user, tag_id: int) -> bool:
    """Whether a single tag is within *user*'s reach; the per-object form of ``visible_tag_ids``."""
    ids = visible_tag_ids(user)
    return ids is None or tag_id in ids
