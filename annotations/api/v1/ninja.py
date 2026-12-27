"""Annotations API — CRUD endpoints for all annotation types and codes.

Endpoints (mounted at ``/annotations/api/v1/``)
------------------------------------------------
GET/POST      /annotations/           List or create Annotation (bundle) objects.
GET           /annotations/mine       Caller's annotations across all targets.
PATCH/DELETE  /annotations/{hash}     Update or delete a specific annotation.

GET/POST      /events/                List or create Event objects.
GET           /events/mine            Caller's events across all targets.
PATCH/DELETE  /events/{hash}          Update or delete a specific event.

GET/POST      /interruptions/         List or create Interruption objects.
GET           /interruptions/mine     Caller's interruptions across all targets.
PATCH/DELETE  /interruptions/{hash}   Update or delete a specific interruption.

GET/POST      /labels/                List or create Label objects.
GET           /labels/mine            Caller's labels across all targets.
PATCH/DELETE  /labels/{hash}          Update or delete a specific label.

POST          /codes/                 Attach a Code to an Event, Interruption, or Label.
                                      The three also take their codes inline, keyed by standard.
PATCH/DELETE  /codes/{id}             Update or delete a specific code.

GET           /export                 Bulk export of events / labels as JSON or CSV.
GET           /export/types           Annotation types this deployment can export.
GET           /export/annotators      Annotator roster (id-to-identity mapping), on the export tier.

GET           /vocabularies           Registered coding standards with label and version.
GET           /recordings/{hash}/codes/  The distinct codes on a recording's annotations, counted.
GET           /recordings/{hash}/annotation-sets/  The raters' readings imported onto a recording.
GET           /content-types          List available content types (for target lookup).
GET           /health                 Health check.

All write operations require auth and write access to the annotation's target object.
List operations require auth and read access to the target object; the annotation sets of a recording are also
served to a share token that reads it.
"""

import json

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import CharField
from django.db.models.functions import Cast
from django.http import HttpResponse
from django.utils import timezone
from django.utils.http import content_disposition_header
from ninja import NinjaAPI, Query, Router, Schema
from ninja.errors import HttpError

from activity.audit import log_activity
from annotations import export as annotation_export
from annotations.annotation_sets import ANNOTATION_SET_STANDARD, ANNOTATION_SETS
from annotations.codes import replace_codes
from annotations.models import Annotation, Code, Event, Interruption, Label
from annotations.redaction import textless_code_value, withheld_row_ids
from annotations.vocabularies import registered_vocabularies, validate_code
from epicurrents.auth import enforce_session_csrf
from epicurrents.cursors import InvalidCursor, cut_page, resume_newest_first
from epicurrents.parsers import JSONParser
from epicurrents.permissions import (
    can_annotate_object,
    can_modify_object,
    get_read_access_result,
)
from epicurrents.security_log import get_client_ip, log_security_event

api = NinjaAPI(
    title="Annotations API",
    version="1",
    urls_namespace="annotations-api-v1",
    docs_url=settings.API_DOCS_URL,
    openapi_url=settings.API_OPENAPI_URL,
    parser=JSONParser(),
)

annotations_router = Router()
events_router = Router()
interruptions_router = Router()
labels_router = Router()
codes_router = Router()
export_router = Router()

# ── Shared helpers ──────────────────────────────────────────────────────────


def _require_auth(request):
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        raise HttpError(401, "Authentication credentials were not provided")
    enforce_session_csrf(request)
    return user


def _resolve_by_hash(model, object_hash: str, user, *, prefetch=()):
    """Resolve a CRUD-by-hash lookup deterministically for the caller.

    ``object_hash`` is unique only per (target, concrete model), so the same
    hash can legitimately exist on several rows authored by different users.
    Preferring the caller's own row keeps another author from pre-claiming a
    hash value on their own target and capturing this caller's PATCH/DELETE
    resolution — a lockout, not a write; ``can_modify_object`` still gates
    the mutation either way. A row whose target is hidden from the caller is
    out of reach, as on the listings, and is left out before one is chosen, so
    it cannot stand in for a reachable row with the same hash.
    """
    qs = _exclude_hidden_targets(model.objects.filter(object_hash=object_hash), user)
    if prefetch:
        qs = qs.prefetch_related(*prefetch)
    return qs.filter(author=user).first() or qs.first()


def _target_hidden(row, user) -> bool:
    """Whether *row*'s target is hidden from *user*; see :func:`_exclude_hidden_targets`."""
    return not _exclude_hidden_targets(type(row)._base_manager.filter(pk=row.pk), user).exists()


def _exclude_hidden_targets(queryset, user):
    """*queryset* without the rows whose target is in the trash or hidden from *user*, decided in the query so a page
    keeps its size.

    A model takes part in the trash rule when it has a ``deleted_at`` field; its trashed rows are read through the base
    manager, which sees every row whatever a default manager hides. A recording target is also left out when
    ``recordings.lookup.recording_hidden_from`` would answer it 404: FAILED and not the caller's, or an unreleased
    gated member the caller does not manage, and a media target when it is such a member itself. The ``/mine``
    listings named such a recording's hash beside the caller's own annotation on it (rm-05), where the export left the
    row out.
    """
    from library.release import hidden_member_ids
    from media.models import MediaFile
    from recordings.models import Recording

    for content_type_id in queryset.order_by().values_list("target_content_type", flat=True).distinct():
        content_type = ContentType.objects.get_for_id(content_type_id)
        model = content_type.model_class()
        if model is None:
            continue
        if "deleted_at" in {field.name for field in model._meta.get_fields()}:
            trashed = (
                model._base_manager.filter(deleted_at__isnull=False)
                .annotate(target_key=Cast("pk", CharField()))
                .values("target_key")
            )
            queryset = queryset.exclude(target_content_type_id=content_type_id, target_object_id__in=trashed)
        if model not in (Recording, MediaFile):
            continue
        if model is Recording and not getattr(user, "is_superuser", False):
            failed = (
                Recording._base_manager.filter(status=Recording.Status.FAILED)
                .exclude(author_id=getattr(user, "pk", None))
                .annotate(target_key=Cast("pk", CharField()))
                .values("target_key")
            )
            queryset = queryset.exclude(target_content_type_id=content_type_id, target_object_id__in=failed)
        target_ids = set(
            queryset.filter(target_content_type_id=content_type_id).values_list("target_object_id", flat=True)
        )
        gated = hidden_member_ids(user, content_type, target_ids)
        if gated:
            queryset = queryset.exclude(target_content_type_id=content_type_id, target_object_id__in=gated)
    return queryset


#: The length of an opaque hash identifier: a recording's ``stored_name`` prefix, or an ``object_hash``.
_HASH_LENGTH = 32


def _find_target(model_class, object_id: str):
    """The object *object_id* names, or ``None``: a target by the identifier its own API serves, and only a model
    that has none by primary key.

    A recording is found as the recordings API finds it (``recordings.lookup.find_recording``), a media file or DICOM
    study by its ``content_hash``, any other model with an ``object_hash`` by that. Never by primary key where a hash
    exists: keys are sequential, so a 403 on one and a 404 on the next counted the deployment's recordings and gave
    their order (2c-07).
    """
    label = model_class._meta.label_lower
    if label == "recordings.recording":
        from recordings.lookup import find_recording

        return find_recording(object_id)
    candidate = (object_id or "").strip()
    if label in _CONTENT_HASH_NAMED:
        # Matched as the type's own API matches it: a media hash is stored upper-case, a DICOM study's as written.
        value = candidate.upper() if label == "media.mediafile" else candidate
        if not value or not value.isalnum():
            return None
        return model_class.objects.filter(content_hash=value).first()
    if _has_object_hash(model_class):
        if len(candidate) != _HASH_LENGTH or not candidate.isalnum():
            return None
        return model_class.objects.filter(object_hash=candidate.upper()).first()
    return _find_by_key(model_class, candidate)


