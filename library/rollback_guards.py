"""Rollback guards for the pool and release models: the rollbacks that would restore state past a pool rule.

The activity rollback API restores a row's audited state directly, past every endpoint. The pool
rules in ``library.pools`` and the release record in ``library.release`` are enforced by the
endpoints and the release command, so each model they govern registers a guard here (through
``activity.audit.register_rollback_guard`` from ``LibraryConfig.ready()``) that refuses a rollback
restoring what those paths would refuse:

- a dataset rollback that changes the pool configuration or the gate (``submission_profile``,
  ``submission_group``, ``submissions_open``, ``release_gated``), and the rollback of a pool's
  creation, which would trash it past ``ensure_deletable``;
- a dataset rollback that changes its public listing (``public_listing``), which only the author or
  a superuser decides and a write grantee's rollback would otherwise restore after it was cleared;
- any rollback of a release run, a run's sign-off or a curator's approval: each is a record of
  something that happened, and restoring or removing one rewrites what a release relied on;
- a membership rollback in a release-gated dataset or a pool, or one that moves a member's release
  pointer: members arrive through the gate or the add endpoint and leave through purge or veto;
- a membership rollback restoring a member its recorded adder may no longer share, or one recorded
  before the adder was, and any rollback changing who added a member: the add endpoint asks for share;
- a dataset metadata rollback that changes the subject schema, which the schema endpoint checks
  against the values in use and the pool's lock, and any rollback of a member's subject values,
  which the trail withholds and so cannot restore;
- any rollback of a contributor's ledger or a spooled submission file;
- any rollback of a pooled (system-authored) recording, which would restore a withdrawn or vetoed
  member, or edit one past the pool's rules.

Guards apply to superusers too; they protect invariants rather than access.
"""

from __future__ import annotations

from typing import Any

_POOL_FIELDS = ("submission_profile", "submission_group_id", "submissions_open", "release_gated")
_POOL_DEFAULTS = {
    "submission_profile": "",
    "submission_group_id": None,
    "submissions_open": False,
    "release_gated": False,
}


def _restored_state(change, existing_obj: Any) -> dict | None:
    """The fields a rollback of *change* would write, or ``None`` for a creation rollback, which deletes."""
    from activity.audit import rollback_target_state

    return rollback_target_state(change, existing_obj)


def dataset_guard(change, existing_obj: Any) -> str | None:
    """Refuse a dataset rollback that would change the pool configuration, the gate or the public listing, or trash
    a pool.
    """
    from library.pools import is_pool

    state = _restored_state(change, existing_obj)
    if state is None:
        if existing_obj is not None and is_pool(existing_obj):
            return "A submission pool is not removed by rolling back its creation; dissolve or purge it."
        return None
    for field in _POOL_FIELDS:
        current = getattr(existing_obj, field) if existing_obj is not None else _POOL_DEFAULTS[field]
        restored = state.get(field, current)
        if (restored or _POOL_DEFAULTS[field]) != (current or _POOL_DEFAULTS[field]):
            return "A rollback cannot change a dataset's submission pool or release gating."
    current_listing = getattr(existing_obj, "public_listing_id", None)
    if state.get("public_listing_id", current_listing) != current_listing:
        return "A rollback cannot change a dataset's public listing; its author lists or unlists it."
    return None


def refuse_always(reason: str):
    """A guard refusing every rollback of its model, with *reason*."""

    def guard(change, existing_obj: Any) -> str | None:
        return reason

    return guard


def dataset_item_guard(change, existing_obj: Any) -> str | None:
    """Refuse a membership rollback in a gated dataset or a pool, or one that moves the release pointer."""
    return _membership_refusal(change, existing_obj, _datasets_by_key(_membership_dataset_ids(change, existing_obj)))


def dataset_item_guard_batch(entries: list) -> dict:
    """:func:`dataset_item_guard` for a chunk of the change listing: the datasets of every entry read once."""
    datasets = _datasets_by_key(set().union(*(_membership_dataset_ids(change, obj) for change, obj in entries)))
    refusals = ((change.pk, _membership_refusal(change, obj, datasets)) for change, obj in entries)
    return {pk: reason for pk, reason in refusals if reason}


def _membership_dataset_ids(change, existing_obj: Any) -> set[str]:
    """The datasets a membership rollback would touch, as text: the one it restores into and the one the row is in."""
    state = _restored_state(change, existing_obj) or {}
    return {str(key) for key in (state.get("dataset_id"), getattr(existing_obj, "dataset_id", None)) if key is not None}


def _datasets_by_key(dataset_ids: set[str]) -> dict:
    """The datasets among *dataset_ids* that exist, by primary key as text, however a recorded state spelled it."""
    from library.models import Dataset

    if not dataset_ids:
        return {}
    return {str(dataset.pk): dataset for dataset in Dataset.objects.filter(pk__in=dataset_ids)}


