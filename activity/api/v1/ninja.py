"""Activity v1 REST endpoints — change-log listing, single + bulk rollback."""

from datetime import UTC, datetime

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, transaction
from ninja import NinjaAPI, Query, Schema
from ninja.errors import HttpError

from activity.audit import (
    ChangeHashMismatch,
    RollbackRefused,
    can_rollback_change,
    dangling_reference_refusal,
    log_activity,
    rollback_change,
    rollbackable_change_ids,
    verify_change_hash,
)
from activity.listing import iter_rollback_candidates
from activity.models import ObjectChangeLog
from epicurrents.auth import enforce_session_csrf
from epicurrents.cursors import InvalidCursor, cut_page, resume_newest_first
from epicurrents.listings import iter_readable
from epicurrents.parsers import JSONParser
from epicurrents.permissions import is_integer_key

#: The listing a change-log cursor is issued for; see epicurrents/cursors.py.
_CHANGES_CURSOR = "activity.changes"

#: The 409 of a rollback the database refuses, such as a deleted row whose unique value another row has since taken.
_ROLLBACK_CONFLICT = "This state conflicts with data written since, so it cannot be restored."

api = NinjaAPI(
    title="Activity API",
    version="1",
    urls_namespace="activity-api-v1",
    docs_url=settings.API_DOCS_URL,
    openapi_url=settings.API_OPENAPI_URL,
    parser=JSONParser(),
)


class RollbackOut(Schema):
    """Response payload returned after a successful single rollback."""

    model: str
    object_id: str  # stringified PK of the target object
    change_id: int
    status: str  # currently always the literal "rolled_back"; reserved for future expansion


class BulkRollbackIn(Schema):
    """Request body for the bulk-rollback endpoint."""

    change_ids: list[int]


class BulkRollbackItemOut(Schema):
    """Per-item result within a bulk rollback response."""

    change_id: int
    model: str
    object_id: str  # stringified PK of the target object
    status: str  # currently always the literal "rolled_back"; reserved for future expansion


class BulkRollbackOut(Schema):
    """Response payload returned after a successful bulk rollback."""

    rolled_back: int  # number of change log entries successfully rolled back
    results: list[BulkRollbackItemOut]


class ChangeLogOut(Schema):
    """List item schema for rollback-discoverable change log entries."""

    id: int
    action: str
    model: str
    object_id: str  # stringified PK of the target object; a recording's hash for anyone but a superuser
    project: str
    performed_by: int | None = None  # PK of the User who performed the change; null for system/unauthenticated actions
    activity_id: int | None = None  # PK of the parent Activity row, if the change was made within an API request
    after_hash: str  # 32-char integrity hash from audit.compute_audit_hash
    verified: bool  # True when after_hash matches a fresh recompute of the row's contents; False on tamper / corruption
    erased: bool  # True when the row was erased (subject erasure or row scrub); payload is scrubbed, rollback refused
    created_at: datetime  # month-truncated on a recording's entry for anyone but its author and superusers


class ChangeLogPageOut(Schema):
    """A page of the change-log listing and the cursor for the page after it."""

    items: list[ChangeLogOut]
    next_cursor: str | None = None  # null on the last page; otherwise the next request's ``cursor``


def _stored_state(change) -> dict:
    """The state of a row as *change* stored it: ``before_state``, with a MODIFY's ``changes`` applied over it.

    A DELETE stores the whole row as it stood, a CREATE the row as it was made; a MODIFY or ROLLBACK stores the state
    before and what changed, so the state after is the two together, as the audit hash reads it.
    """
    state = dict(change.before_state) if isinstance(change.before_state, dict) else {}
    if change.action in (ObjectChangeLog.ACTION_MODIFY, ObjectChangeLog.ACTION_ROLLBACK):
        for field, delta in (change.changes or {}).items():
            if isinstance(delta, dict):
                state[field] = delta.get("to")
    return state