def _has_object_hash(model_class) -> bool:
    return any(field.name == "object_hash" for field in model_class._meta.get_fields())


def _find_by_key(model_class, key: str):
    """The row of *model_class* with primary key *key*, or ``None``, also for text its key cannot hold."""
    try:
        return model_class.objects.filter(pk=(key or "").strip()).first()
    except (ValueError, TypeError, ValidationError):
        return None


def _named_by_key(model_class) -> bool:
    """Whether :func:`_find_target` finds a *model_class* by its primary key, for want of a hash to name it by."""
    return model_class._meta.label_lower not in {"recordings.recording", *_CONTENT_HASH_NAMED} and not _has_object_hash(
        model_class
    )


def _resolve_target_or_404(content_type_id: int, object_id: str, user):
    """The content type and the object an annotation is attached to; see :func:`_find_target` for *object_id*.

    Callers store and filter by ``str(target.pk)``, never by *object_id*, so a row is keyed the same way whichever
    form named its target. A recording *user* may not see — trashed, FAILED and not theirs, or a release-gated
    member hidden from them — answers 404 like one that does not exist, as on the recordings API: the permission
    check would answer 403, which confirms the recording exists to whoever holds its hash. A media file that is such
    a member does too. Any other soft-deleted target, a trashed media file or study, answers 404 to everyone as well,
    as its own API does. A target named by primary key answers 404 to a caller who may not annotate it: keys are
    sequential, so a 403 would count the model's rows.
    """
    content_type = ContentType.objects.filter(id=content_type_id).first()
    if content_type is None:
        raise HttpError(404, "Target content type not found")

    model_class = content_type.model_class()
    if model_class is None:
        raise HttpError(404, "Target model is not available")

    target = _find_target(model_class, object_id)
    if target is None or getattr(target, "deleted_at", None) is not None or _hidden_from(target, user):
        raise HttpError(404, "Target object not found")
    if _named_by_key(model_class) and not can_annotate_object(user=user, obj=target):
        raise HttpError(404, "Target object not found")

    return content_type, target


def _hidden_from(target, user) -> bool:
    """Whether *target* is a recording or a media file that its own API answers 404 for to *user*."""
    from library.release import member_hidden_from_reader
    from media.models import MediaFile
    from recordings.models import Recording

    if isinstance(target, MediaFile):
        return member_hidden_from_reader(user, target)
    if not isinstance(target, Recording):
        return False
    if target.deleted_at is not None:
        return True
    from recordings.lookup import recording_hidden_from

    return recording_hidden_from(target, user, None)


def _newest_page(queryset, user, limit: int, cursor: str | None, *, listing: str) -> tuple[list, str | None]:
    """The page of *queryset* after *cursor*, newest first, and the cursor for the page after it.

    *listing* names what is listed, a target's rows or the caller's own, and a cursor not issued to *user* for that
    listing of this annotation type answers 400: a position carried from one target to another would say which of
    the second's rows are older than a row of the first. The cursor is opaque because a row's position is its
    creation time and primary key, and an annotation response serves neither; see
    [epicurrents/cursors.py](../../../epicurrents/cursors.py).
    """
    scope = f"annotations.{queryset.model._meta.model_name}:{listing}"
    try:
        rows = resume_newest_first(queryset, scope=scope, user=user, cursor=cursor)
    except InvalidCursor as error:
        raise HttpError(400, "Invalid cursor.") from error
    return cut_page(rows[: limit + 1], limit=limit, scope=scope, user=user)


def _list_for_target(
    request,
    model_class,
    content_type_id: int,
    object_id: str,
    author_id,
    limit: int,
    cursor: str | None,
):
    """Return ``(rows, next_cursor, target, terms)`` for the requested parent and annotation type.

    The caller uses ``target`` to populate ``log_activity(target=...)`` since
    the parent — not the annotation list — is the audit-trail subject, and
    ``terms`` to decide whose annotation text it may serialise: a grant carrying
    ``apply_middleware`` de-identifies the recording's bytes, and these rows hold
    the same text. See [annotations/redaction.py](../../redaction.py).
    """
    user = _require_auth(request)
    content_type, target = _resolve_target_or_404(content_type_id, object_id, user)

    terms = get_read_access_result(user=user, obj=target)
    if not terms.granted:
        raise HttpError(403, "You do not have permission to view this object")

    queryset = model_class.objects.filter(
        target_content_type=content_type,
        target_object_id=str(target.pk),
    )
    if author_id is not None:
        queryset = queryset.filter(author_id=author_id)

    if hasattr(model_class, "codes"):
        queryset = queryset.prefetch_related("codes")

    rows, next_cursor = _newest_page(queryset, user, limit, cursor, listing=f"target:{content_type.pk}:{target.pk}")
    return rows, next_cursor, target, terms


def _require_codeable(parent, user, *, missing: str, refused: str) -> None:
    """Refuse *user* a change to the codes of the annotation *parent*, 404 with *missing* or 403 with *refused*.

    A code and its parent are named by primary key, which is sequential, so 403 is only for a caller who may read the
    annotation's target and so already sees the annotation. Anyone else gets the 404 of a key that names nothing, and
    so does everyone while the target is hidden from them, superusers and the annotation's author included.
    """
    if parent is None or _target_hidden(parent, user):
        raise HttpError(404, missing)
    if can_modify_object(user=user, obj=parent):
        return
    target = parent.target_object
    if target is not None and get_read_access_result(user=user, obj=target).granted:
        raise HttpError(403, refused)
    raise HttpError(404, missing)


def _resolve_codeable_parent_or_400(content_type_id: int, object_id: str, user):
    """The annotation *user* may add codes to; an unusable content type is a 400, see :func:`_require_codeable`."""
    content_type = ContentType.objects.filter(id=content_type_id).first()
    if content_type is None:
        raise HttpError(400, "Invalid content type")

    model_class = content_type.model_class()
    if model_class not in (Event, Interruption, Label):
        raise HttpError(400, "Codes can only be attached to Event, Interruption, or Label")

    parent = _find_by_key(model_class, object_id)
    _require_codeable(
        parent,
        user,
        missing="Parent annotation not found",
        refused="You do not have permission to add codes to this annotation",
    )
    return parent


#: ``Code.standard`` is a ``CharField`` of this length; a longer key would reach the database as a 500.
_STANDARD_MAX_LENGTH = Code._meta.get_field("standard").max_length


def _require_storable_standard(standard: str) -> None:
    """Answer 422 to a code's *standard* that is empty or that its column cannot hold."""
    if not standard or len(standard) > _STANDARD_MAX_LENGTH:
        raise HttpError(422, f"a code's standard is 1 to {_STANDARD_MAX_LENGTH} characters")


