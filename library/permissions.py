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
   (``_conveyed_memberships``). The dataset's own rows, and the adder's rows on
   the member, count only while they stand
   (``epicurrents.permissions.settle_rows``). Dropping that check lets any reader of an object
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

The right to annotate reaches a dataset's items the same way, through
``can_annotate_via_dataset``: a standing ``can_annotate`` row on the dataset, and
a membership whose adder may confer the right on the item. Dropping the second
half lets anyone who may share an object annotate it by way of a dataset of their
own.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ninja.errors import HttpError

from epicurrents.permissions import is_integer_key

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


def _conveyed_memberships(content_type, memberships, view=None) -> dict[tuple[str, int], bool]:
    """Which of *memberships* still convey read, each with the ``apply_middleware`` its adder caps it at.

    *memberships* are ``(object_id, dataset_id, added_by_id)`` triples of members of *content_type*. Adding an object to
    a dataset shares it, so a membership conveys only while its adder may share the member
    (:func:`epicurrents.granting.standing_delegations`) and no share guard holds the member, both decided now. The
    value is ``True`` when the adder reads the member de-identified, which then holds whatever the dataset's own grant
    says. A membership with no adder, its account erased, conveys nothing. Keyed by ``(object_id, dataset_id)``. *view*
    names the rows that count, as in :func:`_dataset_terms`.
    """
    from epicurrents.granting import share_refused_ids, standing_delegations

    memberships = [(str(object_id), dataset_id, added_by_id) for object_id, dataset_id, added_by_id in memberships]
    if not memberships:
        return {}
    object_ids = {object_id for object_id, _, _ in memberships}
    delegations = standing_delegations(content_type, object_ids, {adder for _, _, adder in memberships}, view=view)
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


# A primary key as ``str(pk)`` writes it: digits with no leading zero, within a bigint.
_INTEGER_KEY = r"^(0|[1-9][0-9]{0,17})$"


def _member_key(model):
    """The outer row's ``object_id`` as *model*'s primary key, for a subquery that looks the member up by its key.

    An integer key is compared typed, so the lookup is the key's own index whatever the author holds; an ``object_id``
    that is not such a key reads as no key rather than failing the cast. Any other key type is compared as text.
    """
    from django.db.models import BigIntegerField, Case, CharField, IntegerField, OuterRef, When
    from django.db.models.functions import Cast
    from django.db.models.lookups import Regex

    pk = model._meta.pk
    if isinstance(pk, IntegerField):
        object_id = OuterRef("object_id")
        return None, Case(When(Regex(object_id, _INTEGER_KEY), then=Cast(object_id, BigIntegerField())))
    return Cast("pk", CharField()), OuterRef("object_id")


def _written_by(model, author_ref: str):
    """A subquery condition: the object of *model* named by the outer row's ``object_id`` was written by *author_ref*.

    The member is found by its key (:func:`_member_key`), then its author compared, so each outer row costs one index
    probe however many objects the author wrote.
    """
    from django.db.models import Exists, OuterRef

    cast_key, outer_key = _member_key(model)
    members = model._base_manager.filter(author_id=OuterRef(author_ref))
    if cast_key is None:
        return Exists(members.filter(pk=outer_key))
    return Exists(members.alias(member_key=cast_key).filter(member_key=outer_key))


def delegation_conditions() -> dict:
    """The ways a membership's adder may share its member, as conditions on a ``DatasetItem`` queryset.

    The database form of the cheap half of :func:`epicurrents.granting.standing_delegations`, for a listing that
    decides many memberships without sending their ids to the database and back. ``superuser`` (the adder is one) and
    ``author`` (the adder wrote the member) each decide a membership by themselves. ``held`` is the adder holding
    active ``can_share`` and ``can_read`` rows on the member, targeting them or a group of theirs, whoever gave them:
    whether those rows stand depends on their givers' own rights, a closure the database is not asked
    (``epicurrents.permissions.settle_rows``), so a membership meeting only ``held`` is decided in Python by
    :func:`conveying_memberships`, and one meeting none of the three conveys nothing. Each is a ``Q``. A membership
    with no adder meets none. Share guards are not in them; see :func:`conveying_memberships`. ``unplaced`` is a member
    of a type ``author`` does not ask about, one with no registration (a nested dataset, for one), which Python decides
    too.
    """
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import Exists, OuterRef, Q

    from epicurrents.models import AccessRight

    rows = (
        AccessRight.objects.active()
        .filter(content_type=OuterRef("content_type"), object_id=OuterRef("object_id"))
        .filter(Q(access_target_id=OuterRef("added_by_id")) | Q(access_target_group__user=OuterRef("added_by_id")))
    )
    author = Q(pk__in=[])
    placed = []
    for model in _member_models():
        member_ct = ContentType.objects.get_for_model(model, for_concrete_model=False)
        placed.append(member_ct.pk)
        author |= Q(content_type=member_ct) & _written_by(model, "added_by_id")
    return {
        "superuser": Q(added_by__is_superuser=True),
        "author": author,
        "held": Exists(rows.filter(can_share=True)) & Exists(rows.filter(can_read=True)),
        "unplaced": ~Q(content_type__in=placed),
    }


