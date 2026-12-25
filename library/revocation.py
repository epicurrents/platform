"""Whether removing an access row would turn somebody raw on what they read through a dataset.

A dataset's row sets the terms its reader has on every member, and another dataset may hold the same member on raw
ones, so a delegate who removes a row can widen a read on an object the row does not name. ``epicurrents.granting``
asks :func:`turns_raw_through_datasets` beside its own question about the object's rows, and refuses a delegate's
revocation on either answer. The terms come from the resolver that serves them (``library.permissions._dataset_terms``),
asked with the rows as they would be, so the two cannot disagree about a ranking or a cap.

Contract test: ``epicurrents/tests/test_revocation_terms.py``.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from epicurrents.models import AccessRight
from epicurrents.permissions import (
    ReadCaller,
    RowView,
    _direct_read_terms,
    _groups_reaching,
    is_integer_key,
    object_authors,
)
from library.models import Dataset, DatasetItem
from library.permissions import _dataset_terms


def turns_raw_through_datasets(right: AccessRight, user: Any, obj: Any, content_type: Any, changed: set[int]) -> bool:
    """Whether somebody reads an object de-identified now or later, and without *right*, a row on *obj*, would read it
    raw through a dataset.

    *changed* are the accounts reached by *right* or by a row that rests on it. Two kinds of object are asked about:
    *obj* itself, where a dataset holds it, and the members of *obj* where it is a dataset. The first is asked of
    everyone the datasets reach when *changed* names an account that added *obj* to one, since that membership lapses
    with the adder's right. As in ``epicurrents.granting``, the rows *user* gave are also taken as gone, and every
    later expiry is asked about.

    An object hidden from the reader now, one in the trash for example, counts as if it were not. A row that reaches a
    peer or a share link is not asked about, and neither is a read through another extension.
    """
    live = DatasetItem.objects.filter(dataset__deleted_at__isnull=True)
    itself = live.filter(content_type=content_type, object_id=str(obj.pk))
    adders = set(itself.values_list("added_by_id", flat=True))
    if adders and _turns_raw(right, user, itself, None if adders & changed else changed):
        return True
    # The dataset's own raw rows are left out: whoever would be left to one reads the dataset itself raw, which its
    # rows answer.
    return isinstance(obj, Dataset) and _turns_raw(right, user, live.filter(dataset=obj), changed, besides=obj.pk)


def _same_object(items):
    """A condition: *items* hold the object the outer membership names."""
    return Exists(items.filter(content_type=OuterRef("content_type"), object_id=OuterRef("object_id")))


def _turns_raw(right, user, held, people: set[int] | None, besides: int | None = None) -> bool:
    """:func:`turns_raw_through_datasets` for the objects the memberships *held* name and the accounts *people*,
    ``None`` for anybody. *besides* is a dataset whose raw rows are not looked for."""
    dataset_ct = ContentType.objects.get_for_model(Dataset, for_concrete_model=False)
    on_datasets = AccessRight.objects.active().filter(content_type=dataset_ct)

    # Nobody turns raw but by a raw row on another dataset with the object in it, which most readers do not hold.
    raw_rows = on_datasets.filter(can_read=True, apply_middleware=False)
    if people is not None:
        raw_rows = raw_rows.filter(
            Q(access_target_id__in=people) | Q(access_target_group_id__in=list(_groups_reaching(people)))
        )
    raw_rows = [
        row
        for row in raw_rows.exclude(access_target=None, access_target_group=None).values_list(
            "object_id", "access_target_id", "access_target_group_id"
        )
        if is_integer_key(row[0]) and int(row[0]) != besides
    ]
    raw_items = DatasetItem.objects.filter(
        dataset__in={int(object_id) for object_id, _, _ in raw_rows}, dataset__deleted_at__isnull=True
    )
    memberships = list(
        DatasetItem.objects.filter(_same_object(held), _same_object(raw_items))
        .filter(dataset__deleted_at__isnull=True, added_by__isnull=False)
        .values_list("content_type_id", "object_id", "dataset_id", "added_by_id")
    )
    if not memberships:
        return False
    in_play = {str(dataset_id) for _, _, dataset_id, _ in memberships}
    readers = _readers(
        {target for object_id, target, _ in raw_rows if object_id in in_play} - {None},
        {group for object_id, _, group in raw_rows if object_id in in_play} - {None},
        people,
    )
    if not readers:
        return False

    objects, adders, authors = _telling_objects(memberships, set(readers))
    keep = Q(content_type=dataset_ct, object_id__in=in_play)
    for type_id, keys in objects.items():
        keep |= Q(content_type_id=type_id, object_id__in=keys)
    rows = list(
        AccessRight.objects.active()
        .filter(keep)
        .values("pk", "access_giver_id", "access_target_id", "access_target_group_id", "expires_at")
    )
    # The accounts whose own terms cap what the rows and memberships convey.
    capping = ({row["access_giver_id"] for row in rows} | adders) - {None}
    members_of = _groups_reaching(capping | readers.keys())
    groups_of: dict[int, set[int]] = defaultdict(set)
    for group_id, members in members_of.items():
        for member in members:
            groups_of[member].add(group_id)

    moments = {timezone.now()}
    rows_of: dict[int, list[dict]] = defaultdict(list)
    for row in rows:
        target = row["access_target_id"]
        reached = {target} if target is not None else members_of.get(row["access_target_group_id"], set())
        if row["expires_at"] is not None and reached & capping:
            moments.add(row["expires_at"])
        for reader in reached & readers.keys():
            rows_of[reader].append(row)

    given = frozenset(row["pk"] for row in rows if row["access_giver_id"] == user.pk)
    asked = set()
    for reader, account in readers.items():
        wrote = frozenset(key for key, author_id in authors.items() if author_id == reader)
        # Readers the same rows reach, who wrote the same objects, read alike.
        alike = (frozenset(row["pk"] for row in rows_of[reader]), wrote)
        if alike in asked:
            continue
        asked.add(alike)
        caller = ReadCaller(user=account, group_ids=tuple(groups_of[reader]))
        # An author reads what they wrote raw on any terms, so nothing widens it.
        theirs = {type_id: {key for key in keys if (type_id, key) not in wrote} for type_id, keys in objects.items()}
        for moment in moments | {row["expires_at"] for row in rows_of[reader] if row["expires_at"] is not None}:
            for gone in {frozenset(), given}:
                withheld = _read_on(caller, theirs, RowView(at=moment, without=gone), deidentified=True)
                if any(withheld.values()) and any(
                    _read_on(
                        caller, withheld, RowView(at=moment, without=gone | {right.pk}), deidentified=False
                    ).values()
                ):
                    return True
    return False


def _readers(targets: set[int], groups: set[int], people: set[int] | None) -> dict[int, Any]:
    """The accounts among *targets* and the members of *groups*, by id: those of *people* where it is given, and no
    superuser, who reads everything raw."""
    accounts = get_user_model().objects.filter(is_superuser=False)
    if groups:
        through = get_user_model().groups.through
        targets = targets | set(through.objects.filter(group_id__in=groups).values_list("user_id", flat=True))
    return {account.pk: account for account in accounts.filter(pk__in=targets if people is None else targets & people)}


def _telling_objects(memberships: list[tuple], readers: set[int]) -> tuple[dict, set[int], dict]:
    """The objects of *memberships* to ask about, by content type id; the accounts that added them; and the author of
    each, by type and id.

    Two members of the same datasets read alike where nothing but the datasets' rows decides them, so one of them
    answers for all, however many the datasets share. An object is asked about for itself where a share guard may hold
    it, an adder is neither its author nor a superuser, one of *readers* wrote it, or a row of its own reaches one
    of them.
    """
    from epicurrents.granting import share_refused_ids

    added: dict[int, dict[str, set]] = defaultdict(lambda: defaultdict(set))
    for type_id, object_id, dataset_id, adder in memberships:
        added[type_id][object_id].add((dataset_id, adder))
    adders = {adder for _, _, _, adder in memberships}
    groups = _groups_reaching(readers)
    superusers = set(get_user_model().objects.filter(pk__in=adders, is_superuser=True).values_list("pk", flat=True))
    objects: dict[int, set[str]] = {}
    authors: dict[tuple[int, str], Any] = {}
    for type_id, found in added.items():
        content_type = ContentType.objects.get_for_id(type_id)
        wrote = object_authors(content_type, found)
        alone = set(share_refused_ids(content_type, found))
        alone.update(
            AccessRight.objects.active()
            .filter(content_type=content_type, can_read=True)
            .filter(Q(access_target_id__in=readers) | Q(access_target_group_id__in=list(groups)))
            .values_list("object_id", flat=True)
        )
        chosen: dict[Any, str] = {}
        for object_id, pairs in found.items():
            author_id = wrote.get(object_id)
            if (
                object_id in alone
                or author_id in readers
                or any(adder != author_id and adder not in superusers for _, adder in pairs)
            ):
                chosen[object_id] = object_id
            else:
                chosen.setdefault(frozenset(dataset_id for dataset_id, _ in pairs), object_id)
        objects[type_id] = set(chosen.values())
        authors.update({(type_id, key): wrote.get(key) for key in objects[type_id]})
    return objects, adders, authors


def _read_on(caller: ReadCaller, objects: dict[int, set[str]], view: RowView, *, deidentified: bool) -> dict:
    """The ones among *objects*, by content type id, that *caller* reads *deidentified*, or raw, on the rows of *view*:
    by a row of the object's own, and through a dataset where none grants the read."""
    found = {}
    for type_id, keys in objects.items():
        content_type = ContentType.objects.get_for_id(type_id)
        terms = _direct_read_terms(caller, content_type, sorted(keys), view=view)
        terms.update(_dataset_terms(caller, content_type, keys - terms.keys(), view))
        found[type_id] = {key for key, held in terms.items() if held.granted and held.apply_middleware is deidentified}
    return found
