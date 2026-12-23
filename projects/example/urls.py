"""API endpoints for the *example* project.

This module is optional. When present, it is mounted at ``/project/api/v1/``
by the URL loader in ``epicurrents/urls.py``. Full path examples:

    GET  /project/api/v1/notes/{recording_hash}
    PUT  /project/api/v1/notes/{recording_hash}

De-identification
-----------------
A grant can carry ``apply_middleware``: its holder is promised a de-identified
view of the recording. A project endpoint that serves text or identifiers about
the recording's subject owes that holder the same, so resolve the caller's
terms with ``get_read_access_result`` rather than the boolean
``can_read_object``, and withhold what names the subject when the terms carry
``apply_middleware`` (``get_note`` below), as the platform withholds annotation
text (``annotations/redaction.py``). Serve no integer primary key, and a
timestamp to the month for anyone but the recording's author, as the
recordings API dates ``created_at``.

Structure
---------
Follow the same patterns used in core app APIs:

- One ``NinjaAPI`` instance per project (``urls_namespace`` must be unique).
- Input / output separated into ``*In`` / ``*Out`` schemas.
- Permission checks via ``epicurrents.permissions`` helpers.
- Write operations wrapped in ``transaction.atomic()`` when they touch more
  than one table.
- Audit trail: call ``activity.audit.log_activity(verb=..., target=...,
  metadata=...)`` after the endpoint resolves its work. Verb follows
  ``<project>.<resource>.<action>``; ``target`` is the model instance the
  endpoint operated on; ``metadata`` carries derived insights, filter
  parameters, or bulk identifiers that the linked ``ObjectChangeLog`` does
  NOT already capture. Delete endpoints call ``log_activity`` BEFORE the
  ``.delete()`` inside the atomic block so ``target.pk`` is preserved.
  See [.review/agents/audit-trail-completeness.md](../../.review/agents/audit-trail-completeness.md)
  for the full invariant.

Authentication
--------------
All endpoints below use Django Ninja's default session-cookie auth, which is
configured globally. To add token or API-key auth for project endpoints only,
pass an ``auth=`` argument to ``NinjaAPI`` or individual ``@api.*`` decorators.
"""

from datetime import UTC, datetime

from django.conf import settings
from django.db import transaction
from django.urls import path
from django.utils import timezone
from ninja import NinjaAPI, Schema
from ninja.errors import HttpError

from activity.audit import log_activity
from epicurrents.auth import enforce_session_csrf
from epicurrents.parsers import JSONParser
from epicurrents.permissions import can_read_object, can_write_object, get_read_access_result
from library.release import release_month_for
from projects.example.models import RecordingNote
from recordings.lookup import resolve_recording
from recordings.models import Recording

api = NinjaAPI(
    title="Example Project API",
    version="1",
    # Must be unique across all mounted NinjaAPI instances.
    urls_namespace="example-api-v1",
    # The interactive docs and the schema list every route and field to an anonymous caller, so a mount takes the
    # platform's settings, which are None in production; the system check epicurrents.E060 refuses one without them.
    docs_url=settings.API_DOCS_URL,
    openapi_url=settings.API_OPENAPI_URL,
    # Reads a body only when it declares itself JSON, which a form on another site cannot do unasked.
    parser=JSONParser(),
)


# ---------------------------------------------------------------------------
# Auth helpers — staff vs superuser tier guards.
#
# Use these at the top of any endpoint that requires elevated access:
#
#   _require_auth        any authenticated user (no specific tier).
#   _require_staff       staff-level access — admin dashboards, batch
#                        operations, anything that requires visibility
#                        across all users' data.
#   _require_superuser   destructive or irreversible actions (data
#                        deletion, irreversible bulk operations).
#
# Treat superuser as a strict subset of staff: anything a superuser can do,
# a staff user should also be able to do or see in read-only form. Do NOT
# invent project-specific role models (e.g. UserProfile.role == 'admin')
# for tiers that map cleanly onto staff vs. superuser — use the Django
# flags directly. Project-specific roles are only appropriate when the
# distinction cannot be expressed as staff vs. superuser (e.g. a per-session
# student identity that has nothing to do with admin access).
#
# Example use::
#
#     @api.get("/notes/", response=list[NoteOut])
#     def list_all_notes(request):
#         _require_staff(request)        # staff-only listing
#         return list(RecordingNote.objects.all())
# ---------------------------------------------------------------------------