def conveying_memberships(memberships, *, exact: bool = True):
    """Narrow a ``DatasetItem`` queryset to the memberships that convey read now: the database form of
    :func:`_conveyed_memberships`, without the terms.

    The adder may share the member and no share guard holds it. A membership whose adder is a superuser or wrote the
    member is decided in the database. The rest, the memberships a delegate added, are loaded in one query and decided
    together by :func:`epicurrents.granting.standing_delegations`, a fixed number of queries per member type. The
    queryset returned names the smaller of two lists, the memberships that stand or those that do not, so it stays one
    lazy query, and a dataset filled by its members' authors costs one more query, which finds nothing to decide.
    Where a share guard is registered for a member type, the members of that type are loaded too. With *exact* false
    nothing is decided in Python: the memberships a delegate added whose adder holds rows are kept, and those of a
    member type the database is not asked about, a superset for a listing prefilter whose rows are each decided
    afterwards.
    """
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import Q

    from epicurrents.granting import standing_delegations

    conditions = delegation_conditions()
    certain = conditions["superuser"] | conditions["author"]
    with_adder = memberships.filter(added_by__isnull=False)
    if not exact:
        return _without_guarded(memberships, with_adder.filter(certain | conditions["held"] | conditions["unplaced"]))
    delegated = with_adder.exclude(certain)
    by_type: dict[int, list[tuple]] = {}
    for pk, content_type_id, object_id, added_by_id in delegated.values_list(
        "pk", "content_type_id", "object_id", "added_by_id"
    ):
        by_type.setdefault(content_type_id, []).append((pk, str(object_id), added_by_id))
    if not by_type:
        return _without_guarded(memberships, with_adder.filter(certain))
    standing: list[int] = []
    lapsed: list[int] = []
    for content_type_id, found in by_type.items():
        member_ct = ContentType.objects.get_for_id(content_type_id)
        delegations = standing_delegations(
            member_ct, {object_id for _, object_id, _ in found}, {adder for _, _, adder in found}
        )
        for pk, object_id, adder in found:
            (standing if (object_id, adder) in delegations else lapsed).append(pk)
    if not lapsed:
        conveying = with_adder
    elif len(lapsed) <= len(standing):
        conveying = with_adder.exclude(pk__in=lapsed)
    else:
        conveying = with_adder.filter(certain | Q(pk__in=standing))
    return _without_guarded(memberships, conveying)


def _without_guarded(memberships, conveying):
    """*conveying* without the members of *memberships* a share guard holds now."""
    from django.contrib.contenttypes.models import ContentType

    from epicurrents.granting import _SHARE_GUARDS, share_refused_ids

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


def _dataset_terms(caller, content_type, keys, view=None) -> dict:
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

    *view* is an ``epicurrents.permissions.RowView`` naming the rows that count, on the datasets and on the members,
    for a caller asking what a change to them would serve; ``None`` is the rows as they are.
    """
    from django.contrib.contenttypes.models import ContentType

    from epicurrents.permissions import CURRENT_ROWS, ROW_FIELDS, ReadAccessTerms, settle_rows
    from library.models import Dataset, DatasetItem

    view = view or CURRENT_ROWS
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
    rights = list(
        view.rows()
        .filter(
            content_type=dataset_ct,
            object_id__in=sorted({str(dataset_id) for _, dataset_id, _ in memberships}),
            can_read=True,
        )
        .filter(target_filter)
        .values(*ROW_FIELDS)
    )
    # A dataset row given by a delegate on the dataset holds only while they may still share it, on capped terms.
    effects = settle_rows(dataset_ct, rights, view=view)
    for row in rights:
        effect = effects.get(row["pk"])
        if effect is not None and effect.can_read and is_integer_key(row["object_id"]):
            rows_of.setdefault(int(row["object_id"]), []).append((row["access_target_id"], effect.apply_middleware))
    conveyed = _conveyed_memberships(content_type, [row for row in memberships if row[1] in rows_of], view)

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

    True when the caller holds an active ``can_read`` row on the live dataset, by user, group or share token, that
    stands (``epicurrents.permissions.settle_rows``); a release-gated dataset conveys nothing to a share token. Not every member then resolves: one whose membership no
    longer conveys (:func:`lapsed_member_ids`) does not, and a read-visibility gate may hide one.
    """
    from django.contrib.contenttypes.models import ContentType

    from epicurrents.models import AccessRight
    from epicurrents.permissions import ROW_FIELDS, _read_caller, settle_rows
    from library.models import Dataset

    token_value = (share_token or "").strip()
    if dataset.deleted_at is not None or (token_value and dataset.release_gated):
        return False
    target_filter = _caller_filter(_read_caller(user, token_value or None))
    if not target_filter:
        return False
    dataset_ct = ContentType.objects.get_for_model(Dataset, for_concrete_model=False)
    rows = list(
        AccessRight.objects.active()
        .filter(content_type=dataset_ct, object_id=str(dataset.pk), can_read=True)
        .filter(target_filter)
        .values(*ROW_FIELDS)
    )
    effects = settle_rows(dataset_ct, rows, authors={str(dataset.pk): dataset.author_id})
    return any(effect.can_read for effect in effects.values())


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