class _RecordingEntries:
    """The recordings a set of change entries names, and how each entry on one is served to the caller.

    The change listing and the rollback answers named a recording by its sequential primary key, at the millisecond,
    to a write grantee, and listed the entries of a FAILED recording that every recordings route answers 404 (0b-07).
    A recording entry hidden from the caller (``recordings.lookup``) is left out of the listing and refused as a
    missing entry; one the caller may see is named by its hash, and dated to the month for anyone but the recording's
    author, as ``created_at`` is on the recordings API. A superuser is served every entry as stored.

    A trashed recording is hidden from everyone but its author, as every recordings route has it (ruled 2026-12-20,
    R1-07). A recording that is gone is judged by the state its entry stored (R1-06).

    An entry on an annotation is judged by its target: hidden from every non-superuser while the target is in the
    trash, as the annotation routes answer 404 to every caller then (ruled 2026-12-20), and hidden as the recording's
    own entries are when the target is a recording hidden from the caller. Without this a write grantee listed and
    rolled back their own events on a trashed recording.

    An entry on any other object that has a trash and an author (a media file, a DICOM study, a dataset, a collection)
    is hidden from everyone but its author while the object is in it, or once it was purged from it. Only its own
    trash counts: a live media file stays readable while the recording it hangs off is trashed (ruled 2026-12-20), and
    so do its entries.
    """

    def __init__(self, user, changes):
        from recordings.models import Recording

        self.user = user
        self.superuser = bool(getattr(user, "is_superuser", False))
        self.content_type_id = ContentType.objects.get_for_model(Recording, for_concrete_model=False).pk
        self.last_states: dict[tuple[int, str], dict] = {}
        self.targets = {} if self.superuser else self._annotation_targets(changes)
        keys = {
            change.object_id
            for change in changes
            if change.content_type_id == self.content_type_id and is_integer_key(change.object_id)
        }
        keys |= {key for content_type_id, key in self.targets.values() if content_type_id == self.content_type_id}
        self.recordings = {str(rec.pk): rec for rec in Recording._base_manager.filter(pk__in=keys)} if keys else {}
        self.hidden = self._hidden_keys() if not self.superuser else set()
        self.trashed_targets = self._trashed_targets() if not self.superuser else set()
        self.trashable = {} if self.superuser else self._trashable_rows(changes)

    @staticmethod
    def _annotation_targets(changes) -> dict[int, tuple[int, str]]:
        """The target of each entry on an annotation, by the entry's primary key: the live row's, else the stored one."""
        from annotations.models import AnnotationBase

        by_type: dict[int, list] = {}
        for change in changes:
            by_type.setdefault(change.content_type_id, []).append(change)
        targets: dict[int, tuple[int, str]] = {}
        for content_type_id, entries in by_type.items():
            model = ContentType.objects.get_for_id(content_type_id).model_class()
            if model is None or not issubclass(model, AnnotationBase):
                continue
            keys = {str(change.object_id) for change in entries if is_integer_key(change.object_id)}
            live = {
                str(pk): (ct, str(object_id))
                for pk, ct, object_id in model._base_manager.filter(pk__in=keys).values_list(
                    "pk", "target_content_type_id", "target_object_id"
                )
            }
            for change in entries:
                target = live.get(str(change.object_id))
                if target is None:
                    state = _stored_state(change)
                    if state.get("target_content_type") is None and state.get("target_content_type_id") is None:
                        continue
                    target = (
                        state.get("target_content_type_id", state.get("target_content_type")),
                        str(state.get("target_object_id")),
                    )
                targets[change.pk] = target
        return targets

    def _trashed_targets(self) -> set[tuple[int, str]]:
        """The annotation targets in the trash, of any model with a ``deleted_at`` field."""
        wanted: dict[int, set[str]] = {}
        for content_type_id, key in self.targets.values():
            wanted.setdefault(content_type_id, set()).add(key)
        trashed = set()
        for content_type_id, keys in wanted.items():
            if content_type_id == self.content_type_id:
                trashed |= {
                    (content_type_id, key) for key in keys if getattr(self.recordings.get(key), "deleted_at", None)
                }
                continue
            model = ContentType.objects.get_for_id(content_type_id).model_class()
            if model is None or not any(field.name == "deleted_at" for field in model._meta.get_fields()):
                continue
            keys = {key for key in keys if is_integer_key(key)}
            rows = dict(model._base_manager.filter(pk__in=keys).values_list("pk", "deleted_at"))
            trashed |= {(content_type_id, str(pk)) for pk, deleted_at in rows.items() if deleted_at is not None}
            # An annotation outlives the purge of its media file or study.
            gone = keys - {str(pk) for pk in rows}
            trashed |= {
                (content_type_id, key) for key in gone if self._last_state(content_type_id, key).get("deleted_at")
            }
        return trashed

    def _trashable_rows(self, changes) -> dict[int, dict[str, tuple]]:
        """``(author, deleted_at)`` of the live rows *changes* names, by content type and key.

        Holds a content type, with whichever rows are left, for each model but the recording's that has an author and
        a trash.
        """
        wanted: dict[int, set[str]] = {}
        for change in changes:
            if change.content_type_id != self.content_type_id:
                wanted.setdefault(change.content_type_id, set()).add(str(change.object_id))
        rows: dict[int, dict[str, tuple]] = {}
        for content_type_id, keys in wanted.items():
            model = ContentType.objects.get_for_id(content_type_id).model_class()
            if model is None or not {"author", "deleted_at"} <= {field.name for field in model._meta.get_fields()}:
                continue
            found = model._base_manager.filter(pk__in=[key for key in keys if is_integer_key(key)])
            rows[content_type_id] = {
                str(pk): (author_id, deleted_at)
                for pk, author_id, deleted_at in found.values_list("pk", "author_id", "deleted_at")
            }
        return rows

    def _hidden_keys(self) -> set[str]:
        """Keys of the recordings hidden from the caller: FAILED or trashed and not theirs, or an unreleased member."""
        from library.release import hidden_member_ids
        from recordings.lookup import failed_hidden_from

        hidden = {
            key
            for key, rec in self.recordings.items()
            if failed_hidden_from(rec, self.user) or (rec.deleted_at is not None and rec.author_id != self.user.pk)
        }
        rest = [key for key in self.recordings if key not in hidden]
        if rest:
            content_type = ContentType.objects.get_for_id(self.content_type_id)
            hidden |= hidden_member_ids(self.user, content_type, rest)
        return hidden

    def is_hidden(self, change) -> bool:
        """Whether *change* is an entry on a recording hidden from the caller, or on another object in the trash.

        A recording that is gone is judged by its stored state: FAILED or trashed and not the caller's is hidden. An
        entry on an annotation is hidden while its target is in the trash, or a recording hidden from the caller.
        """
        if self.superuser:
            return False
        target = self.targets.get(change.pk)
        if target is not None:
            return target in self.trashed_targets or (target[0] == self.content_type_id and target[1] in self.hidden)
        if change.content_type_id in self.trashable:
            row = self.trashable[change.content_type_id].get(str(change.object_id))
            if row is None:
                state = self._last_state(change.content_type_id, change.object_id)
                row = (state.get("author_id"), state.get("deleted_at"))
            author_id, deleted_at = row
            return bool(deleted_at) and author_id != getattr(self.user, "pk", None)
        if change.content_type_id != self.content_type_id:
            return False
        if change.object_id in self.hidden:
            return True
        if change.object_id in self.recordings:
            return False
        state = self._last_state(change.content_type_id, change.object_id)
        if state.get("author_id") == getattr(self.user, "pk", None):
            return False
        return state.get("status") == "failed" or bool(state.get("deleted_at"))

    def _last_state(self, content_type_id: int, object_id: str) -> dict:
        """The state a gone object's newest entry stored, empty when it has none, so every entry of an object purged from the trash is judged
        as trashed, not only the entries written after the trash."""
        cache = self.last_states
        key = (content_type_id, object_id)
        if key not in cache:
            last = (
                ObjectChangeLog.objects.filter(content_type_id=content_type_id, object_id=object_id)
                .order_by("-pk")
                .first()
            )
            cache[key] = _stored_state(last) if last is not None else {}
        return cache[key]

    def object_id(self, change) -> str:
        """The identifier *change*'s target is served by: a recording's hash for a non-superuser, else the key."""
        if self.superuser or change.content_type_id != self.content_type_id:
            return change.object_id
        recording = self.recordings.get(change.object_id)
        stored_name = getattr(recording, "stored_name", None)
        if not stored_name:
            stored_name = _stored_state(change).get("stored_name")
        return str(stored_name or "").split(".", 1)[0]

    def created_at(self, change) -> datetime:
        """When *change* was made, as the caller may see it: to the month on a recording that is not theirs."""
        if self.superuser or change.content_type_id != self.content_type_id or change.created_at is None:
            return change.created_at
        recording = self.recordings.get(change.object_id)
        author_id = getattr(recording, "author_id", None)
        if author_id is None:
            author_id = _stored_state(change).get("author_id")
        if author_id is not None and author_id == self.user.pk:
            return change.created_at
        return change.created_at.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _require_auth(request):
    """Return authenticated user or raise 401 for unauthenticated requests."""

    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        raise HttpError(401, "Authentication credentials were not provided")
    enforce_session_csrf(request)
    return user


