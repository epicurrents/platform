"""Collection and Dataset permission helpers.

⚠️ LOAD-BEARING — access grants from Dataset sharing, and the author-only gate on Collections.
Three silent-failure classes are in scope:

1. **Dataset extension regression.** ``can_read_via_dataset`` is
   consulted by ``can_read_object`` for every read check that does not
   hit a direct ``AccessRight``; if it silently stops returning grants,
   dataset sharing breaks across the platform.
2. **Soft-delete check bypass.** The extension query gates on
   ``dataset__deleted_at__isnull=True``; silently removing that filter
   surfaces trashed datasets as if they were active.
3. **`apply_middleware` propagation.** The extension reads
   ``apply_middleware`` from the matching ``AccessRight`` and returns it
   in ``ReadAccessTerms``; dropping that propagation silently switches
   EDF serving from de-identified to raw (or vice versa).

4. **Membership is sharing.** A member conveys read only while the account
   that added it (``DatasetItem.added_by``) may still share it, on terms no
   better than that account's own, decided at read time
   (``_conveyed_memberships``). Dropping that check lets any reader of an object
   put it in a dataset of their own and grant it onward raw, past the owner's
   revocation.

See AGENTS.md → *Load-bearing files* before modifying. Contract tests
in `library/tests/test_permissions.py` cover all four classes,
including ``apply_middleware`` propagation for both true and false.

``read_via_dataset_batch`` is the extension for a page of objects and shares all
four classes. It has to grant what ``can_read_via_dataset`` grants each object,
on the same terms; `library/tests/test_batch_read_parity.py` holds the two
together.

Collections are the author's private organisational tree: ``can_read_collection``
and ``can_write_collection`` grant only the author and superusers, and no
``AccessRight`` can target a collection. Datasets are the platform's only
sharing unit, and the Collection → Dataset export is the path for sharing
what a collection organises.

Dataset access rights propagate *downward* to contained items:
a ``can_read`` AccessRight on a Dataset grants read access to every item in it
whose adder may still share it.
This is enforced transparently via the ``can_read_via_dataset`` extension
registered in ``library.apps.LibraryConfig.ready()``, so all existing API
endpoints honour Dataset membership without modification.
Write access is never inherited from Datasets — items need their own rights.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ninja.errors import HttpError

if TYPE_CHECKING:
    from library.models import Collection


# ---------------------------------------------------------------------------
# Collection permission helpers
# ---------------------------------------------------------------------------


def can_read_collection(user, collection: Collection) -> bool:
    """Return True if user can read the collection — the author and superusers only."""
    if getattr(user, "is_superuser", False):
        return True
    user_id = getattr(user, "pk", None)
    return user_id is not None and getattr(user, "is_authenticated", False) and collection.author_id == user_id


def ensure_can_read_collection(user, collection: Collection) -> None:
    """Raise 403 if user cannot read the collection."""
    if not can_read_collection(user=user, collection=collection):
        raise HttpError(403, "You do not have permission to view this collection")


def can_write_collection(user, collection: Collection) -> bool:
    """Return True if user can write to the collection — the same author-only gate as reads."""
    return can_read_collection(user=user, collection=collection)


def ensure_can_write_collection(user, collection: Collection) -> None:
    """Raise 403 if user cannot write to the collection."""
    if not can_write_collection(user=user, collection=collection):
        raise HttpError(403, "You do not have permission to modify this collection")


# ---------------------------------------------------------------------------
# Dataset permission extension
# ---------------------------------------------------------------------------


def _conveyed_memberships(content_type, memberships) -> dict[tuple[str, int], bool]:
    """Which of *memberships* still convey read, each with the ``apply_middleware`` its adder caps it at.

    *memberships* are ``(object_id, dataset_id, added_by_id)`` triples of members of *content_type*. Adding an object to
    a dataset shares it, so a membership conveys only while its adder may share the member
    (:func:`epicurrents.granting.standing_delegations`) and no share guard holds the member, both decided now. The
    value is ``True`` when the adder reads the member de-identified, which then holds whatever the dataset's own grant
    says. A membership with no adder, its account erased, conveys nothing. Keyed by ``(object_id, dataset_id)``.
    """
    from epicurrents.granting import share_refused_ids, standing_delegations

    memberships = [(str(object_id), dataset_id, added_by_id) for object_id, dataset_id, added_by_id in memberships]
    if not memberships:
        return {}
    object_ids = {object_id for object_id, _, _ in memberships}
    delegations = standing_delegations(content_type, object_ids, {added_by for _, _, added_by in memberships})
    held = share_refused_ids(content_type, object_ids)
    conveyed: dict[tuple[str, int], bool] = {}
    for object_id, dataset_id, added_by_id in memberships:
        if added_by_id is None or object_id in held:
            continue
        floor = delegations.get((object_id, added_by_id))
        if floor is None:
            continue
        # One object is in a dataset once, so one membership answers for the pair.
        conveyed[(object_id, dataset_id)] = floor
    return conveyed


def _member_models():
    """The models a dataset member can be, with an ``author_id`` field: recordings, media and the registered types."""
    from django.apps import apps

    from library.item_types import registered_item_types

    labels = [
        "recordings.recording",
        "media.mediafile",
        *(item_type.model_label for item_type in registered_item_types()),
    ]
    models = []
    for label in dict.fromkeys(labels):
        try:
            model = apps.get_model(label)
        except LookupError:
            # Its app is not installed.
            continue
        if any(field.attname == "author_id" for field in model._meta.concrete_fields):
            models.append(model)
    return models


def delegation_conditions() -> dict:
    """The three ways a membership's adder may share its member, as conditions on a ``DatasetItem`` queryset.

    The database form of :func:`epicurrents.granting.standing_delegations`, for a listing that decides many memberships
    without sending their ids to the database and back: ``superuser`` (the adder is one), ``author`` (the adder wrote
    the member) and ``rows`` (the adder holds active ``can_share`` and ``can_read`` rows on the member, targeting them
    or a group of theirs). Each is a ``Q``. A membership with no adder meets none. Share guards are not in them; see
    :func:`conveying_memberships`.
    """
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import CharField, Exists, OuterRef, Q
    from django.db.models.functions import Cast

    from epicurrents.models import AccessRight

    rows = (
        AccessRight.objects.active()
        .filter(content_type=OuterRef("content_type"), object_id=OuterRef("object_id"))
        .filter(Q(access_target_id=OuterRef("added_by_id")) | Q(access_target_group__user=OuterRef("added_by_id")))
    )
    author = Q(pk__in=[])
    for model in _member_models():
        member_ct = ContentType.objects.get_for_model(model, for_concrete_model=False)
        written = (
            model._base_manager.filter(author_id=OuterRef("added_by_id"))
            .alias(member_key=Cast("pk", CharField()))
            .filter(member_key=OuterRef("object_id"))
        )
        author |= Q(content_type=member_ct) & Exists(written)
    return {
        "superuser": Q(added_by__is_superuser=True),
        "author": author,
        "rows": Exists(rows.filter(can_share=True)) & Exists(rows.filter(can_read=True)),
    }


def conveying_memberships(memberships):
    """Narrow a ``DatasetItem`` queryset to the memberships that convey read now: the database form of
    :func:`_conveyed_memberships`, without the terms.

    The adder may share the member (:func:`delegation_conditions`) and no share guard holds it. The guards are Python,
    so where one is registered for a member type the members of that type in *memberships* are loaded and asked; the
    platform registers none, and the rest stays one query, lazy until evaluated.
    """
    from django.contrib.contenttypes.models import ContentType

    from epicurrents.granting import _SHARE_GUARDS, share_refused_ids

    conditions = delegation_conditions()
    conveying = memberships.filter(added_by__isnull=False).filter(
        conditions["superuser"] | conditions["author"] | conditions["rows"]
    )
    for label, guards in _SHARE_GUARDS.items():
        if not guards:
            continue
        app_label, _, model_name = label.partition(".")
        member_ct = ContentType.objects.filter(app_label=app_label, model=model_name).first()
        if member_ct is None:
            continue
        object_ids = memberships.filter(content_type=member_ct).values_list("object_id", flat=True)
        held = share_refused_ids(member_ct, list(object_ids))
        if held:
            conveying = conveying.exclude(content_type=member_ct, object_id__in=held)
    return conveying


def _caller_filter(caller):
    """The ``AccessRight`` targets of a :class:`epicurrents.permissions.ReadCaller`: their user, groups and token."""
    from django.db.models import Q

    target_filter = Q()
    if caller.user_id is not None:
        target_filter |= Q(access_target_id=caller.user_id)
        if caller.group_ids:
            target_filter |= Q(access_target_group_id__in=list(caller.group_ids))
    token_value = (caller.share_token or "").strip()
    if token_value:
        target_filter |= Q(public_share_token=token_value)
    return target_filter


def _dataset_terms(caller, content_type, keys) -> dict:
    """The terms the caller reads each object of *keys* on through a dataset, an object not reached being absent.

    The one resolution behind :func:`can_read_via_dataset` and :func:`read_via_dataset_batch`. Three steps, each over
    every object at once: the memberships of the objects in live datasets (none in a release-gated one for a share
    token), the caller's active ``can_read`` rows on those datasets, and, among the memberships of the datasets a row
    reaches, those that still convey (:func:`_conveyed_memberships`). The rows come before the delegations, so a caller
    holding none, the usual case for an object read some other way, costs no delegation queries. Each pair of a
    conveying membership and a row gives terms: the row's ``apply_middleware``, held at ``True`` where the adder reads
    the member de-identified. Among an object's pairs the one kept is ranked as the direct resolver ranks rows: the
    caller's own user row before group and token rows, then the de-identifying terms. The rank is taken on the capped
    terms, so which dataset answers never depends on the database's row order.
    """
    from django.contrib.contenttypes.models import ContentType

    from epicurrents.models import AccessRight
    from epicurrents.permissions import ReadAccessTerms
    from library.models import Dataset, DatasetItem

    keys = {str(key) for key in keys}
    target_filter = _caller_filter(caller)
    if not keys or not target_filter:
        return {}

    memberships = DatasetItem.objects.filter(
        content_type=content_type,
        object_id__in=keys,
        dataset__deleted_at__isnull=True,
    )
    # A release-gated dataset conveys nothing to a request carrying a share token, whoever controls its members: no
    # gated member resolves for a forwardable link.
    if (caller.share_token or "").strip():
        memberships = memberships.exclude(dataset__release_gated=True)
    memberships = list(memberships.values_list("object_id", "dataset_id", "added_by_id"))
    if not memberships:
        return {}

    dataset_ct = ContentType.objects.get_for_model(Dataset, for_concrete_model=False)
    rows_of: dict[int, list[tuple]] = {}
    rights = (
        AccessRight.objects.active()
        .filter(
            content_type=dataset_ct,
            object_id__in=sorted({str(dataset_id) for _, dataset_id, _ in memberships}),
            can_read=True,
        )
        .filter(target_filter)
        .values_list("object_id", "access_target_id", "apply_middleware")
    )
    for object_id, access_target_id, apply_middleware in rights:
        if str(object_id).isdigit():
            rows_of.setdefault(int(object_id), []).append((access_target_id, apply_middleware))
    conveyed = _conveyed_memberships(content_type, [row for row in memberships if row[1] in rows_of])

    best: dict[str, tuple] = {}
    for (object_id, dataset_id), floor in conveyed.items():
        for access_target_id, apply_middleware in rows_of.get(dataset_id, ()):
            # The direct resolver's sort key: access_target_id ascending with nulls last, then de-identifying first.
            rank = (access_target_id is None, access_target_id or 0, not (apply_middleware or floor))
            if object_id not in best or rank < best[object_id]:
                best[object_id] = rank
    return {key: ReadAccessTerms(granted=True, apply_middleware=not rank[2]) for key, rank in best.items()}


def dataset_conveys_read(user, dataset, share_token: str | None = None) -> bool:
    """Whether *dataset*'s own grants reach this caller, so that its conveying members resolve through it.

    True when the caller holds an active ``can_read`` row on the live dataset, by user, group or share token; a
    release-gated dataset conveys nothing to a share token. Not every member then resolves: one whose membership no
    longer conveys (:func:`lapsed_member_ids`) does not, and a read-visibility gate may hide one.
    """
    from django.contrib.contenttypes.models import ContentType

    from epicurrents.models import AccessRight
    from epicurrents.permissions import _read_caller
    from library.models import Dataset

    token_value = (share_token or "").strip()
    if dataset.deleted_at is not None or (token_value and dataset.release_gated):
        return False
    target_filter = _caller_filter(_read_caller(user, token_value or None))
    if not target_filter:
        return False
    dataset_ct = ContentType.objects.get_for_model(Dataset, for_concrete_model=False)
    return (
        AccessRight.objects.active()
        .filter(content_type=dataset_ct, object_id=str(dataset.pk), can_read=True)
        .filter(target_filter)
        .exists()
    )


def lapsed_member_ids(dataset, content_type, object_ids=None) -> set[str]:
    """The ids of *dataset*'s members of *content_type* whose membership conveys read to nobody now.

    A member lapses when the account that added it may no longer share it, or a share guard holds it
    (:func:`conveying_memberships`). Its row stays, so the dataset's managers see it and can remove it or add it again
    themselves; its readers are no longer listed it. *object_ids*, when given, limits the answer to those members.
    Decided in the database; the ids that come back are the lapsed ones only.
    """
    from library.models import DatasetItem

    memberships = DatasetItem.objects.filter(dataset=dataset, content_type=content_type)
    if object_ids is not None:
        memberships = memberships.filter(object_id__in=[str(object_id) for object_id in object_ids])
    conveying = conveying_memberships(memberships).values("pk")
    return {str(object_id) for object_id in memberships.exclude(pk__in=conveying).values_list("object_id", flat=True)}


def membership_floors(dataset, content_type, object_ids) -> dict[str, bool]:
    """The ``apply_middleware`` each conveying member of *object_ids* is held at in *dataset*, keyed by object id.

    ``True`` where the member's adder reads it de-identified, ``False`` where they read it raw; a member whose
    membership no longer conveys is absent. For a listing that reads members on the dataset's terms without the
    per-object resolver.
    """
    from library.models import DatasetItem

    rows = DatasetItem.objects.filter(
        dataset=dataset, content_type=content_type, object_id__in=[str(key) for key in object_ids]
    ).values_list("object_id", "dataset_id", "added_by_id")
    return {object_id: floor for (object_id, _), floor in _conveyed_memberships(content_type, rows).items()}


def can_read_via_dataset(user, obj, share_token: str | None = None):
    """Return a ReadAccessTerms if user can read ``obj`` via membership in an accessible Dataset.

    Called automatically by ``can_read_object`` through the extension registry
    registered in ``library.apps.LibraryConfig.ready()``.

    A user (or group, or share-token holder) can read an item via dataset when:
    - The item appears in at least one non-deleted Dataset as a DatasetItem.
    - The account that added it there may still share it: its author, a
      superuser, or a holder of active ``can_share`` and ``can_read`` rows on it,
      and no share guard holds it. Adding a member is sharing it, so the adder's
      revocation, expiry or loss of ``can_share`` ends the membership's reach.
    - That Dataset has a non-expired ``can_read=True`` AccessRight targeting
      the user, one of their groups, or the provided share token.

    Write access is never granted through Datasets.

    ``apply_middleware`` in the returned ``ReadAccessTerms`` reflects the matching
    Dataset ``AccessRight`` row, held at de-identified where the adder reads the
    member de-identified, so a sharer cannot pass on more than they hold.

    A release-gated dataset conveys nothing to a request carrying a share token, so no
    member of one resolves through it for a forwardable link, whoever controls the member.
    """
    from django.contrib.contenttypes.models import ContentType

    from epicurrents.permissions import ReadAccessTerms, _read_caller

    object_pk = getattr(obj, "pk", None)
    if object_pk is None:
        return ReadAccessTerms(granted=False)
    caller = _read_caller(user, share_token)
    obj_ct = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    terms = _dataset_terms(caller, obj_ct, [object_pk])
    return terms.get(str(object_pk), ReadAccessTerms(granted=False))


def read_via_dataset_batch(caller, objects) -> dict:
    """The batch form of :func:`can_read_via_dataset`: terms per id of the *objects* the caller reads through a dataset.

    Registered beside the extension for ``get_read_access_results`` and held to it by
    ``library/tests/test_batch_read_parity.py``. Both run :func:`_dataset_terms`, a fixed number of queries whatever
    the batch.
    """
    from django.contrib.contenttypes.models import ContentType

    by_key = {str(obj.pk): obj for obj in objects if getattr(obj, "pk", None) is not None}
    if not by_key:
        return {}
    obj_ct = ContentType.objects.get_for_model(next(iter(by_key.values())), for_concrete_model=False)
    return _dataset_terms(caller, obj_ct, by_key)


def dataset_read_candidate_ids(user, content_type):
    """Ids of *content_type* in a live dataset this user or one of their groups holds a read right on.

    The batch answer registered beside :func:`can_read_via_dataset`, for a listing to narrow its rows before they are
    decided. It is a queryset of the member ids and runs nothing until it is evaluated, so a listing that filters by
    it carries it as a subquery: a reader of a large dataset would otherwise have every member id sent to them and
    back with each listing. No share token is considered, which is the case where a release-gated dataset conveys
    nothing, so gated datasets are kept here as the extension keeps them. A membership that no longer conveys is left
    out (:func:`conveying_memberships`), in the same subquery, so a lapsed member is no candidate through it.
    """
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import CharField, Q
    from django.db.models.functions import Cast

    from epicurrents.models import AccessRight
    from library.models import Dataset, DatasetItem

    if getattr(user, "pk", None) is None or not getattr(user, "is_authenticated", False):
        return set()
    dataset_ct = ContentType.objects.get_for_model(Dataset, for_concrete_model=False)
    held = (
        AccessRight.objects.active()
        .filter(content_type=dataset_ct, can_read=True)
        .filter(Q(access_target_id=user.pk) | Q(access_target_group_id__in=user.groups.values("id")))
        .values("object_id")
    )
    datasets = (
        Dataset.objects.filter(deleted_at__isnull=True)
        .alias(key=Cast("pk", CharField()))
        .filter(key__in=held)
        .values("pk")
    )
    members = DatasetItem.objects.filter(content_type=content_type, dataset__in=datasets)
    return conveying_memberships(members).values_list("object_id", flat=True)


def _federated_dataset_terms(peer, remote_user_id: str, content_type, keys=None) -> dict:
    """The terms a peer reaches each object of *content_type* on through datasets shared with it.

    The one resolution behind :func:`can_read_via_dataset_federated` and :func:`federated_dataset_visible_terms`,
    for the objects of *keys*, or every member when ``None``. The peer's active dataset grants (a wildcard,
    ``remote_user_id=""``, or one naming the remote user), the members of those live datasets, and the memberships
    among them that still convey (:func:`_conveyed_memberships`). Each pair of a conveying membership and a grant gives
    the grant's ``apply_middleware``, held at ``True`` where the adder reads the member de-identified. Ranked as the
    direct federated resolver ranks rows: the exact-user grant before the wildcard, then the de-identifying terms. A
    media member (``register_federated_media_model``) is reached only where the grant that wins carries
    ``include_media``; among equals the one without it wins, so a wildcard with media does not override a named user's
    grant without. A
    federated grant de-identifies by default, and the cap means a dataset carries no member to a peer on terms its
    adder could not have given.
    """
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import Q

    from epicurrents.models import AccessRight
    from epicurrents.permissions import ReadAccessTerms, is_federated_media
    from library.models import Dataset, DatasetItem

    if peer is None:
        return {}
    dataset_ct = ContentType.objects.get_for_model(Dataset, for_concrete_model=False)
    media = is_federated_media(content_type)
    grants = AccessRight.objects.active().filter(content_type=dataset_ct, can_read=True, federated_peer=peer)
    grants = grants.filter(Q(remote_user_id="") | Q(remote_user_id=remote_user_id)).values_list(
        "object_id", "remote_user_id", "apply_middleware", "include_media"
    )
    grants_of: dict[int, list[tuple]] = {}
    for object_id, grant_user_id, apply_middleware, include_media in grants:
        if str(object_id).isdigit():
            withholds = media and not include_media
            grants_of.setdefault(int(object_id), []).append((bool(grant_user_id), apply_middleware, withholds))
    if not grants_of:
        return {}

    items = DatasetItem.objects.filter(
        dataset_id__in=list(grants_of),
        dataset__deleted_at__isnull=True,
        content_type=content_type,
    )
    if keys is not None:
        items = items.filter(object_id__in=[str(key) for key in keys])
    conveyed = _conveyed_memberships(content_type, items.values_list("object_id", "dataset_id", "added_by_id"))

    best: dict[str, tuple[bool, bool, bool]] = {}
    for (object_id, dataset_id), floor in conveyed.items():
        for exact, apply_middleware, withholds in grants_of.get(dataset_id, ()):
            rank = (exact, bool(apply_middleware or floor), withholds)
            if object_id not in best or rank > best[object_id]:
                best[object_id] = rank
    return {key: ReadAccessTerms(granted=True, apply_middleware=rank[1]) for key, rank in best.items() if not rank[2]}


def can_read_via_dataset_federated(peer, remote_user_id: str, obj):
    """Return ReadAccessTerms when a peer reaches ``obj`` through a shared Dataset.

    The federated counterpart of :func:`can_read_via_dataset`, registered through
    ``register_federated_read_extension`` in ``library.apps.LibraryConfig.ready()``.
    It exists separately because a peer has no local user, group membership or
    share token to match an ``AccessRight`` target against — only the peer row and
    an opaque remote user id.

    A wildcard grant (``remote_user_id=""``) covers any user from that peer;
    an exact match covers one. ``apply_middleware`` comes from the dataset's grant
    row, held at de-identified where the member's adder reads it de-identified, and
    a member whose adder may no longer share it is not reached (see
    :func:`_federated_dataset_terms`).

    Returns ``None`` when no dataset grant reaches the object, which is how the
    resolver tells "not mine to grant" from "granted with these terms".
    """
    from django.contrib.contenttypes.models import ContentType

    object_pk = getattr(obj, "pk", None)
    if object_pk is None or peer is None:
        return None
    obj_ct = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    return _federated_dataset_terms(peer, remote_user_id, obj_ct, [object_pk]).get(str(object_pk))


def federated_dataset_visible_terms(peer, remote_user_id: str, content_type):
    """Objects of *content_type* a peer reaches through datasets shared with it, with terms.

    The listing half of the pair registered with
    ``register_federated_read_extension``, resolved by the same
    :func:`_federated_dataset_terms` as the per-object half, so the two cannot
    disagree: a listing that advertises a size computed one way for bytes decided
    the other is the failure the shared resolution prevents.

    Deleted datasets are excluded; the items' own visibility is the caller's
    business, as it is for directly granted ids.
    """
    return _federated_dataset_terms(peer, remote_user_id, content_type)