def _full_clean(instance) -> None:
    """Validate *instance* against its model, answering 422 with the model's messages rather than raising a 500."""
    try:
        instance.full_clean()
    except ValidationError as exc:
        detail = "; ".join(f"{field}: {' '.join(messages)}" for field, messages in exc.message_dict.items())
        raise HttpError(422, detail) from exc


def _inline_codes(codes: dict | None, *, patch: dict | None = None) -> dict | None:
    """Validate the inline ``codes`` of a write before anything is written, answering 422 on the first refusal.

    Returns the codes to write, or ``None`` when the write leaves them alone. On a patch the key is taken out of
    *patch*, so the remaining fields can be set on the row; an explicit ``null`` there is refused, since ``{}`` is
    how a patch clears the set.
    """
    if patch is not None:
        if "codes" not in patch:
            return None
        patch.pop("codes")
        if codes is None:
            raise HttpError(422, "codes cannot be null; send {} to remove every code")
    if codes is None:
        return None
    for standard, code in codes.items():
        _require_storable_standard(standard)
        try:
            # The vocabulary's canonical spelling is what gets written.
            code.value = validate_code(standard, code.value, code.meta)
        except ValueError as exc:
            raise HttpError(422, f"{standard}: {exc}") from exc
    return codes


def _replace_codes(parent, codes: dict) -> None:
    """Write validated inline *codes* to *parent* through ``annotations.codes.replace_codes``."""
    replace_codes(parent, {standard: (code.value, code.meta) for standard, code in codes.items()})


# ── Serialisers ─────────────────────────────────────────────────────────────


def _serialize_code(code: Code) -> dict:
    """Serialise one classification code as stored.

    ``id`` is what the code endpoints take; the parent is the row the code is served
    under, so its primary key is not repeated here.
    """
    return {"id": code.pk, "standard": code.standard, "value": code.value, "meta": code.meta}


def _serialize_codes(row, *, withhold_text: bool) -> list[dict]:
    """Serialise the codes of one annotation row, only their checked part when *withhold_text*.

    A withheld row keeps the codes whose value is a term of a confined vocabulary, without
    their ``meta``. Any other code is left out: its standard and value are what someone typed.
    """
    codes = row.codes.all()
    if not withhold_text:
        return [_serialize_code(code) for code in codes]
    checked = ((code, textless_code_value(code.standard, code.value, code.meta)) for code in codes)
    return [{**_serialize_code(code), "value": value, "meta": None} for code, value in checked if value is not None]


#: The target types whose API addresses them by ``content_hash``.
_CONTENT_HASH_NAMED = frozenset({"media.mediafile", "dicom.dicomstudy"})


def _target_ref(obj, target=None) -> dict:
    """The row's target as ``target_type`` (``"app.model"``) and ``target_hash``, never its primary key.

    A target is named as its own API addresses it: a recording by its hash, the ``stored_name`` prefix the recordings
    API resolves; a media file or a DICOM study by its ``content_hash``; another model by its ``object_hash``. A target
    with none of these has no public name and serves ``null``. A media file's ``stored_name`` is its random on-disk
    name, which no route resolves, so it is never served (2c-11). Pass *target* where the caller has resolved it;
    a listing across targets prefetches ``target_object`` instead.
    """
    if target is None:
        target = obj.target_object
    content_type = obj.target_content_type
    ref = {"target_type": f"{content_type.app_label}.{content_type.model}", "target_hash": None}
    if target is None:
        return ref
    label = f"{content_type.app_label}.{content_type.model}"
    if label == "recordings.recording":
        candidates = ((getattr(target, "stored_name", None) or "").split(".", 1)[0],)
    elif label in _CONTENT_HASH_NAMED:
        candidates = (getattr(target, "content_hash", None),)
    else:
        # An annotation's own content_hash is a digest of its text (6b-01) and is never served.
        candidates = (getattr(target, "object_hash", None),)
    ref["target_hash"] = next((value for value in candidates if isinstance(value, str) and value), None)
    return ref


def _serialize_base(obj, *, withhold: bool, target=None) -> dict:
    """The fields every annotation type serves: author, target, ``object_hash`` and ``content_hash``.

    ``content_hash`` digests the row's text and code ``meta``, so it is null wherever those are withheld (*withhold*,
    keyword-only and undefaulted like the serialisers' own flags): even keyed, a digest of withheld text tells the
    reader when two rows' hidden text is equal.
    """
    return {
        "author_id": obj.author_id,
        **_target_ref(obj, target),
        "object_hash": obj.object_hash,
        "content_hash": None if withhold else obj.content_hash,
    }


def _serialize_annotation(annotation: Annotation, *, withhold_text: bool, target=None) -> dict:
    """Serialise one annotation bundle, without its content when *withhold_text*.

    ``withhold_text`` is keyword-only and has no default, so a new call site cannot
    serialise annotation text without deciding whether this caller may read it.
    :func:`annotations.redaction.withheld_row_ids` is what answers that.
    """
    base = _serialize_base(annotation, withhold=withhold_text, target=target)
    if withhold_text:
        return {**base, "value": None, "text_withheld": True}
    content = annotation.content
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (json.JSONDecodeError, ValueError):
            return {**base, "value": "Invalid annotation content"}
    if isinstance(content, dict):
        return {**base, **content}
    return {**base, "value": content}


def _serialize_event(event: Event, *, withhold_text: bool, target=None) -> dict:
    """Serialise one event, without its name and value when *withhold_text*.

    Timing and codes stay: they carry no free text from the source file. See
    :func:`_serialize_annotation` on why the flag is keyword-only and undefaulted.
    """
    return {
        **_serialize_base(event, withhold=withhold_text, target=target),
        "name": "" if withhold_text else event.name,
        "timestamp": event.timestamp,
        "duration": event.duration,
        "value": None if withhold_text else event.value,
        "codes": _serialize_codes(event, withhold_text=withhold_text),
        "text_withheld": withhold_text,
    }


def _serialize_interruption(interruption: Interruption, *, withhold_codes: bool = False, target=None) -> dict:
    """Serialise one interruption, with only the checked part of its codes when *withhold_codes*.

    An interruption carries no text of its own — a start and a duration — so nothing
    here follows the annotation-text rule except what its codes may carry.
    """
    return {
        **_serialize_base(interruption, withhold=withhold_codes, target=target),
        "timestamp": interruption.timestamp,
        "duration": interruption.duration,
        "codes": _serialize_codes(interruption, withhold_text=withhold_codes),
    }


def _serialize_label(label: Label, *, withhold_text: bool, target=None) -> dict:
    """Serialise one label, without its name and value when *withhold_text*.

    See :func:`_serialize_annotation` on why the flag is keyword-only and undefaulted.
    """
    return {
        **_serialize_base(label, withhold=withhold_text, target=target),
        "name": "" if withhold_text else label.name,
        "value": None if withhold_text else label.value,
        "codes": _serialize_codes(label, withhold_text=withhold_text),
        "text_withheld": withhold_text,
    }


# ── Schemas ─────────────────────────────────────────────────────────────────


class ContentTypeOut(Schema):
    id: int
    app_label: str
    model: str
    natural_key: str


class AnnotationIn(Schema):
    target_content_type_id: int
    target_object_id: str
    object_hash: str
    content: dict | list | str | int | float
    # Identifies the person making the annotation when accessed via a share
    # token.  Ignored for authenticated sessions (attribution uses the session
    # user instead).  Required — and enforced — when share_token auth is used.
    annotator: str | None = None


