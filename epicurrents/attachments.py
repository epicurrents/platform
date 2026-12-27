"""Registry of attachment types: the objects attached to a recording, listed the same way whatever they are.

An attachment is content its submitter answers for in full, a video, a document or a DICOM study, attached to the
recording it belongs with through a generic ``attachment_content_type`` / ``attachment_object_id`` pair on its own
model. A biosignal recording is de-identified by the platform; an attachment is not, and where the platform cleans an
attachment's container (the dicom plugin's header pass) that is defence in depth, recorded on the item as
``platform_pass`` and never an assurance a reader can rely on. A de-identifying grant changes nothing in an
attachment's bytes; a type that cannot honour one withholds the object through its own read rule instead.

Each owning app registers its type from ``AppConfig.ready()`` with ``register_attachment_type``. ``attachments_of``
then lists what a caller may read, deciding the rows of each type together through
:func:`epicurrents.permissions.get_read_access_results`, so each type's own attachment extension (the media app's, the
dicom plugin's withholding rule) is what decides and this module knows none of them.
``attached_read_candidate_ids`` and ``attached_parent_terms`` are the parts those extensions share in their listing
forms: which attached rows a caller might read, and the terms a batch of them inherits from its parents.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db.models import Model, QuerySet

from epicurrents.permissions import can_write_object

#: What the platform did to an attachment's content: nothing.
PASS_NONE = "none"


@dataclass(frozen=True)
class AttachmentType:
    """One registered type of attachment.

    ``model_label`` names a model carrying ``attachment_content_type`` and ``attachment_object_id``. ``live`` narrows
    its rows to those that may be listed at all (not trashed, for example). ``describe`` returns the item's public
    ``hash``, its grantee-visible ``name`` and a ``details`` mapping of what a client needs to open it; it never
    returns an author-private field. ``platform_pass`` names the pass the platform applied to the stored content, or
    ``PASS_NONE``. ``serves_share_tokens`` is False for a type whose serving endpoints authenticate by session only,
    which is then left out for a caller reading through a share token rather than listed unopenable.
    """

    key: str
    model_label: str
    describe: Callable[[Any], dict[str, Any]]
    platform_pass: Callable[[Any], str]
    live: Callable[[QuerySet], QuerySet] = lambda qs: qs
    serves_share_tokens: bool = True


_TYPES: dict[str, AttachmentType] = {}


def register_attachment_type(attachment_type: AttachmentType) -> None:
    """Register an attachment type. A key registered twice by different owners is refused.

    Registering a key again for the same model, with the same share-token setting, has no effect and the first
    registration stands, so a second ``ready()`` in one process is harmless. The callables are not compared: a lambda
    is a new object each time the module defining it runs.
    """
    current = _TYPES.get(attachment_type.key)
    if current is not None:
        if (current.model_label.lower(), current.serves_share_tokens) != (
            attachment_type.model_label.lower(),
            attachment_type.serves_share_tokens,
        ):
            raise ValueError(f"Attachment type {attachment_type.key!r} is already registered.")
        return
    _TYPES[attachment_type.key] = attachment_type


def registered_attachment_types() -> list[AttachmentType]:
    """The registered attachment types, in key order."""
    return [_TYPES[key] for key in sorted(_TYPES)]


def may_detach(user, attachment: Model, *, may: Callable[[Any, Model], bool] = can_write_object) -> bool:
    """True when *user* may take *attachment* off the live recording it is attached to.

    That is whoever may write either: the attachment's own writers, and the recording's, whose readers were all given
    the attachment by whoever attached it (2c-06). A recording hidden from the caller counts for nothing, so that an
    answer does not confirm it, and neither does one in the trash, whose attachments nobody reads through it.

    *may* is the right asked of either object. A type whose detach its users cannot undo passes ``can_modify_object``,
    which leaves it to the two authors and superusers.
    """
    if may(user, attachment):
        return True
    from recordings.lookup import recording_hidden_from
    from recordings.models import Recording

    parent = attachment.attachment
    return (
        isinstance(parent, Recording)
        and parent.deleted_at is None
        and not recording_hidden_from(parent, user)
        and may(user, parent)
    )


def attachments_of(parents: Iterable[tuple[str, Model]], user, share_token: str | None = None) -> list[dict[str, Any]]:
    """List the attachments of *parents* that the caller may read, each naming its parent.

    *parents* pairs each parent with the public key it is named by, its hash; the parent's primary key is sequential
    and never leaves this function. The caller is expected to have checked that it may read every parent. Each row is
    decided as ``can_read_object`` decides it for the caller and *share_token*, the rows of a type a chunk at a time,
    so the listing costs a fixed number of queries for each type rather than several for each attachment. A type that
    serves no share token is decided without the token, since its endpoints take none: it is skipped for a token
    caller who has no session, and listed to a signed-in caller only where their own access reaches it. Items come in
    the order of *parents*, and by name within a parent. Each item is a dict with ``parent`` (the parent's public
    key), ``type``, ``hash``, ``name``, ``platform_pass`` and ``details``.
    """
    from epicurrents.listings import iter_readable, readable_keys

    parents = list(parents)
    if not parents:
        return []
    token_only = bool((share_token or "").strip()) and not (user is not None and user.is_authenticated)
    order: dict[tuple[int, str], int] = {}
    public_key: dict[tuple[int, str], str] = {}
    for i, (key, parent) in enumerate(parents):
        ref = (ContentType.objects.get_for_model(parent, for_concrete_model=False).pk, str(parent.pk))
        order[ref] = i
        public_key[ref] = key
    by_type: dict[int, list[str]] = {}
    for ct_id, pk in order:
        by_type.setdefault(ct_id, []).append(pk)

    items: list[tuple[int, str, dict[str, Any]]] = []
    for attachment_type in registered_attachment_types():
        if token_only and not attachment_type.serves_share_tokens:
            continue
        type_token = share_token if attachment_type.serves_share_tokens else None
        model = apps.get_model(attachment_type.model_label)

        def readable(chunk: list, token=type_token) -> set:
            # Authorship grants nothing here, as it grants nothing in can_read_object.
            return readable_keys(user, chunk, authored=False, share_token=token)

        for ct_id, pks in by_type.items():
            rows = attachment_type.live(
                model.objects.filter(attachment_content_type_id=ct_id, attachment_object_id__in=pks)
            )
            for obj in iter_readable(rows, readable):
                described = attachment_type.describe(obj)
                ref = (ct_id, obj.attachment_object_id)
                item = {
                    "parent": public_key[ref],
                    "type": attachment_type.key,
                    "hash": described["hash"],
                    "name": described["name"],
                    "platform_pass": attachment_type.platform_pass(obj),
                    "details": described.get("details", {}),
                }
                items.append((order[ref], (item["name"] or "").lower(), item))
    items.sort(key=lambda entry: (entry[0], entry[1]))
    return [item for _, _, item in items]


def attached_read_candidate_ids(user, attached: QuerySet) -> QuerySet:
    """The ids among *attached*, an attachment model's listable rows, whose parent *user* might read.

    The batch answer an attachment type's read extension registers as ``candidate_ids``: a row is a candidate when its
    parent is among the parent type's own read candidates (:func:`epicurrents.permissions.read_candidate_filter`) or
    was authored by *user*. Every row of a parent type that cannot be narrowed is a candidate: a type whose candidates
    are ``None``, and a type that is itself a registered attachment type, whose candidates would be asked for in turn
    and could lead back here. A parent type with no model has no candidates, since no row of it can be loaded. The
    answer is a queryset of the ids as text, run only by the listing that filters by it, after one query here for the
    parent types in use.
    """
    from django.db.models import CharField, Q
    from django.db.models.functions import Cast

    from epicurrents.permissions import read_candidate_filter

    attachment_labels = {t.model_label.lower() for t in registered_attachment_types()}
    attachment_labels.add(attached.model._meta.label_lower)
    parent_ct_ids = (
        attached.filter(attachment_content_type__isnull=False)
        .order_by()
        .values_list("attachment_content_type_id", flat=True)
        .distinct()
    )
    kept = Q(pk__in=[])
    for parent_ct_id in parent_ct_ids:
        parent_ct = ContentType.objects.get_for_id(parent_ct_id)
        parent_model = parent_ct.model_class()
        if parent_model is None:
            continue
        of_type = Q(attachment_content_type_id=parent_ct_id)
        if parent_model._meta.label_lower in attachment_labels:
            kept |= of_type
            continue
        parents = read_candidate_filter(user, parent_ct, "attachment_object_id")
        if parents is None:
            kept |= of_type
            continue
        if any(field.name == "author" for field in parent_model._meta.get_fields()):
            authored = parent_model.objects.filter(author=user).annotate(key=Cast("pk", CharField())).values("key")
            parents |= Q(attachment_object_id__in=authored)
        kept |= of_type & parents
    return attached.filter(kept).annotate(key=Cast("pk", CharField())).values_list("key", flat=True)


def attached_parent_terms(caller, attached: Iterable[Model]) -> dict[str, tuple[Model, Any]]:
    """Per id of *attached*, the parent it is attached to and the terms *caller* reads that parent on.

    The grouping an attachment type's read extension shares in its ``batch`` form: the parents are loaded with one
    query per parent type and decided through :func:`epicurrents.permissions.get_read_access_results`, so a parent is
    read from whatever source grants it, as it is when the per-object form asks ``get_read_access_result`` about
    ``obj.attachment``. An object with no parent, a parent row that is gone, or a parent the caller does not read is
    absent, and so is one whose parent id no row of the parent type could have, where the generic foreign key raises.
    *caller* is the :class:`epicurrents.permissions.ReadCaller` the batch form received. What the parent's terms mean
    for the attached object is the extension's to decide, with the parent in hand for the rules that read it.
    """
    from epicurrents.permissions import get_read_access_results

    by_type: dict[int, dict[str, list[Model]]] = {}
    for obj in attached:
        if obj.attachment_content_type_id is None or not obj.attachment_object_id:
            continue
        by_type.setdefault(obj.attachment_content_type_id, {}).setdefault(obj.attachment_object_id, []).append(obj)

    found: dict[str, tuple[Model, Any]] = {}
    for ct_id, by_parent in by_type.items():
        parent_model = ContentType.objects.get_for_id(ct_id).model_class()
        if parent_model is None:
            continue
        # The generic foreign key reads its target through the base manager and by the primary key's own type.
        # Two spellings of one key ("7" and "007") name one parent, and both rows inherit from it.
        spellings: dict[Any, list[str]] = {}
        for object_id in by_parent:
            try:
                spellings.setdefault(parent_model._meta.pk.to_python(object_id), []).append(object_id)
            except (ValidationError, ValueError, TypeError):
                continue
        parents = list(parent_model._base_manager.filter(pk__in=list(spellings)))
        if not parents:
            continue
        terms = get_read_access_results(caller.user, parents, share_token=caller.share_token)
        for parent in parents:
            parent_terms = terms.get(str(parent.pk))
            if parent_terms is None:
                continue
            for object_id in spellings[parent.pk]:
                for obj in by_parent[object_id]:
                    found[str(obj.pk)] = (parent, parent_terms)
    return found