@api.post("/rollback/bulk", response=BulkRollbackOut)
def rollback_bulk_endpoint(request, payload: BulkRollbackIn):
    """Roll back a list of change log entries atomically.

    All rollbacks succeed or none do — the entire operation runs inside a
    single database transaction.  A pre-flight pass validates existence and
    permission for every ID before any data is touched; the first failure
    aborts with the appropriate HTTP error.

    This is the intended recovery path after ``generate_epochs --clear
    --clear-labels``, where each deleted label and epoch has its own change
    log entry.  Retrieve the relevant IDs via ``GET /changes/?model=label``
    (or ``model=recordingepoch``) filtered by project and time, then pass
    them here.

    Rolling back a CREATE entry deletes the object; rolling back a DELETE
    entry recreates it.  Each rollback is itself logged as ACTION_ROLLBACK,
    so the bulk operation is fully undoable entry by entry.
    """
    user = _require_auth(request)

    if not payload.change_ids:
        return BulkRollbackOut(rolled_back=0, results=[])

    # ── Pre-flight: fetch all entries and check permissions ───────────────
    # Do this before touching any data so a single bad ID aborts cleanly.
    # Integrity is also verified up front: any tampered / corrupted row in
    # the batch aborts the whole bulk operation before the transaction opens.
    changes: dict[int, ObjectChangeLog] = {}
    for change_id in payload.change_ids:
        try:
            change = ObjectChangeLog.objects.select_related("content_type").get(pk=change_id)
        except ObjectChangeLog.DoesNotExist:
            raise HttpError(404, f"Change log entry {change_id} not found.")
        if _RecordingEntries(user, [change]).is_hidden(change):
            raise HttpError(404, f"Change log entry {change_id} not found.")
        # A parent this batch restores does not exist yet; references are checked after the last entry.
        if not can_rollback_change(user, change, check_references=False):
            raise HttpError(
                403,
                f"You do not have permission to rollback change log entry {change_id}.",
            )
        changes[change_id] = change

    # ── Execute all rollbacks in one transaction ──────────────────────────
    entries = _RecordingEntries(user, list(changes.values()))
    results: list[dict] = []
    try:
        with transaction.atomic():
            restored_rows = []
            for change_id in payload.change_ids:
                restored = rollback_change(user=user, change_id=change_id, check_references=False)
                restored_rows.append(restored)
                change = changes[change_id]
                # The target named as the listing names it: a recording by its hash for a non-superuser.
                results.append(
                    {
                        "change_id": change_id,
                        "model": restored._meta.label if restored is not None else change.content_type.model,
                        "object_id": entries.object_id(change),
                        "status": "rolled_back",
                    }
                )
            # Once, after the last entry: each restored row, as it stands now, names rows that exist.
            for restored in restored_rows:
                current = type(restored)._base_manager.filter(pk=restored.pk).first() if restored is not None else None
                refusal = dangling_reference_refusal(current)
                if refusal:
                    raise RollbackRefused(refusal)
    except ChangeHashMismatch as exc:
        # rollback_change emits the security event before raising; the
        # transaction has already been rolled back by exit. Surface a 409
        # so the caller sees "row integrity issue, can't apply this rollback".
        raise HttpError(409, str(exc))
    except IntegrityError as exc:
        raise HttpError(409, _ROLLBACK_CONFLICT) from exc
    except ValueError as exc:
        # Non-restorable entry in the batch (erased row, erasure
        # record, vanished model); the transaction rolled back on exit.
        raise HttpError(400, str(exc))

    log_activity(
        verb="activity.rollback.bulk",
        metadata={
            "change_ids": payload.change_ids,
            "rolled_back_count": len(results),
        },
    )

    return BulkRollbackOut(rolled_back=len(results), results=results)