class AnnotationPatch(Schema):
    object_hash: str | None = None
    content: dict | list | str | int | float | None = None


class CodeValueIn(Schema):
    """One inline code, keyed by its standard in the ``codes`` of an event, interruption or label write."""

    value: str
    meta: dict | list | str | int | float | None = None  # mirrors Code.meta, a JSONField


class EventIn(Schema):
    target_content_type_id: int
    target_object_id: str
    object_hash: str
    name: str
    timestamp: float
    duration: float | None = None
    value: dict | list | str | int | float | None = None
    annotator: str | None = None  # see AnnotationIn.annotator
    codes: dict[str, CodeValueIn] | None = None


class EventPatch(Schema):
    object_hash: str | None = None
    name: str | None = None
    timestamp: float | None = None
    duration: float | None = None
    value: dict | list | str | int | float | None = None
    codes: dict[str, CodeValueIn] | None = None  # replaces the set; {} clears it, absent leaves it


class InterruptionIn(Schema):
    target_content_type_id: int
    target_object_id: str
    object_hash: str
    timestamp: float
    duration: float
    annotator: str | None = None  # see AnnotationIn.annotator
    codes: dict[str, CodeValueIn] | None = None


class InterruptionPatch(Schema):
    object_hash: str | None = None
    timestamp: float | None = None
    duration: float | None = None
    codes: dict[str, CodeValueIn] | None = None  # see EventPatch.codes


class LabelIn(Schema):
    target_content_type_id: int
    target_object_id: str
    object_hash: str
    name: str
    value: dict | list | str | int | float | None = None
    annotator: str | None = None  # see AnnotationIn.annotator
    codes: dict[str, CodeValueIn] | None = None


class LabelPatch(Schema):
    object_hash: str | None = None
    name: str | None = None
    value: dict | list | str | int | float | None = None
    codes: dict[str, CodeValueIn] | None = None  # see EventPatch.codes


class CodeIn(Schema):
    content_type_id: int
    object_id: str
    standard: str
    value: str
    meta: dict | list | str | int | float | None = None  # mirrors Code.meta, a JSONField


class VocabularyOut(Schema):
    standard: str
    label: str
    version: str
    closed: bool
    confined: bool


class CodeCountOut(Schema):
    value: str
    name: str | None  # the vocabulary's display name for the value, where it gives one
    count: int


class CodeSummaryOut(Schema):
    standard: str
    label: str | None  # null for a standard no vocabulary is registered for
    count: int
    codes: list[CodeCountOut]


class AnnotationSetEventOut(Schema):
    """One event of a set: its time and codes only, which the annotation-text rule serves to every reader."""

    timestamp: float
    duration: float | None
    codes: dict[str, str]  # value by standard, without the set's own code


class AnnotationSetOut(Schema):
    """One rater's reading of a recording; ``events`` is empty for a rater who marked nothing."""

    set: str
    name: str
    events: list[AnnotationSetEventOut]


class CodePatch(Schema):
    standard: str | None = None
    value: str | None = None
    meta: dict | list | str | int | float | None = None  # explicit null clears; absent leaves unchanged


# ── Top-level endpoints ──────────────────────────────────────────────────────


@api.get("/health")
def healthcheck(request):
    return {"status": "ok"}


@api.get("/vocabularies", auth=None, response=list[VocabularyOut])
def list_vocabularies(request):
    """List the coding standards this deployment validates, so a client offers an editor only for a registered one.

    The list describes the deployment's configuration, not anyone's data, so every authenticated caller may read
    it. ``closed`` says the standard accepts only enumerated terms and never a value a writer fills in; ``confined``
    says every part of a value comes from a domain the standard declares, numbers included, and never typed text.
    """
    _require_auth(request)
    vocabularies = registered_vocabularies()
    log_activity(verb="annotations.vocabulary.list", metadata={"vocabulary_count": len(vocabularies)})
    return [
        VocabularyOut(standard=v.standard, label=v.label, version=v.version, closed=v.closed, confined=v.confined)
        for v in vocabularies
    ]


def _code_pairs_without_text(codes, rows, *, caller, terms) -> list[tuple[str, str]]:
    """The ``(standard, value)`` of each of *codes* that the listings of *rows* serve a de-identified *caller*.

    *codes* hang off *rows*, all of one model. Only the rows of a code that is not a checked term are loaded, since
    any other code is served whoever wrote its row.
    """
    pairs, typed = [], []
    for code in codes.only("object_id", "standard", "value", "meta"):
        value = textless_code_value(code.standard, code.value, code.meta)
        if value is None:
            typed.append(code)
        else:
            pairs.append((code.standard, value))
    withheld = withheld_row_ids(rows.filter(pk__in={code.object_id for code in typed}), caller=caller, terms=terms)
    withheld = {str(pk) for pk in withheld}
    pairs.extend((code.standard, code.value) for code in typed if code.object_id not in withheld)
    return pairs


@api.get("/recordings/{recording_hash}/codes/", auth=None, response=list[CodeSummaryOut])
def summarise_recording_codes(request, recording_hash: str):
    """The distinct ``(standard, value)`` pairs across the events, interruptions and labels on a recording, each with
    the number of rows that carry it, grouped by standard.

    Counts rows attached to the recording itself, by every author, as the listings serve them; rows on an object
    derived from the recording, such as an epoch, are not counted. A code's ``meta`` is never returned. A caller
    under a de-identifying grant gets the codes the listings serve them: one whose standard or value may be typed
    text, on a row they did not write, is neither named nor counted. The recording is named by
    its hash only. One the caller may not see answers 404 like one that does not exist, and one they lack a grant on
    403, as on the listings. Standards are in identifier order, and values by count and then by value.
    """
    from collections import Counter

    from django.db.models import Count

    from recordings.lookup import resolve_recording
    from recordings.models import Recording

    user = _require_auth(request)
    recording = resolve_recording(recording_hash, user, invalid_status=404)
    terms = get_read_access_result(user=user, obj=recording)
    if not terms.granted:
        raise HttpError(403, "You do not have permission to view this object")

    recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
    counts: Counter = Counter()
    for model in (Event, Interruption, Label):
        rows = model.objects.filter(target_content_type=recording_ct, target_object_id=str(recording.pk))
        codes = Code.objects.filter(
            content_type=ContentType.objects.get_for_model(model),
            object_id__in=rows.values_list(Cast("pk", CharField()), flat=True),
        )
        if terms.apply_middleware:
            counts.update(_code_pairs_without_text(codes, rows, caller=user, terms=terms))
            continue
        for row in codes.values("standard", "value").annotate(n=Count("pk")):
            counts[(row["standard"], row["value"])] += row["n"]

    vocabularies = {v.standard: v for v in registered_vocabularies()}
    by_standard: dict[str, list[tuple[str, int]]] = {}
    for (standard, value), count in counts.items():
        by_standard.setdefault(standard, []).append((value, count))
    summary = []
    for standard in sorted(by_standard):
        vocabulary = vocabularies.get(standard)
        term_name = vocabulary.term_name if vocabulary is not None else None
        values = sorted(by_standard[standard], key=lambda pair: (-pair[1], pair[0]))
        summary.append(
            {
                "standard": standard,
                "label": vocabulary.label if vocabulary is not None else None,
                "count": sum(count for _, count in values),
                "codes": [
                    {"value": value, "name": term_name(value) if term_name else None, "count": count}
                    for value, count in values
                ],
            }
        )
    log_activity(
        verb="annotations.code.list",
        target=recording,
        metadata={"standard_count": len(summary), "code_count": len(counts)},
    )
    return summary