def _membership_refusal(change, existing_obj: Any, datasets: dict) -> str | None:
    """The membership rule, with *datasets* the loaded datasets by primary key as text."""
    from library.pools import is_pool

    state = _restored_state(change, existing_obj) or {}
    for dataset_id in _membership_dataset_ids(change, existing_obj):
        dataset = datasets.get(dataset_id)
        if dataset is not None and (dataset.release_gated or is_pool(dataset)):
            return "The members of a release-gated dataset are not changed by rollback."
    if existing_obj is not None and "release_id" in state and state["release_id"] != existing_obj.release_id:
        return "A member's release is not changed by rollback."
    return _adder_refusal(change, existing_obj, state)


def _adder_refusal(change, existing_obj: Any, state: dict) -> str | None:
    """Refuse a membership rollback the add endpoint would refuse: restoring one its adder may no longer share.

    Adding an object to a dataset shares it, so the add route asks for share. A rollback restoring a removed
    membership is held to the same: it needs the recorded adder, who may share the member now. One recorded before
    the adder was is refused, since the row would take the dataset's author, who did not add it. A rollback that
    changes a membership's adder or its member is refused outright; the adder is a record of who shared what.
    """
    from django.contrib.contenttypes.models import ContentType

    from epicurrents.granting import share_refusal, standing_delegations

    if not state:
        # A creation's rollback removes the membership, which shares nothing.
        return None
    if existing_obj is not None:
        if "added_by_id" in state and state["added_by_id"] != existing_obj.added_by_id:
            return "Who added a member is not changed by rollback."
        for field in ("content_type_id", "object_id"):
            if field in state and str(state[field]) != str(getattr(existing_obj, field)):
                return "A membership's member is not changed by rollback; add the object instead."
        return None
    adder = state.get("added_by_id")
    if adder is None:
        return "This membership was recorded without its adder, so it cannot be restored; add the member again."
    content_type_id, object_id = state.get("content_type_id"), state.get("object_id")
    unknown = "The membership's member cannot be read from its record, so it is not restored by rollback."
    if content_type_id is None or object_id is None:
        return unknown
    try:
        member_ct = ContentType.objects.get_for_id(int(content_type_id))
    except (ContentType.DoesNotExist, TypeError, ValueError):
        return unknown
    if (str(object_id), int(adder)) not in standing_delegations(member_ct, [object_id], [adder]):
        return "The member's adder may no longer share it, so the membership is not restored by rollback."
    model = member_ct.model_class()
    member = model._base_manager.filter(pk=object_id).first() if model is not None else None
    if member is not None and share_refusal(member):
        return "The member is held from further sharing, so the membership is not restored by rollback."
    return None


def dataset_meta_guard(change, existing_obj: Any) -> str | None:
    """Refuse a dataset metadata rollback that would change the subject schema."""
    state = _restored_state(change, existing_obj)
    current = getattr(existing_obj, "subject_schema", None) or []
    restored = [] if state is None else state.get("subject_schema", current) or []
    if restored != current:
        return "A dataset's subject schema is changed through its endpoint, which checks it against the values in use."
    return None


def recording_guard(change, existing_obj: Any) -> str | None:
    """Refuse any rollback of a pooled (system-authored) recording."""
    from library.release import system_user_id

    return _pooled_recording_refusal(change, existing_obj, system_user_id())


def recording_guard_batch(entries: list) -> dict:
    """:func:`recording_guard` for a chunk of the change listing: the system user read once."""
    from library.release import system_user_id

    system_id = system_user_id()
    refusals = ((change.pk, _pooled_recording_refusal(change, obj, system_id)) for change, obj in entries)
    return {pk: reason for pk, reason in refusals if reason}


def _pooled_recording_refusal(change, existing_obj: Any, system_id: int | None) -> str | None:
    """The pooled-recording rule, with *system_id* the system user's primary key or ``None`` where there is none."""
    if system_id is None:
        return None
    state = change.before_state or {}
    authors = {state.get("author_id"), getattr(existing_obj, "author_id", None)}
    if system_id in authors:
        return "A pooled recording is withdrawn through the purge path and is not restored by rollback."
    return None


ROLLBACK_GUARDS = {
    "library.dataset": dataset_guard,
    "library.datasetitem": dataset_item_guard,
    "library.datasetmeta": dataset_meta_guard,
    "library.datasetitemsubject": refuse_always(
        "A member's subject values are not kept in the audit trail, so a rollback has nothing to restore."
    ),
    "library.datasetrelease": refuse_always("A release run is a record and is not rolled back."),
    "library.datasetreleasesignoff": refuse_always("A release run's sign-off is a record and is not rolled back."),
    "library.memberapproval": refuse_always("A curator's approval is withdrawn by its curator, not by rollback."),
    "recordings.submissionledger": refuse_always("A contributor's ledger is not rolled back."),
    "recordings.submissionfile": refuse_always("A spooled submission is not rolled back."),
    "recordings.recording": recording_guard,
}

#: The guards that run a query, each with its form for a chunk of the change listing.
ROLLBACK_GUARD_BATCHES = {
    dataset_item_guard: dataset_item_guard_batch,
    recording_guard: recording_guard_batch,
}