@api.post("/rollback/{change_id}", response=RollbackOut)
def rollback_change_endpoint(request, change_id: int):
    """Rollback object state using a specific change log entry id.

    Rolling back a CREATE entry deletes the created object — this is a
    destructive action.  The deletion is itself logged as ACTION_ROLLBACK with
    the deleted state captured in ``before_state``, so it can be undone by
    rolling back that rollback entry.
    """
    user = _require_auth(request)

    # An entry on a recording hidden from the caller answers as a missing entry, before anything is decided on it.
    candidate = ObjectChangeLog.objects.filter(pk=change_id).first()
    if candidate is not None and _RecordingEntries(user, [candidate]).is_hidden(candidate):
        raise HttpError(404, "Change log entry not found")

    try:
        restored = rollback_change(user=user, change_id=change_id)
    except ObjectChangeLog.DoesNotExist:
        raise HttpError(404, "Change log entry not found")
    except PermissionError:
        raise HttpError(403, "You do not have permission to rollback this object state")
    except ChangeHashMismatch as exc:
        raise HttpError(409, str(exc))
    except IntegrityError as exc:
        raise HttpError(409, _ROLLBACK_CONFLICT) from exc
    except ValueError as exc:
        raise HttpError(400, str(exc))

    # ``change`` is needed both for the audit-row target and (in the
    # CREATE-rollback branch) to resolve the response identifiers, since
    # the underlying object was deleted by rollback_change.
    change = ObjectChangeLog.objects.select_related("content_type").get(pk=change_id)

    model_label = restored._meta.label if restored is not None else change.content_type.model
    target_object_id = _RecordingEntries(user, [change]).object_id(change)

    # target=change records the rolled-back ObjectChangeLog; the underlying
    # restored / deleted object is captured by the linked ObjectChangeLog
    # row produced by rollback_change itself, joinable via activity_id.
    log_activity(verb="activity.rollback", target=change)

    return {
        "model": model_label,
        "object_id": target_object_id,
        "change_id": change_id,
        "status": "rolled_back",
    }