@api.get("/recordings/{recording_hash}/annotation-sets/", auth=None, response=list[AnnotationSetOut])
def list_recording_annotation_sets(request, recording_hash: str, share_token: str | None = None):
    """The annotation sets on a recording, in the order of their codes, each with its events in time order.

    A set is served only from rows the system user wrote, which is how ``library.annotation_set_import`` writes them:
    anyone who may annotate the recording can put the same code on a row of their own, and it would otherwise read as
    the rater's. The response carries times and codes and no row's name, value or code ``meta``, so it is the same
    under every grant. A code is served only where a registered confined vocabulary accepts its value now, as on a
    row withheld from a de-identified reader: the import checks the codes it writes, and a row written another way was
    never checked. The set's display name is the vocabulary's.
    """
    from library.release import system_user_id
    from recordings.lookup import resolve_recording

    user = getattr(request, "user", None)
    if not (user and getattr(user, "is_authenticated", False)):
        user = None
        if not (share_token or "").strip():
            raise HttpError(401, "Authentication credentials were not provided")
    recording = resolve_recording(recording_hash, user, share_token=share_token, invalid_status=404)
    # The author reads their recording without a grant, as when they download it to view.
    is_author = user is not None and recording.author_id == user.pk
    if not is_author and not get_read_access_result(user=user, obj=recording, share_token=share_token).granted:
        raise HttpError(403, "You do not have permission to view this object")

    author_id = system_user_id()
    target = {
        "author_id": author_id,
        "target_content_type": ContentType.objects.get_for_model(recording, for_concrete_model=False),
        "target_object_id": str(recording.pk),
        "codes__standard": ANNOTATION_SET_STANDARD,
    }

    def coded(model, *order_by):
        """The system user's rows of *model* that carry a set's code, each with the set and its other codes."""
        if author_id is None:
            return
        for row in model.objects.filter(**target).order_by(*order_by).prefetch_related("codes"):
            codes = {
                code.standard: value
                for code in row.codes.all()
                if (value := textless_code_value(code.standard, code.value, code.meta)) is not None
            }
            set_code = codes.pop(ANNOTATION_SET_STANDARD, None)
            if set_code in ANNOTATION_SETS:
                yield row, set_code, codes

    events_by_set: dict[str, list[dict]] = {set_code: [] for _, set_code, _ in coded(Label, "pk")}
    for row, set_code, codes in coded(Event, "timestamp", "pk"):
        # The label declares the set, so an event of a set without one belongs to no reading.
        if set_code in events_by_set:
            events_by_set[set_code].append({"timestamp": row.timestamp, "duration": row.duration, "codes": codes})
    log_activity(
        verb="annotations.annotation_set.list",
        target=recording,
        metadata={
            "set_count": len(events_by_set),
            "event_count": sum(len(events) for events in events_by_set.values()),
            "share_token_used": bool((share_token or "").strip()),
        },
    )
    return [
        {"set": set_code, "name": ANNOTATION_SETS[set_code], "events": events_by_set[set_code]}
        for set_code in sorted(events_by_set)
    ]


@api.get("/content-types", response=list[ContentTypeOut])
def list_content_types(
    request,
    app_label: str | None = None,
    model: str | None = None,
    limit: int = Query(500, ge=1, le=1000),
):
    _require_auth(request)
    queryset = ContentType.objects.all().order_by("app_label", "model")

    if app_label:
        queryset = queryset.filter(app_label=app_label.strip().lower())
    if model:
        queryset = queryset.filter(model=model.strip().lower())

    rows = list(queryset[:limit])
    return [
        {
            "id": row.id,
            "app_label": row.app_label,
            "model": row.model,
            "natural_key": f"{row.app_label}.{row.model}",
        }
        for row in rows
    ]


# ── Annotation (bundle) endpoints ────────────────────────────────────────────


@annotations_router.get("/", auth=None)
def list_annotations(
    request,
    target_content_type_id: int,
    target_object_id: str,
    author_id: int | None = None,
    limit: int = Query(500, ge=1, le=1000),
    cursor: str | None = Query(None),
):
    rows, next_cursor, target, terms = _list_for_target(
        request,
        Annotation,
        target_content_type_id,
        target_object_id,
        author_id,
        limit,
        cursor,
    )
    log_activity(
        verb="annotations.annotation.list",
        target=target,
        metadata={
            "author_id_filter": author_id,
            "limit": limit,
            "continued": bool(cursor),
            "returned_count": len(rows),
        },
    )
    withheld = withheld_row_ids(rows, caller=request.user, terms=terms)
    return {
        "items": [_serialize_annotation(row, withhold_text=row.pk in withheld, target=target) for row in rows],
        "next_cursor": next_cursor,
    }


@annotations_router.get("/mine", auth=None)
def list_my_annotations(
    request,
    limit: int = Query(500, ge=1, le=1000),
    cursor: str | None = Query(None),
):
    user = _require_auth(request)
    rows, next_cursor = _newest_page(
        _exclude_hidden_targets(Annotation.objects.filter(author=user), user).prefetch_related("target_object"),
        user,
        limit,
        cursor,
        listing="mine",
    )
    log_activity(
        verb="annotations.annotation.mine",
        metadata={"limit": limit, "continued": bool(cursor), "returned_count": len(rows)},
    )
    # The caller wrote every row here, so nothing is withheld.
    return {"items": [_serialize_annotation(row, withhold_text=False) for row in rows], "next_cursor": next_cursor}


@annotations_router.post("/", auth=None)
def create_annotation(request, payload: AnnotationIn):
    user = _require_auth(request)
    content_type, target = _resolve_target_or_404(payload.target_content_type_id, payload.target_object_id, user)

    if not can_annotate_object(user=user, obj=target, annotator=payload.annotator):
        raise HttpError(403, "You do not have permission to annotate this object")

    annotation = Annotation(
        author=user,
        target_content_type=content_type,
        target_object_id=str(target.pk),
        object_hash=payload.object_hash,
        content=payload.content,
    )
    with transaction.atomic():
        _full_clean(annotation)
        annotation.save()
        log_activity(verb="annotations.annotation.create", target=annotation)
    return _serialize_annotation(annotation, withhold_text=False)


@annotations_router.patch("/{object_hash}", auth=None)
def update_annotation(request, object_hash: str, payload: AnnotationPatch):
    user = _require_auth(request)
    annotation = _resolve_by_hash(Annotation, object_hash, user)
    if annotation is None:
        raise HttpError(404, "Annotation not found")

    target = annotation.target_object
    if target is None:
        raise HttpError(400, "Target object no longer exists")

    if not can_modify_object(user=user, obj=annotation):
        raise HttpError(403, "You do not have permission to modify this annotation")

    patch = payload.model_dump(exclude_unset=True)
    for field_name, field_value in patch.items():
        setattr(annotation, field_name, field_value)

    with transaction.atomic():
        _full_clean(annotation)
        annotation.save()
        log_activity(
            verb="annotations.annotation.update",
            target=annotation,
            metadata={"fields_updated": sorted(patch.keys())},
        )
    return _serialize_annotation(annotation, withhold_text=False)