def can_annotate_via_dataset(user, obj) -> bool:
    """Whether the right to annotate reaches *user* on *obj* through a Dataset, registered in ``LibraryConfig.ready()``.

    It does where a live dataset holds *obj* by a membership that still conveys (:func:`_conveyed_memberships`), a
    standing ``can_annotate`` row on that dataset targets the user or one of their groups, and the account that added
    *obj* could confer the right on it (``epicurrents.granting.conferrable_rights``): its author, a superuser, or a
    sharer whose own row on it holds the right. Write or share on the dataset reaches no member.
    """
    from django.contrib.auth import get_user_model
    from django.contrib.contenttypes.models import ContentType

    from epicurrents.granting import conferrable_rights
    from epicurrents.models import AccessRight
    from epicurrents.permissions import ROW_FIELDS, _read_caller, settle_rows
    from library.models import Dataset, DatasetItem

    object_pk = getattr(obj, "pk", None)
    target_filter = _caller_filter(_read_caller(user))
    if object_pk is None or not target_filter:
        return False
    content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    memberships = list(
        DatasetItem.objects.filter(
            content_type=content_type, object_id=str(object_pk), dataset__deleted_at__isnull=True
        ).values_list("object_id", "dataset_id", "added_by_id")
    )
    if not memberships:
        return False

    dataset_ct = ContentType.objects.get_for_model(Dataset, for_concrete_model=False)
    rows = list(
        AccessRight.objects.active()
        .filter(
            content_type=dataset_ct,
            object_id__in=[str(dataset_id) for _, dataset_id, _ in memberships],
            can_annotate=True,
        )
        .filter(target_filter)
        .values(*ROW_FIELDS)
    )
    effects = settle_rows(dataset_ct, rows)
    granting = {str(row["object_id"]) for row in rows if row["pk"] in effects and effects[row["pk"]].can_annotate}
    memberships = [membership for membership in memberships if str(membership[1]) in granting]
    conveyed = _conveyed_memberships(content_type, memberships)
    adder_ids = {added_by for object_id, dataset_id, added_by in memberships if (object_id, dataset_id) in conveyed}
    adders = get_user_model()._base_manager.filter(pk__in=adder_ids)
    return any(conferrable_rights(adder, obj).can_annotate for adder in adders)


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
    out (:func:`conveying_memberships`), in the same subquery, so a lapsed member is no candidate through it; one whose
    adder shares it only through a delegate's rows is kept, and decided when the listing checks it.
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
    # A prefilter: the delegated memberships stay in, undecided, so the subquery stays lazy.
    return conveying_memberships(members, exact=False).values_list("object_id", flat=True)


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
    from epicurrents.permissions import ROW_FIELDS, ReadAccessTerms, is_federated_media, settle_rows
    from library.models import Dataset, DatasetItem

    if peer is None:
        return {}
    dataset_ct = ContentType.objects.get_for_model(Dataset, for_concrete_model=False)
    media = is_federated_media(content_type)
    grants = AccessRight.objects.active().filter(content_type=dataset_ct, can_read=True, federated_peer=peer)
    grants = list(
        grants.filter(Q(remote_user_id="") | Q(remote_user_id=remote_user_id)).values(
            *ROW_FIELDS, "remote_user_id", "include_media"
        )
    )
    # A dataset grant given by a delegate on the dataset holds only while they may still share it, on capped terms.
    effects = settle_rows(dataset_ct, grants)
    grants_of: dict[int, list[tuple]] = {}
    for grant in grants:
        effect = effects.get(grant["pk"])
        if effect is not None and effect.can_read and is_integer_key(grant["object_id"]):
            withholds = media and not grant["include_media"]
            grants_of.setdefault(int(grant["object_id"]), []).append(
                (bool(grant["remote_user_id"]), effect.apply_middleware, withholds)
            )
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