@api.get("/changes/", response=ChangeLogPageOut)
def list_change_logs(
    request,
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = Query(None),
    action: str | None = Query(None),
    model: str | None = Query(None),
    activity_id: int | None = Query(None),
):
    """List the change logs the caller is allowed to rollback, newest first, a page at a time.

    A superuser is listed every entry. Any other caller is listed the entries ``can_rollback_change`` allows them,
    found by reading only the entries the rule could allow and deciding those in chunks, so a page costs what the
    caller holds and not the size of the log.

    Query parameters:
        limit: maximum number of entries in the page (1-200, default 50).
        cursor: the ``next_cursor`` of the page before; omit for the first page. A cursor is good for the caller
            it was issued to, and any other value answers 400.
        action: filter by change action — one of ``create``, ``modify``,
            ``delete``, ``rollback``. Case-insensitive; omit for no filter.
        model: filter by target model name as stored on ``ContentType.model``
            (e.g. ``recording``, ``label``, ``recordingepoch``). Case-insensitive;
            omit for no filter.
        activity_id: filter to entries belonging to a single ``Activity`` row.
            Useful for discovering the full set of rows produced by a cascade
            deletion, which all share the same parent ``Activity``.

    The response is ``{"items": [...], "next_cursor": ...}``; a null ``next_cursor`` is the last page.
    """

    user = _require_auth(request)

    queryset = ObjectChangeLog.objects.select_related("content_type", "performed_by", "activity")
    if action:
        normalized_action = action.strip().lower()
        if normalized_action not in {
            ObjectChangeLog.ACTION_CREATE,
            ObjectChangeLog.ACTION_MODIFY,
            ObjectChangeLog.ACTION_DELETE,
            ObjectChangeLog.ACTION_ROLLBACK,
        }:
            raise HttpError(
                400,
                "Invalid action filter. Use 'create', 'modify', 'delete', or 'rollback'.",
            )
        queryset = queryset.filter(action=normalized_action)

    if model:
        queryset = queryset.filter(content_type__model=model.strip().lower())

    if activity_id is not None:
        queryset = queryset.filter(activity_id=activity_id)

    try:
        queryset = resume_newest_first(queryset, scope=_CHANGES_CURSOR, user=user, cursor=cursor)
    except InvalidCursor as error:
        raise HttpError(400, "Invalid cursor.") from error

    if getattr(user, "is_superuser", False):
        rows = queryset[: limit + 1]
    else:
        # The entries on a recording hidden from the caller are left out with those the rule refuses.
        def allowed(chunk):
            chunk = list(chunk)
            entries = _RecordingEntries(user, chunk)
            return rollbackable_change_ids(user, chunk) - {change.pk for change in chunk if entries.is_hidden(change)}

        rows = iter_readable(iter_rollback_candidates(user, queryset), allowed)
    page, next_cursor = cut_page(rows, limit=limit, scope=_CHANGES_CURSOR, user=user)

    log_activity(
        verb="activity.changelog.list",
        metadata={
            "limit": limit,
            "continued": bool(cursor),
            "action_filter": action,
            "model_filter": model,
            "activity_id_filter": activity_id,
            "returned_count": len(page),
        },
    )

    entries = _RecordingEntries(user, page)
    items = [
        {
            "id": change.pk,
            "action": change.action,
            "model": change.content_type.model,
            "object_id": entries.object_id(change),
            "project": change.project,
            "performed_by": change.performed_by_id,
            "activity_id": change.activity_id,
            "after_hash": change.after_hash,
            "verified": verify_change_hash(change),
            "erased": change.erased_at is not None,
            "created_at": entries.created_at(change),
        }
        for change in page
    ]
    return {"items": items, "next_cursor": next_cursor}