@annotations_router.delete("/{object_hash}", auth=None)
def delete_annotation(request, object_hash: str):
    user = _require_auth(request)
    annotation = _resolve_by_hash(Annotation, object_hash, user)
    if annotation is None:
        raise HttpError(404, "Annotation not found")

    if not can_modify_object(user=user, obj=annotation):
        raise HttpError(403, "You do not have permission to delete this annotation")

    response = {"status": "deleted", "object_hash": annotation.object_hash}
    with transaction.atomic():
        log_activity(verb="annotations.annotation.delete", target=annotation)
        annotation.delete()
    return response


# ── Event endpoints ──────────────────────────────────────────────────────────


@events_router.get("/", auth=None)
def list_events(
    request,
    target_content_type_id: int,
    target_object_id: str,
    author_id: int | None = None,
    limit: int = Query(500, ge=1, le=1000),
    cursor: str | None = Query(None),
):
    rows, next_cursor, target, terms = _list_for_target(
        request,
        Event,
        target_content_type_id,
        target_object_id,
        author_id,
        limit,
        cursor,
    )
    log_activity(
        verb="annotations.event.list",
        target=target,
        metadata={
            "author_id_filter": author_id,
            "limit": limit,
            "continued": bool(cursor),
            "returned_count": len(rows),
        },
    )
    withheld = withheld_row_ids(rows, caller=request.user, terms=terms)
    return {
        "items": [_serialize_event(row, withhold_text=row.pk in withheld, target=target) for row in rows],
        "next_cursor": next_cursor,
    }


@events_router.get("/mine", auth=None)
def list_my_events(
    request,
    limit: int = Query(500, ge=1, le=1000),
    cursor: str | None = Query(None),
):
    user = _require_auth(request)
    rows, next_cursor = _newest_page(
        _exclude_hidden_targets(Event.objects.filter(author=user), user).prefetch_related("codes", "target_object"),
        user,
        limit,
        cursor,
        listing="mine",
    )
    log_activity(
        verb="annotations.event.mine",
        metadata={"limit": limit, "continued": bool(cursor), "returned_count": len(rows)},
    )
    # The caller wrote every row here, so nothing is withheld.
    return {"items": [_serialize_event(row, withhold_text=False) for row in rows], "next_cursor": next_cursor}


@events_router.post("/", auth=None)
def create_event(request, payload: EventIn):
    user = _require_auth(request)
    content_type, target = _resolve_target_or_404(payload.target_content_type_id, payload.target_object_id, user)

    if not can_annotate_object(user=user, obj=target, annotator=payload.annotator):
        raise HttpError(403, "You do not have permission to annotate this object")
    codes = _inline_codes(payload.codes)

    event = Event(
        author=user,
        target_content_type=content_type,
        target_object_id=str(target.pk),
        object_hash=payload.object_hash,
        name=payload.name,
        timestamp=payload.timestamp,
        duration=payload.duration,
        value=payload.value,
    )
    with transaction.atomic():
        _full_clean(event)
        event.save()
        if codes:
            _replace_codes(event, codes)
        log_activity(verb="annotations.event.create", target=event)
    return _serialize_event(event, withhold_text=False)


@events_router.patch("/{object_hash}", auth=None)
def update_event(request, object_hash: str, payload: EventPatch):
    user = _require_auth(request)
    event = _resolve_by_hash(Event, object_hash, user, prefetch=("codes",))
    if event is None:
        raise HttpError(404, "Event not found")

    target = event.target_object
    if target is None:
        raise HttpError(400, "Target object no longer exists")

    if not can_modify_object(user=user, obj=event):
        raise HttpError(403, "You do not have permission to modify this event")

    patch = payload.model_dump(exclude_unset=True)
    codes = _inline_codes(payload.codes, patch=patch)
    for field_name, field_value in patch.items():
        setattr(event, field_name, field_value)

    with transaction.atomic():
        _full_clean(event)
        event.save()
        if codes is not None:
            _replace_codes(event, codes)
        log_activity(
            verb="annotations.event.update",
            target=event,
            metadata={"fields_updated": sorted([*patch.keys(), *(["codes"] if codes is not None else [])])},
        )
    return _serialize_event(event, withhold_text=False)


@events_router.delete("/{object_hash}", auth=None)
def delete_event(request, object_hash: str):
    user = _require_auth(request)
    event = _resolve_by_hash(Event, object_hash, user)
    if event is None:
        raise HttpError(404, "Event not found")

    if not can_modify_object(user=user, obj=event):
        raise HttpError(403, "You do not have permission to delete this event")

    with transaction.atomic():
        log_activity(verb="annotations.event.delete", target=event)
        event.delete()
    return {"status": "deleted", "object_hash": object_hash}


# ── Interruption endpoints ────────────────────────────────────────────────────


@interruptions_router.get("/", auth=None)
def list_interruptions(
    request,
    target_content_type_id: int,
    target_object_id: str,
    author_id: int | None = None,
    limit: int = Query(500, ge=1, le=1000),
    cursor: str | None = Query(None),
):
    rows, next_cursor, target, terms = _list_for_target(
        request,
        Interruption,
        target_content_type_id,
        target_object_id,
        author_id,
        limit,
        cursor,
    )
    log_activity(
        verb="annotations.interruption.list",
        target=target,
        metadata={
            "author_id_filter": author_id,
            "limit": limit,
            "continued": bool(cursor),
            "returned_count": len(rows),
        },
    )
    # The row itself holds no text, but the codes hanging off it can.
    withheld = withheld_row_ids(rows, caller=request.user, terms=terms)
    return {
        "items": [_serialize_interruption(row, withhold_codes=row.pk in withheld, target=target) for row in rows],
        "next_cursor": next_cursor,
    }


@interruptions_router.get("/mine", auth=None)
def list_my_interruptions(
    request,
    limit: int = Query(500, ge=1, le=1000),
    cursor: str | None = Query(None),
):
    user = _require_auth(request)
    rows, next_cursor = _newest_page(
        _exclude_hidden_targets(Interruption.objects.filter(author=user), user).prefetch_related(
            "codes", "target_object"
        ),
        user,
        limit,
        cursor,
        listing="mine",
    )
    log_activity(
        verb="annotations.interruption.mine",
        metadata={"limit": limit, "continued": bool(cursor), "returned_count": len(rows)},
    )
    return {"items": [_serialize_interruption(row) for row in rows], "next_cursor": next_cursor}


@interruptions_router.post("/", auth=None)
def create_interruption(request, payload: InterruptionIn):
    user = _require_auth(request)
    content_type, target = _resolve_target_or_404(payload.target_content_type_id, payload.target_object_id, user)

    if not can_annotate_object(user=user, obj=target, annotator=payload.annotator):
        raise HttpError(403, "You do not have permission to annotate this object")
    codes = _inline_codes(payload.codes)

    interruption = Interruption(
        author=user,
        target_content_type=content_type,
        target_object_id=str(target.pk),
        object_hash=payload.object_hash,
        timestamp=payload.timestamp,
        duration=payload.duration,
    )
    with transaction.atomic():
        _full_clean(interruption)
        interruption.save()
        if codes:
            _replace_codes(interruption, codes)
        log_activity(verb="annotations.interruption.create", target=interruption)
    return _serialize_interruption(interruption)