def _require_auth(request):
    """Return the authenticated user or raise 401.

    ``enforce_session_csrf`` is the platform's single CSRF chokepoint: the
    Ninja mounts are csrf-exempt, so a session-authenticated write that does
    not pass through here is unprotected. Resolve the caller through this
    helper (never by reading ``request.user`` directly in an endpoint) and
    the chokepoint covers every unsafe method automatically.
    """
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        raise HttpError(401, "Authentication required.")
    enforce_session_csrf(request)
    return user


def _require_staff(request):
    """Return authenticated staff (or superuser) user or raise 403."""
    user = _require_auth(request)
    if not (user.is_staff or user.is_superuser):
        raise HttpError(403, "Staff access required.")
    return user


def _require_superuser(request):
    """Return authenticated superuser or raise 403."""
    user = _require_auth(request)
    if not user.is_superuser:
        raise HttpError(403, "Superuser access required.")
    return user


# ---------------------------------------------------------------------------
# Recording resolution
# ---------------------------------------------------------------------------


def _resolve_recording_or_404(recording_hash: str, user) -> Recording:
    """The recording *recording_hash* names, or 404 for a missing one and one hidden from *user*.

    The public ``hash`` every recording response serves is the 32-character prefix of ``Recording.stored_name``, not
    ``content_hash``, which is a content fingerprint the platform rewrites during de-identification. The platform's
    resolver (``recordings.lookup.resolve_recording``) finds it and applies the FAILED-hidden rule and the release
    gate, so a project route answers a hidden recording as the core recordings API does, writes included.
    """
    return resolve_recording(recording_hash, user, invalid_status=404)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class NoteOut(Schema):
    """Response schema for a RecordingNote.

    ``withheld`` says the caller reads the recording de-identified, so ``site_id``, ``notes`` and ``reviewed_at`` are
    left out. The reviewer is served as ``reviewed`` and ``reviewed_by_me``, never as a user key.
    """

    withheld: bool
    site_id: str
    notes: str
    reviewed: bool
    reviewed_by_me: bool
    reviewed_at: datetime | None
    created_at: datetime
    modified_at: datetime


class NoteIn(Schema):
    """Payload for creating or updating a RecordingNote.

    Every field is optional and an omitted one is left as it is. ``reviewed`` marks the note as reviewed by the
    caller, now, or clears the mark; the reviewer is never taken from the body, so nobody can record someone else.
    """

    site_id: str | None = None
    notes: str | None = None
    reviewed: bool | None = None


