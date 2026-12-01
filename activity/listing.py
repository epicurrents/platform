"""Reading the change log by the entries a caller might roll back.

The change-log listing serves the entries :func:`activity.audit.can_rollback_change` allows its caller, and the log
holds every tracked write in the deployment. Deciding each entry would make a caller's page grow with the log and
not with what they hold, so the listing reads only the entries the rule could allow and decides those a chunk at a
time through :func:`activity.audit.rollbackable_change_ids`. The candidates are a superset: the decision stays with
the rule, which also applies the rollback guards.

The rule names its rows in two ways, and each is an *arm* here: an entry on an object the caller authored, one arm
for each model with an ``author``, and an entry other than a CREATE on an object the caller holds an active write
row on. The arms are read as a union and never as one filter of alternatives, which the database can only answer
by testing every entry of the log: a caller with three entries then waited on all of it, a second and a half at
two million entries. An arm is a join the database can start from either end, from the caller's objects into the
log's index when they are few and along the log when they are many, and :func:`iter_rollback_candidates` asks each
arm for no more than a chunk so that the choice is open to it.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db import connections
from django.db.models import CharField, Exists, OuterRef, Q, QuerySet
from django.db.models.functions import Cast

from activity.models import ObjectChangeLog
from epicurrents.cursors import newest_first_after
from epicurrents.listings import READ_PAGE_CHUNK
from epicurrents.models import AccessRight


def _candidate_arms(user: Any) -> list[Q]:
    """One filter for each way the rollback rule could allow *user*, who is no superuser, an entry."""
    write_rows = (
        AccessRight.objects.active()
        .for_target(user)
        .filter(can_write=True, content_type_id=OuterRef("content_type_id"), object_id=OuterRef("object_id"))
    )
    arms = [Q(Exists(write_rows)) & ~Q(action=ObjectChangeLog.ACTION_CREATE)]
    for model in apps.get_models():
        author = next((field for field in model._meta.concrete_fields if field.name == "author"), None)
        content_type = ContentType.objects.get_for_model(model, for_concrete_model=False)
        if author is None:
            if hasattr(model, "author"):
                # An author the database cannot be asked about: keep the model's entries and let the rule decide.
                arms.append(Q(content_type_id=content_type.pk))
            continue
        own = (
            model._default_manager.filter(**{author.attname: user.pk})
            .annotate(rollback_candidate_key=Cast("pk", CharField()))
            .values("rollback_candidate_key")
        )
        arms.append(Q(content_type_id=content_type.pk, object_id__in=own))
    return arms


def rollback_candidates(user: Any, queryset: QuerySet, *, limit: int | None = None) -> QuerySet:
    """Narrow *queryset*, change-log entries, to those *user*, who is no superuser, might roll back.

    With *limit*, *queryset* is ordered and the result is its first *limit* candidates: each arm is then cut to
    that many before the union, where the database supports it, so an arm matching half the log is read from the
    newest entry down and not gathered whole. The candidates are matched inside the query, so no id list is sent
    with it.
    """
    cut = limit is not None and connections[queryset.db].features.supports_slicing_ordering_in_compound
    arms = []
    for arm in _candidate_arms(user):
        rows = queryset.filter(arm)
        rows = rows[:limit] if cut else rows.order_by()
        arms.append(rows.values("pk"))
    candidates = queryset.filter(pk__in=arms[0].union(*arms[1:], all=True))
    return candidates if limit is None else candidates[:limit]


def iter_rollback_candidates(
    user: Any, queryset: QuerySet, *, chunk_size: int = READ_PAGE_CHUNK
) -> Iterator[ObjectChangeLog]:
    """Yield the entries of *queryset* that *user* might roll back, newest first, read *chunk_size* at a time.

    *queryset* is ordered by :func:`epicurrents.cursors.resume_newest_first`. Each chunk is one query and starts
    after the last entry of the chunk before, and a chunk is read only when the consumer reaches it.
    """
    rows = queryset
    while True:
        chunk = list(rollback_candidates(user, rows, limit=chunk_size))
        yield from chunk
        if len(chunk) < chunk_size:
            return
        rows = newest_first_after(queryset, chunk[-1].created_at, chunk[-1].pk)