@interruptions_router.patch("/{object_hash}", auth=None)
def update_interruption(request, object_hash: str, payload: InterruptionPatch):
    user = _require_auth(request)
    interruption = _resolve_by_hash(Interruption, object_hash, user, prefetch=("codes",))
    if interruption is None:
        raise HttpError(404, "Interruption not found")

    target = interruption.target_object
    if target is None:
        raise HttpError(400, "Target object no longer exists")

    if not can_modify_object(user=user, obj=interruption):
        raise HttpError(403, "You do not have permission to modify this interruption")

    patch = payload.model_dump(exclude_unset=True)
    codes = _inline_codes(payload.codes, patch=patch)
    for field_name, field_value in patch.items():
        setattr(interruption, field_name, field_value)

    with transaction.atomic():
        _full_clean(interruption)
        interruption.save()
        if codes is not None:
            _replace_codes(interruption, codes)
        log_activity(
            verb="annotations.interruption.update",
            target=interruption,
            metadata={"fields_updated": sorted([*patch.keys(), *(["codes"] if codes is not None else [])])},
        )
    return _serialize_interruption(interruption)


@interruptions_router.delete("/{object_hash}", auth=None)
def delete_interruption(request, object_hash: str):
    user = _require_auth(request)
    interruption = _resolve_by_hash(Interruption, object_hash, user)
    if interruption is None:
        raise HttpError(404, "Interruption not found")

    if not can_modify_object(user=user, obj=interruption):
        raise HttpError(403, "You do not have permission to delete this interruption")

    with transaction.atomic():
        log_activity(verb="annotations.interruption.delete", target=interruption)
        interruption.delete()
    return {"status": "deleted", "object_hash": object_hash}


# ── Label endpoints ───────────────────────────────────────────────────────────


@labels_router.get("/", auth=None)
def list_labels(
    request,
    target_content_type_id: int,
    target_object_id: str,
    author_id: int | None = None,
    limit: int = Query(500, ge=1, le=1000),
    cursor: str | None = Query(None),
):
    rows, next_cursor, target, terms = _list_for_target(
        request,
        Label,
        target_content_type_id,
        target_object_id,
        author_id,
        limit,
        cursor,
    )
    log_activity(
        verb="annotations.label.list",
        target=target,
        metadata={
            "author_id_filter": author_id,
            "limit": limit,
            "continued": bool(cursor),
            "returned_count": len(rows),
        },
    )
    withheld = withheld_row_ids(rows, caller=request.user, terms=terms)
    return {
        "items": [_serialize_label(row, withhold_text=row.pk in withheld, target=target) for row in rows],
        "next_cursor": next_cursor,
    }


@labels_router.get("/mine", auth=None)
def list_my_labels(
    request,
    limit: int = Query(500, ge=1, le=1000),
    cursor: str | None = Query(None),
):
    user = _require_auth(request)
    rows, next_cursor = _newest_page(
        _exclude_hidden_targets(Label.objects.filter(author=user), user).prefetch_related("codes", "target_object"),
        user,
        limit,
        cursor,
        listing="mine",
    )
    log_activity(
        verb="annotations.label.mine",
        metadata={"limit": limit, "continued": bool(cursor), "returned_count": len(rows)},
    )
    # The caller wrote every row here, so nothing is withheld.
    return {"items": [_serialize_label(row, withhold_text=False) for row in rows], "next_cursor": next_cursor}


@labels_router.post("/", auth=None)
def create_label(request, payload: LabelIn):
    user = _require_auth(request)
    content_type, target = _resolve_target_or_404(payload.target_content_type_id, payload.target_object_id, user)

    if not can_annotate_object(user=user, obj=target, annotator=payload.annotator):
        raise HttpError(403, "You do not have permission to annotate this object")
    codes = _inline_codes(payload.codes)

    label = Label(
        author=user,
        target_content_type=content_type,
        target_object_id=str(target.pk),
        object_hash=payload.object_hash,
        name=payload.name,
        value=payload.value,
    )
    with transaction.atomic():
        _full_clean(label)
        label.save()
        if codes:
            _replace_codes(label, codes)
        log_activity(verb="annotations.label.create", target=label)
    return _serialize_label(label, withhold_text=False)


@labels_router.patch("/{object_hash}", auth=None)
def update_label(request, object_hash: str, payload: LabelPatch):
    user = _require_auth(request)
    label = _resolve_by_hash(Label, object_hash, user, prefetch=("codes",))
    if label is None:
        raise HttpError(404, "Label not found")

    target = label.target_object
    if target is None:
        raise HttpError(400, "Target object no longer exists")

    if not can_modify_object(user=user, obj=label):
        raise HttpError(403, "You do not have permission to modify this label")

    patch = payload.model_dump(exclude_unset=True)
    codes = _inline_codes(payload.codes, patch=patch)
    for field_name, field_value in patch.items():
        setattr(label, field_name, field_value)

    with transaction.atomic():
        _full_clean(label)
        label.save()
        if codes is not None:
            _replace_codes(label, codes)
        log_activity(
            verb="annotations.label.update",
            target=label,
            metadata={"fields_updated": sorted([*patch.keys(), *(["codes"] if codes is not None else [])])},
        )
    return _serialize_label(label, withhold_text=False)


@labels_router.delete("/{object_hash}", auth=None)
def delete_label(request, object_hash: str):
    user = _require_auth(request)
    label = _resolve_by_hash(Label, object_hash, user)
    if label is None:
        raise HttpError(404, "Label not found")

    if not can_modify_object(user=user, obj=label):
        raise HttpError(403, "You do not have permission to delete this label")

    with transaction.atomic():
        log_activity(verb="annotations.label.delete", target=label)
        label.delete()
    return {"status": "deleted", "object_hash": object_hash}


# ── Code endpoints ────────────────────────────────────────────────────────────


def _save_code(code: Code) -> None:
    """Save *code*, answering 409 where its annotation already carries another code of the standard.

    The unique constraint decides, so of two requests at once the second is refused as well.
    """
    try:
        with transaction.atomic():
            code.save()
    except IntegrityError as exc:
        others = Code.objects.filter(
            content_type_id=code.content_type_id, object_id=code.object_id, standard=code.standard
        ).exclude(pk=code.pk)
        if not others.exists():
            raise
        raise HttpError(409, "This annotation already has a code of that standard. Change that code instead.") from exc


@codes_router.post("/", auth=None)
def create_code(request, payload: CodeIn):
    user = _require_auth(request)
    parent = _resolve_codeable_parent_or_400(payload.content_type_id, payload.object_id, user)

    _require_storable_standard(payload.standard)
    try:
        payload.value = validate_code(payload.standard, payload.value, payload.meta)
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc

    content_type = ContentType.objects.get_for_model(type(parent))
    code = Code(
        content_type=content_type,
        object_id=str(parent.pk),
        standard=payload.standard,
        value=payload.value,
        meta=payload.meta,
    )
    with transaction.atomic():
        _save_code(code)
        log_activity(verb="annotations.code.create", target=code)
    return _serialize_code(code)


def _resolve_code(code_id: int, user, *, refused: str) -> Code:
    """The code with primary key *code_id*, which *user* may change; see :func:`_require_codeable`."""
    code = Code.objects.filter(pk=code_id).first()
    _require_codeable(None if code is None else code.annotation, user, missing="Code not found", refused=refused)
    return code


