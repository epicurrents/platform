"""Cutting a page of a listing from the rows a caller reads.

A listing of objects under per-object access has three parts, and this module holds the two that every listing
shares. It narrows its queryset to the caller's read candidates (``narrow_to_candidates``), so the rows walked grow
with what the caller holds; it decides the remaining rows a chunk at a time through
:func:`epicurrents.permissions.get_read_access_results`, so a chunk costs a fixed number of queries; and it cuts the
page from the rows that passed (``read_page``), so a dropped row never shortens a page. Which rows pass is the
listing's own rule, given as a function of a chunk: ``readable_keys`` is the usual one, and a listing with a rule of
its own, such as the recording listing's FAILED hiding, wraps it.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator
from itertools import batched, islice
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.db.models import CharField, Q, QuerySet
from django.db.models.functions import Cast

from epicurrents.permissions import get_read_access_results, read_candidate_filter

#: Rows decided together. A chunk costs the resolver's fixed number of queries, so the size trades rows loaded past the
#: end of a page against round trips on a walk through rows the caller does not read.
READ_PAGE_CHUNK = 200


def narrow_to_candidates(user: Any, queryset: QuerySet) -> QuerySet:
    """Narrow *queryset*, rows of one model, to those *user* authored or might read through a grant.

    The candidates are :func:`epicurrents.permissions.read_candidate_filter`'s, compared in the database against the
    primary key cast to text, so no id list is sent with the query. *queryset* is returned unchanged when an extension
    cannot name its candidates, and the listing then decides every row. A prefilter only: the rows that remain still
    go through the resolver.
    """
    model = queryset.model
    content_type = ContentType.objects.get_for_model(model, for_concrete_model=False)
    kept = read_candidate_filter(user, content_type, "read_candidate_key")
    if kept is None:
        return queryset
    if any(field.name == "author" for field in model._meta.get_fields()):
        kept |= Q(author=user)
    return queryset.alias(read_candidate_key=Cast("pk", CharField())).filter(kept)


def readable_keys(user: Any, objects: Iterable[Any], *, authored: bool = True, share_token: str | None = None) -> set:
    """The primary keys among *objects*, of one model, that *user* reads.

    An object passes when :func:`epicurrents.permissions.get_read_access_results` grants it or, with *authored*, when
    *user* is its author, which the resolver leaves to its caller as ``can_read_object`` does.
    """
    objects = list(objects)
    user_pk = getattr(user, "pk", None)
    own = set()
    if authored and user_pk is not None:
        own = {obj.pk for obj in objects if getattr(obj, "author_id", None) == user_pk}
    rest = [obj for obj in objects if obj.pk not in own]
    granted = get_read_access_results(user, rest, share_token=share_token) if rest else {}
    return own | {obj.pk for obj in rest if str(obj.pk) in granted}


def iter_readable(
    rows: Iterable[Any], readable: Callable[[list], Collection], *, chunk_size: int = READ_PAGE_CHUNK
) -> Iterator[Any]:
    """Yield the rows of *rows* that pass, in order, deciding them *chunk_size* at a time.

    *readable* takes a chunk of rows and returns the primary keys of those that pass. A chunk is read and decided only
    when the consumer reaches it, so a caller that stops early pays for the chunks it used.
    """
    for chunk in batched(rows, chunk_size):
        chunk = list(chunk)
        kept = readable(chunk)
        for row in chunk:
            if row.pk in kept:
                yield row


def read_page(
    rows: Iterable[Any],
    readable: Callable[[list], Collection],
    *,
    offset: int,
    limit: int,
    chunk_size: int = READ_PAGE_CHUNK,
) -> list:
    """The page of *rows* at *offset* of at most *limit* rows, counted over the rows that pass *readable*."""
    return list(islice(iter_readable(rows, readable, chunk_size=chunk_size), offset, offset + limit))