def _month(moment: datetime | None) -> datetime | None:
    """*moment* as the first of its month in UTC, the precision a non-author is served."""
    if moment is None:
        return None
    return moment.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _note_out(note: RecordingNote, user, *, withheld: bool) -> NoteOut:
    """*note* as *user* may see it: whole for the recording's author, without the subject's details if *withheld*.

    The author is never withheld from: their own row on the recording may carry ``apply_middleware``, and what the
    note says about their own recording is theirs.
    """
    exact = note.recording.author_id == user.pk or user.is_superuser
    withheld = withheld and note.recording.author_id != user.pk

    def visible(moment):
        if exact or moment is None:
            return moment
        # A released member of a release-gated dataset is dated by its release month for a reader, as the recordings
        # API dates it; the note's own month would say when the recording arrived.
        return release_month or _month(moment)

    release_month = None if exact else release_month_for(note.recording)
    return NoteOut(
        withheld=withheld,
        site_id="" if withheld else note.site_id,
        notes="" if withheld else note.notes,
        reviewed=note.reviewed_by_id is not None,
        reviewed_by_me=note.reviewed_by_id is not None and note.reviewed_by_id == user.pk,
        reviewed_at=None if withheld else visible(note.reviewed_at),
        created_at=visible(note.created_at),
        modified_at=visible(note.modified_at),
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@api.get(
    "/notes/{recording_hash}",
    response=NoteOut,
    summary="Get the project note for a recording.",
)
def get_note(request, recording_hash: str):
    """Return the project-specific note for *recording_hash*.

    Requires read access to the recording (same permission check as the core
    recordings API). Returns 404 if the recording does not exist, the caller
    does not have access, or no note has been created yet.

    The access check returns the caller's terms, not a boolean: a caller whose
    grant carries ``apply_middleware`` reads the recording de-identified, and
    the note's site identifier and free text name its subject, so they are
    withheld from that caller (``withheld`` in the response).
    """
    user = _require_auth(request)
    recording = _resolve_recording_or_404(recording_hash, user)

    access = get_read_access_result(user, recording)
    if not access.granted:
        raise HttpError(404, "Recording not found")

    try:
        note = recording.example_note
    except RecordingNote.DoesNotExist:
        raise HttpError(404, "No note exists for this recording.")

    log_activity(verb="example.note.read", target=note)
    return _note_out(note, user, withheld=bool(access.apply_middleware))


@api.put(
    "/notes/{recording_hash}",
    response=NoteOut,
    summary="Create or update the project note for a recording.",
)
def upsert_note(request, recording_hash: str, payload: NoteIn):
    """Create or replace the project note for *recording_hash*.

    Requires write access to the recording. The same endpoint creates the
    note and updates it; a field the payload leaves out keeps its value.

    A caller who may not write answers 403 if they may read the recording and
    404 if they may not, so the answer tells nobody that a recording exists
    who could not see it anyway.

    A writer whose grant carries ``apply_middleware`` cannot read ``site_id``
    or ``notes``, so a payload that sets either answers 403: the note is one row
    shared by every writer, and a blind overwrite would erase text its author
    wrote and the writer never saw. Such a writer may still set ``reviewed``.

    ``notes`` length is validated against ``EXAMPLE_NOTE_MAX_LENGTH`` (set in
    ``projects/example/settings.py``).
    """
    user = _require_auth(request)
    recording = _resolve_recording_or_404(recording_hash, user)

    if not can_write_object(user, recording):
        if can_read_object(user, recording):
            raise HttpError(403, "You do not have write access to this recording.")
        raise HttpError(404, "Recording not found")

    # A writer reads the recording too, on the terms their grant carries.
    access = get_read_access_result(user, recording)
    withheld = bool(access.apply_middleware) and recording.author_id != user.pk
    if withheld and (payload.site_id is not None or payload.notes is not None):
        raise HttpError(403, "Your access to this recording is de-identified; site_id and notes cannot be changed.")

    # Validate note length using the project-specific setting.
    max_length = getattr(settings, "EXAMPLE_NOTE_MAX_LENGTH", 2000)
    if payload.notes is not None and len(payload.notes) > max_length:
        raise HttpError(
            400,
            f"notes exceeds the maximum allowed length of {max_length} characters.",
        )

    with transaction.atomic():
        note, created = RecordingNote.objects.select_for_update().get_or_create(recording=recording)
        if payload.site_id is not None:
            note.site_id = payload.site_id
        if payload.notes is not None:
            note.notes = payload.notes
        if payload.reviewed is True:
            note.reviewed_by = user
            note.reviewed_at = timezone.now()
        elif payload.reviewed is False:
            note.reviewed_by = None
            note.reviewed_at = None
        note.save()
        log_activity(
            verb="example.note.update",
            target=note,
            metadata={"created": created},
        )

    return _note_out(note, user, withheld=bool(access.apply_middleware))


# The platform mounts the active project with ``include("projects.<name>.urls")``
# at ``/project/api/v1/``, so this module must expose ``urlpatterns``. Wrapping
# the NinjaAPI router this way is the convention every project follows.
urlpatterns = [path("", api.urls)]