@codes_router.patch("/{code_id}", auth=None)
def update_code(request, code_id: int, payload: CodePatch):
    user = _require_auth(request)
    code = _resolve_code(code_id, user, refused="You do not have permission to modify this code")

    patch = payload.model_dump(exclude_unset=True)
    # standard and value are non-nullable — an explicit null would otherwise reach the validator and
    # the database as None and surface as a 500. meta is nullable, so null legitimately clears it.
    for required_field in ("standard", "value"):
        if required_field in patch and patch[required_field] is None:
            raise HttpError(422, f"{required_field} cannot be null")
    for field_name, field_value in patch.items():
        setattr(code, field_name, field_value)

    _require_storable_standard(code.standard)
    try:
        code.value = validate_code(code.standard, code.value, code.meta)
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc

    with transaction.atomic():
        _save_code(code)
        log_activity(
            verb="annotations.code.update",
            target=code,
            metadata={"fields_updated": sorted(patch.keys())},
        )
    return _serialize_code(code)


@codes_router.delete("/{code_id}", auth=None)
def delete_code(request, code_id: int):
    user = _require_auth(request)
    code = _resolve_code(code_id, user, refused="You do not have permission to delete this code")

    with transaction.atomic():
        log_activity(verb="annotations.code.delete", target=code)
        code.delete()
    return {"status": "deleted", "id": code_id}


# ── Export endpoint ──────────────────────────────────────────────────────────


@export_router.get("", auth=None)
def export_annotations(
    request,
    types: str | None = Query(None),
    format: str = Query("json"),
    recording: list[str] = Query([]),
    dataset_id: int | None = Query(None),
    annotator_id: list[int] = Query([]),
    since: str | None = Query(None),
    until: str | None = Query(None),
    version_id: str | None = Query(None),
    withhold_text: bool = Query(False),
):
    """Export events, labels and any registered project types as a downloadable JSON or CSV file.

    Omitting ``types`` exports every type the deployment offers, registered row sources included.
    A caller on the cross-annotator tier exports every author's rows, optionally narrowed with
    repeated ``annotator_id`` parameters; everyone else gets only their own, enforced on the
    queryset rather than filtered afterwards. Superusers are always on that tier, and whether a
    plain staff account joins them is the deployment's choice — see
    :func:`~annotations.export.can_export_all_annotators`. The file identifies annotators by numeric user id
    only — identity resolves via the roster endpoint below, inside the platform. CSV takes exactly
    one type per file — the types have different columns — so ``format=csv`` with several types is
    a 422.

    Every file is labelled in its header as pseudonymised personal data, with the de-identification
    pass versions of the recordings it describes. ``withhold_text=true`` prepares a narrower file for
    a recipient under a de-identifying arrangement: rows the caller did not write leave without their
    text, as they would under a de-identifying grant — see
    :func:`~annotations.export.build_export`. The tier is unchanged by it.

    The response is an attachment rather than a JSON body, so the browser saves it directly; the
    ``no-store`` default from ``SecurityHeadersMiddleware`` still applies to it.
    """
    user = _require_auth(request)
    filters = annotation_export.parse_filters(
        types=types,
        export_format=format,
        recordings=recording,
        dataset_id=dataset_id,
        annotator_ids=annotator_id,
        since=since,
        until=until,
        version_id=version_id,
        withhold_text=withhold_text,
    )

    exports_all_annotators = annotation_export.can_export_all_annotators(user)
    if not exports_all_annotators and any(annotator != user.pk for annotator in filters.annotator_ids):
        # A caller outside the tier naming someone else is a permission denial, not a filter miss —
        # the bare 403 would otherwise be the only trace of an attempt to read another rater's output.
        log_security_event(
            "permission.denied",
            actor_id=user.pk,
            permission="annotations.export.other_author",
            ip=get_client_ip(request),
            path=request.path,
            method=request.method,
        )
        raise HttpError(403, "Exporting another user's annotations requires the cross-annotator export tier.")

    exported_at = timezone.now()
    result = annotation_export.build_export(caller=user, filters=filters)
    metadata = annotation_export.build_metadata(result, exported_by=user, exported_at=exported_at)

    if filters.export_format == "csv":
        body = annotation_export.render_csv(result, metadata)
        content_type = "text/csv; charset=utf-8"
    else:
        body = annotation_export.render_json(result, metadata)
        content_type = "application/json; charset=utf-8"

    # The audit row records which accounts' data left the system by opaque id only — the audit
    # trail is permanent, and this row targets no user, so ``erase_subject`` can never select it
    # to scrub. ``filters.as_metadata()`` carries no username or name by construction.
    log_activity(
        verb="annotations.export",
        metadata={
            "format": filters.export_format,
            "types": list(filters.types),
            "filters": filters.as_metadata(),
            "restricted_to_own_annotations": result.restricted_to_self,
            "text_withheld": filters.withhold_text,
            "returned_counts": metadata["counts"],
            "annotator_count": len(result.annotators),
            "annotator_ids": result.annotator_ids,
        },
    )

    response = HttpResponse(body, content_type=content_type)
    response["Content-Disposition"] = content_disposition_header(
        as_attachment=True,
        filename=annotation_export.export_filename(result, exported_at),
    )
    return response


@export_router.get("/types", auth=None)
def list_export_types(request):
    """List the annotation types this deployment can export, as ``{name, label}``.

    The core pair plus whatever the active project registered as a row source, so the export form
    offers a deployment's own types instead of hard-coding the two the annotations app owns. Every
    authenticated caller may read it, staff or not: the list describes the endpoint, not anyone's
    data.
    """
    _require_auth(request)
    choices = annotation_export.exportable_type_choices()
    # Count only — the type names are deployment configuration, already recoverable from the code.
    log_activity(verb="annotations.export.types", metadata={"type_count": len(choices)})
    return {"types": choices}


@export_router.get("/annotators", auth=None)
def list_export_annotators(request):
    """List every annotator as ``{id, username, name, events, labels}``, for the export tier.

    The in-platform counterpart of the export's ``author_id`` values: exported files carry no
    personal data, so this roster is where an exporter picks the annotators to include and later
    resolves the ids in a file back to people. It never enters an export.

    Gated on :func:`~annotations.export.can_export_all_annotators`, the same tier as the export
    itself. A caller who may not read across annotators has no use for the roster of them, and
    deciding the question here a second time is how the two answers drift apart.
    """
    user = _require_auth(request)
    if not annotation_export.can_export_all_annotators(user):
        log_security_event(
            "permission.denied",
            actor_id=user.pk,
            permission="annotations.export.annotators",
            ip=get_client_ip(request),
            path=request.path,
            method=request.method,
        )
        raise HttpError(403, "Listing annotators requires the cross-annotator export tier.")

    roster = annotation_export.list_annotators()
    # Count only — usernames and names must not enter the permanent audit trail.
    log_activity(verb="annotations.annotator.list", metadata={"annotator_count": len(roster)})
    return {"annotators": roster}


# ── Register routers ─────────────────────────────────────────────────────────

api.add_router("/annotations/", annotations_router)
api.add_router("/events/", events_router)
api.add_router("/interruptions/", interruptions_router)
api.add_router("/labels/", labels_router)
api.add_router("/codes/", codes_router)
api.add_router("/export", export_router)
