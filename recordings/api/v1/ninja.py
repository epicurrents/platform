"""Recordings API v1 — upload, status, list, download, delete, patch, and slice.

⚠️ LOAD-BEARING — serving-pipeline parity for PHI sanitization.
``_build_serve_pipeline`` is the single construction site for the
middleware pipeline applied to every byte-serving path (full download,
range request, time-range slice, and the peer download-size
computation). The hazard is divergence, not absence: a serving path
that builds its own pipeline can de-identify the header while leaking
clinical annotation text, and every locally-written test for that path
still passes. Two rules keep the paths in sync:

1. Every byte-serving code path with ``apply_middleware=True`` calls
   ``_build_serve_pipeline()`` — never a hand-rolled
   ``MiddlewarePipeline([...])``.
2. A new byte-serving endpoint must be added to the request-shape list
   in the contract test so parity is asserted end-to-end.

See AGENTS.md → *Load-bearing files* before modifying. Contract tests
are in ``recordings/tests/test_serve_pipeline_parity.py`` (per-shape
sanitization parity for middleware callers, raw-bytes parity for
authors, and a source scan rejecting pipeline construction outside
``_build_serve_pipeline``).

⚠️ LOAD-BEARING — the grantee-visible response shape.
``_build_recording_out`` and the slice serialiser decide what a reader
who is not the author learns about a recording. Two fields are the
platform's own linkage keys and are handled here: ``file_hash`` is never
serialised (a bit-exact link to the original held by whoever acquired
it; ``stored_hash`` is the digest served instead), and ``created_at`` is
truncated to the first of its month for every non-author reader
(``_visible_created_at``), since the upload time is the acquisition date
at hours' resolution. The hazard is a field added without a decision:
the next ``Out`` field ships to every grantee, share-token holder and
peer, and no byte-level test notices. The contract test in
``recordings/tests/test_grantee_visible_shape.py`` pins the exact key
set per caller class, so adding a field fails the suite until the
given-data table in docs/anonymisation-compliance.md is re-read.

Endpoints
---------
POST   /upload              Upload an EDF/BDF file; returns 202 and enqueues processing.
GET    /                    List recordings visible to the caller (author/access right).
GET    /status/{hash}       Lightweight processing-status poll.
GET    /{hash}              Full recording metadata including format meta and signals.
GET    /{hash}/slice        Metadata scoped to a time-range slice.
GET    /{hash}/annotations  Annotation bundles (Annotation objects) for a recording.
GET    /{hash}/file         Download file with HTTP Range support.
GET    /{hash}/file/slice   Download a time-range slice as a valid EDF/BDF file.
DELETE /{hash}              Soft-delete (move to recycle bin).
PATCH  /{hash}              Update editable metadata (display_name, modality).

The recording's own URL serves its metadata and ``/file`` serves the bytes, so
``GET``, ``PATCH`` and ``DELETE`` on ``/{hash}`` all address the same thing. The
media app is laid out the same way.

Authentication
--------------
All endpoints except ``/{hash}`` and ``/{hash}/file`` (when ``share_token`` is
supplied) require session authentication or a ``FederatedBearer`` JWT.
"""

import hashlib
import json
import logging
import math
import re
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import F, Q, prefetch_related_objects
from django.http import FileResponse, HttpResponse, JsonResponse, StreamingHttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.http import content_disposition_header
from ninja import File, Form, NinjaAPI, Query, Schema, UploadedFile
from ninja.errors import HttpError

from activity.audit import log_activity
from epicurrents.api.schemas import AccessRightOut, AssessmentIn, access_right_out, apply_assessment
from epicurrents.assessment import assessment_visible, ensure_can_assess
from epicurrents.auth import enforce_session_csrf
from epicurrents.granting import conferrable_rights, ensure_can_revoke, expiry_or_400, held_grant_ids
from epicurrents.listings import narrow_to_candidates, read_page, readable_keys
from epicurrents.models import AccessRight
from epicurrents.offload import offload_file_response
from epicurrents.parsers import JSONParser
from epicurrents.permissions import (
    ROW_FIELDS,
    ReadAccessTerms,
    can_modify_object,
    can_read_object,
    ensure_can_modify_object,
    ensure_can_write_object,
    get_federated_access_terms,
    get_federated_read_access_result,
    get_federated_visible_ids,
    get_read_access_result,
    is_integer_key,
    settle_rows,
)
from epicurrents.share_tokens import CLIENT_TOKEN_REFUSED, new_share_token
from epicurrents.text_hygiene import NameWarningOut, name_warnings
from federation.audit import log_federation_access
from federation.auth import try_federation_auth
from federation.limits import QuotaExceeded, check_peer_download_limits
from recordings import lifecycle
from recordings.channel_check import MAX_LABEL_LENGTH, MAX_LABELS, check_channel_labels
from recordings.hypnogram import (
    MAX_HYPNOGRAM_BYTES,
    HypnogramError,
    fails_as_recording,
    read_header_block,
    read_hypnogram,
)
from recordings.linked import linked_file_change
from recordings.lookup import (
    failed_hidden_from,
    find_recording,
    find_recordings,
    normalise_recording_hash,
    recording_hidden_from,
    resolve_recording,
)
from recordings.modalities import (
    PSG,
    ModalityError,
    ensure_continuous_file,
    ensure_declared_names_keep,
    ensure_names_registered,
    normalise_modality,
)
from recordings.models import Recording, stored_original_name
from recordings.pipeline import SOURCE_VERSION_ID
from recordings.pipelines import get_converter
from recordings.processors.channel_labels import channel_map_paths, get_channel_map
from recordings.processors.units import canonical_unit
from recordings.public_source import normalise_public_source

logger = logging.getLogger(__name__)

api = NinjaAPI(
    title="Recordings API",
    version="1",
    urls_namespace="recordings-api-v1",
    docs_url=settings.API_DOCS_URL,
    openapi_url=settings.API_OPENAPI_URL,
    parser=JSONParser(),
)


class AnnotationRef(Schema):
    """Minimal annotation reference embedded in recording responses."""

    object_hash: str


class InterruptionRefOut(Schema):
    """Interruption reference with its timing, embedded in recording responses.

    ``start`` and ``duration`` are seconds on the data-position timeline (gap-exclusive) — the
    same time base the Interruption rows store and the viewer's signal cache uses — so a client
    can seed a complete, trusted gap table from the recording metadata alone, without a second
    fetch. On discontinuous recordings the viewer needs that table to allow random access:
    without it, navigation is clamped to the span whose gaps it has discovered by decoding.
    """

    object_hash: str
    start: float
    duration: float


class SignalInfoOut(Schema):
    """Per-channel (signal) metadata from the EDF/BDF header."""

    index: int
    label: str
    sample_count: int
    sampling_rate: float
    is_annotation_channel: bool
    signal_type: str = ""
    physical_unit: str = ""
    physical_min: float = 0.0
    physical_max: float = 0.0
    digital_min: int = 0
    digital_max: int = 0
    transducer_type: str = ""
    prefiltering: str = ""
    # Author-private originals of the ingest-cleaned channel fields (see
    # deidentify_signal_infos); null for every other caller, like original_name.
    # source_index is the channel's position in the uploaded file before the
    # canonical reorder — the template order is part of the site fingerprint.
    source_label: str | None = None
    source_transducer_type: str | None = None
    source_prefiltering: str | None = None
    source_physical_unit: str | None = None
    source_index: int | None = None


class RecordingMetaOut(Schema):
    """Parsed format metadata from the EDF/BDF header, available after processing."""

    format: str
    duration: float
    data_record_count: int
    data_record_duration: float
    signal_count: int
    discontinuous: bool
    # Ingest-time montage-shape assessment: 'referential' / 'bipolar' / 'mixed' /
    # 'unknown', plus the count of channels the canonicaliser could not resolve.
    # Content-free; served to every reader.
    channel_layout: str = "unknown"
    unresolved_channel_count: int = 0
    # Canonical channel-order spec version the stored file follows; 0 = unordered.
    channel_order_version: int = 0
    # Which version of the header and channel-block de-identification pass wrote
    # the stored file (DEIDENTIFICATION_VERSION in processors/edf.py); 0 = processed
    # before the record existed. Whether the file keeps its annotation text: under
    # a de-identifying grant the wire strips it regardless, and a raw grant's
    # reader is entitled to know. Both content-free; served to every reader.
    deidentification_version: int = 0
    annotation_text_preserved: bool = False
    signals: list[SignalInfoOut] = []


class RecordingUploadOut(Schema):
    """Response payload returned immediately after upload (status=pending).

    The upload endpoint is author-only by definition, so ``original_name`` is
    returned unconditionally here — the uploader is always the author. No hash
    is returned: ``stored_hash`` does not exist until processing has run, and
    ``file_hash`` is never served (see ``RecordingOut``).
    """

    original_name: str
    display_name: str
    stored_name: str
    file_extension: str
    file_size: int
    status: str
    # Free-text warnings for ``display_name`` (see ``epicurrents.text_hygiene``).
    warnings: list[NameWarningOut] = []
    # The generated share token when the upload asked for a share link; the uploader is the author.
    share_token: str | None = None


class UploadViolationOut(Schema):
    """One reason an upload was refused with the direct route closed."""

    code: str
    message: str


class UploadRejectedOut(Schema):
    """The answer to an upload the closed direct route refuses. Nothing was written."""

    accepted: bool = False
    violations: list[UploadViolationOut]


class UploadPolicyOut(Schema):
    """What the upload endpoint takes on this deployment."""

    direct_upload: bool
    # The extensions a file may have: with the direct route closed, the prepared formats only.
    extensions: list[str]


class TrashedCollectionRef(Schema):
    """The trashed collection a root-surfaced recording will return to on restore."""

    id: int
    name: str


class RecordingOut(Schema):
    """List item schema for visible recording objects.

    ``original_name`` and ``processing_error`` are returned **only to the
    recording's author and superusers** — every other surface (grantees,
    share-token holders, federated peers) sees ``null`` for both.  The error
    string can carry filesystem paths and library stack traces; the
    filename can carry PHI.  Use ``display_name`` for any grantee-visible
    label; it is always populated (defaulting to the ``stored_name`` hash
    prefix when the author has not set a custom name).

    ``stored_hash`` is the SHA-256 of the file as stored, after
    de-identification; it is empty until processing completes, and empty for a
    reader of a release-gated member they do not manage. The digest of
    the bytes as uploaded (``Recording.file_hash``) is never serialised, to
    anyone. ``created_at`` is exact for the author and superusers and
    truncated to the first of its month for every other reader.

    ``is_author`` says whether the caller uploaded the recording, so that a
    client can leave out what only an author may do. It names nobody, and a
    superuser who is not the author gets False.
    """

    hash: str
    original_name: str | None = None
    display_name: str
    has_custom_name: bool = False
    is_author: bool = False
    processing_error: str | None = None
    file_extension: str
    file_size: int
    stored_hash: str = ""
    content_hash: str
    status: str
    modality: str = ""
    # The DOI or URL of the published dataset the data was taken from, empty for
    # data acquired here. The author's assertion; served to every reader.
    public_source: str = ""
    created_at: datetime
    deleted_at: datetime | None = None
    meta: RecordingMetaOut | None = None
    events: list[AnnotationRef] = []
    interruptions: list[InterruptionRefOut] = []
    labels: list[AnnotationRef] = []
    trashed_collection: TrashedCollectionRef | None = None
    """Set when this recording is surfaced at the library root only because its
    sole collection is in the trash — the collection it will drop back into if
    that collection is restored. Only populated on the ``uncollected`` listing,
    and only for a collection the caller authored (the name is author-private);
    null otherwise."""
    download_size: int | None = None
    """Post-pipeline byte count that the server will actually transmit to this
    requester.  Populated only when the request is authenticated as a federated
    peer and the ``AccessRight`` grant has ``apply_middleware=True``.  Absent
    (``null``) for regular users or when the server pipeline is a no-op.

    Federated FUSE mounts use this value as the baseline for ``st_size`` so
    that they do not need to independently recompute the server's transform
    output size.  When present, ``download_size`` may equal ``file_size``
    (isometric pipeline) or differ (future signal pipelines)."""


class SlicedEventOut(Schema):
    """Event with timestamp and duration relative to the slice start, clamped to the slice window.

    ``name`` and ``value`` are empty and ``text_withheld`` true for a caller reading
    under a de-identifying grant, matching what the serving pipeline strips out of
    the recording's own bytes. See [annotations/redaction.py](../../../annotations/redaction.py).
    """

    object_hash: str
    name: str
    timestamp: float
    duration: float | None = None
    value: dict | list | str | int | float | None = None
    text_withheld: bool = False


class SlicedInterruptionOut(Schema):
    """Interruption with timestamp and duration relative to the slice start, clamped to the slice window."""

    object_hash: str
    timestamp: float
    duration: float


class RecordingSliceOut(Schema):
    """Metadata response for a time-range slice of a recording.

    ``meta.duration`` and ``meta.data_record_count`` reflect the actual
    record-aligned slice window.  Events and interruptions are filtered to
    those overlapping the slice and have their timestamps shifted to be
    relative to the slice start (and durations clamped at the slice
    boundaries).  Labels and free-form annotation bundles are not included
    because they cannot be reliably scoped to a sub-range.
    """

    hash: str
    original_name: str | None = None
    display_name: str
    has_custom_name: bool = False
    file_extension: str
    file_size: int
    stored_hash: str = ""
    content_hash: str
    status: str
    modality: str = ""
    public_source: str = ""
    created_at: datetime
    deleted_at: datetime | None = None
    meta: RecordingMetaOut | None = None
    t_start: float
    t_end: float
    events: list[SlicedEventOut] = []
    interruptions: list[SlicedInterruptionOut] = []


class RecordingStatusOut(Schema):
    """Lightweight status response for polling after upload."""

    status: str


class RecordingPatchOut(RecordingOut):
    """The PATCH response: the recording plus free-text warnings for ``display_name``.

    The rename has happened regardless; the client surfaces the warning
    against the field.
    """

    warnings: list[NameWarningOut] = []


class RecordingPatchIn(Schema):
    """Payload for partial metadata update of a recording.

    Only fields present in the request body are updated.  The underlying file,
    the original filename, and all parsed EDF/BDF data are immutable; only
    the grantee-visible display name and modality may be changed via this
    endpoint.

    Set ``display_name`` to an empty string to clear it and revert to the
    default (``stored_name`` hash prefix). ``public_source`` takes a DOI or an
    http(s) URL of the published dataset the data was taken from, or an empty
    string to clear it; anything else is refused with 400, a URL carrying a
    login, a query string or a fragment included.
    """

    display_name: str | None = None
    modality: str | None = None
    public_source: str | None = None


def _require_auth(request):
    """Return authenticated user or raise 401 for unauthenticated requests."""

    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        raise HttpError(401, "Authentication credentials were not provided")
    enforce_session_csrf(request)
    return user


# Extensions the upload endpoint accepts. EDF/BDF are stored as-is; anything else
# has to have a registered converter, which a project can add or remove through
# RECORDING_CONVERTERS. The check is not only about processing: ``stored_name`` is
# a hex token plus this suffix, and that name reaches the reverse proxy as a URI
# in the offload path (epicurrents/offload.py), so it must not be arbitrary
# client input. Django's UploadedFile strips path separators but keeps "?", "#"
# and spaces.
_EDF_EXTENSIONS = frozenset({".edf", ".bdf"})


def _download_filename(recording) -> str:
    """Return the Content-Disposition filename for a recording download.

    Combines the grantee-visible display name with the file extension so
    the file is recognisable on disk after download (e.g. ``ABCD1234.edf``).
    Falls back to the bare display name when ``file_extension`` is empty.
    """
    name = _resolve_display_name(recording)
    ext = recording.file_extension or ""
    if ext and not name.endswith(ext):
        return f"{name}{ext}"
    return name


def _resolve_display_name(recording) -> str:
    """Return the grantee-visible display name for *recording*.

    Falls back to the first 8 chars of ``stored_name`` (uppercase hex) when
    ``display_name`` is empty.  ``stored_name`` is generated at upload time
    and is stable across the recording's lifetime — unlike ``content_hash``,
    which the platform rewrites whenever it de-identifies the file in place.
    """
    name = (recording.display_name or "").strip()
    if name:
        return name
    return (recording.stored_name or "")[:8].upper()


def _has_custom_display_name(recording) -> bool:
    """Return True when the author has set an explicit display name.

    Distinguishes a custom label from the hash-prefix fallback that
    ``_resolve_display_name`` returns when ``display_name`` is empty, so a
    client can keep showing the author-private ``original_name`` until a
    grantee-safe label exists.
    """
    return bool((recording.display_name or "").strip())


def _is_author(user, recording, fed) -> bool:
    """Return True when the caller is the local account that authored *recording*; never for a federated peer."""
    if fed is not None or user is None or not getattr(user, "is_authenticated", False):
        return False
    return getattr(recording, "author_id", None) == user.pk


def _can_see_original_name(user, recording, fed) -> bool:
    """Return True when the caller may see ``Recording.original_name``.

    The original filename can carry PHI (``MRN_12345_routine.edf`` and
    similar), so it is returned only to the recording's author and to
    superusers.  Grantees, share-token holders, and federated peers see the
    display name only.
    """
    if fed is not None:
        return False
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_superuser", False):
        return True
    return _is_author(user, recording, fed)


def _visible_created_at(recording, *, exact: bool, release_month: datetime | None = None) -> datetime:
    """Return ``created_at`` as the caller may see it: exact for authors and superusers, else month-truncated.

    The upload time on a clinical deployment falls within hours of acquisition, so it reinstates the
    start date the header de-identification removed. The first of the month, in UTC, keeps listing
    order stable for a grantee and links to nothing in an acquisition log. A released member of a
    release-gated dataset serves its *release_month* instead (``library.release``): the month it
    became visible, which says nothing about when it arrived.
    """
    created_at = recording.created_at
    if exact or created_at is None:
        return created_at
    if release_month is not None:
        return release_month
    return created_at.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _release_month_of(recording, *, can_see_author_fields: bool, release_month_by_pk: dict | None = None):
    """The release month a reader sees for a gated-dataset member, or None for authors, superusers and non-members."""
    if can_see_author_fields:
        return None
    if release_month_by_pk is not None:
        return release_month_by_pk.get(str(recording.pk))
    from library.release import release_month_for

    return release_month_for(recording)


def _stored_digest_withheld(recording, *, can_see_author_fields: bool, user, withheld_ids: set | None = None) -> bool:
    """True when the caller receives no ``stored_hash`` for *recording*: a gated member they do not manage, or a
    linked recording.

    The gated decision is ``library.release.stored_digest_withheld_ids``; authors and superusers always
    receive the digest. *withheld_ids* is the batch answer a listing computes once. A linked file is never
    rewritten, so its stored digest is the digest of the operator's source file, the link to the original that
    ``file_hash`` is withheld everywhere for being.
    """
    if can_see_author_fields:
        return False
    if recording.storage == Recording.Storage.LINKED:
        return True
    if withheld_ids is not None:
        return str(recording.pk) in withheld_ids
    from library.release import stored_digest_withheld

    return stored_digest_withheld(user, recording)


def _reads_under_middleware(recording, *, user, fed, share_token: str | None = None) -> bool:
    """True when the caller's read terms on *recording* carry ``apply_middleware``.

    Authors and superusers read raw. A peer reads on its federated terms, everyone else on the
    terms ``get_read_access_result`` resolves, share token included.
    """
    if fed is not None:
        fed_peer, remote_user_id = fed
        return get_federated_read_access_result(fed_peer, remote_user_id, recording).apply_middleware
    if (
        user is not None
        and getattr(user, "is_authenticated", False)
        and (getattr(user, "is_superuser", False) or recording.author_id == user.pk)
    ):
        return False
    return get_read_access_result(user=user, obj=recording, share_token=share_token).apply_middleware


def _text_digest_withheld(meta, *, can_see_author_fields: bool, under_middleware) -> bool:
    """True when ``stored_hash`` digests annotation text the caller's grant strips from the bytes.

    A recording stored with its annotation text (``annotation_text_preserved``) is served to a
    de-identifying reader with that text removed, so its ``stored_hash`` digests bytes the reader
    never receives. With every other byte in hand, the reader could confirm a guessed annotation
    against it offline, and where ingest changed nothing the digest is also the uploaded file's.
    *under_middleware* is a callable, resolved only for a recording that keeps its text.
    """
    if can_see_author_fields or meta is None or not getattr(meta, "annotation_text_preserved", False):
        return False
    return bool(under_middleware())


def _annotation_text_preserved(recording) -> bool:
    """The stored ``annotation_text_preserved`` flag of *recording*, False when it has no meta row yet."""
    from recordings.models import RecordingMeta

    recording_ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
    return RecordingMeta.objects.filter(
        content_type=recording_ct, object_id=str(recording.pk), annotation_text_preserved=True
    ).exists()


# The statuses whose stored file a byte-serving endpoint hands out. AVAILABLE is openable by design
# (``recording-lifecycle-design.md``): its derive jobs only read. PROCESSING is not, even after ingest, because the
# version a reader should open is still being built. FAILED keeps its file for the author to download.
_SERVABLE_STATUSES = frozenset({Recording.Status.AVAILABLE, Recording.Status.READY, Recording.Status.FAILED})


def _with_listing_order(queryset):
    """Order a recording listing newest first, with released gated-dataset members dated by their release month.

    A member of a release-gated dataset sorts as if uploaded at the first instant of its release
    month, then by name among members released in the same month, so the listing position of a
    member says nothing about when it arrived. Every other recording keeps its upload-time order.
    """
    from django.db.models.functions import Coalesce, Lower

    from library.release import release_month_subquery

    return (
        queryset.annotate(release_month=release_month_subquery(Recording))
        .annotate(sort_at=Coalesce(F("release_month"), F("created_at")))
        .order_by("-sort_at", Lower("display_name"), "stored_name")
    )


def _servable_file(recording) -> Path:
    """Return the recording's file, or raise the HttpError a byte-serving endpoint answers with instead.

    404 when the file is missing. 409 when the recording is linked and its file is no longer the one that was
    linked (``recordings.linked``): the rows the serving paths cut the bytes by describe the file as it was read.
    """
    from recordings.linked import linked_file_change

    file_path = Path(recording.file_path)
    if not file_path.exists() or not file_path.is_file():
        raise HttpError(404, "Recording file not found on disk")
    reason = linked_file_change(recording)
    if reason is not None:
        raise HttpError(409, f"Recording file cannot be served: {reason}.")
    return file_path


def _ensure_pinned_content(recording, expect_stored_hash: str | None, *, digest_withheld: bool) -> None:
    """Answer 412 when the caller pinned a ``stored_hash`` the recording no longer has.

    ``stored_hash`` moves whenever the platform rewrites the file and stays put across metadata
    edits, so a release manifest, a dataset snapshot or a cached analysis can carry it and fail
    loudly on a reprocessed recording instead of reading different bytes under the same URL.
    Checked after access resolution, so the answer is given to a caller who may read the bytes.
    A caller the digest is withheld from gets 400 for any pin: comparing a guessed digest would
    tell them what the response withholds.
    """
    if expect_stored_hash is None:
        return
    if digest_withheld:
        raise HttpError(400, "expect_stored_hash is not available for this recording")
    pinned = expect_stored_hash.strip().lower()
    if len(pinned) != 64 or any(c not in "0123456789abcdef" for c in pinned):
        raise HttpError(400, "expect_stored_hash must be a 64-character hexadecimal SHA-256 digest")
    if (recording.stored_hash or "").lower() != pinned:
        raise HttpError(412, "Recording content differs from the pinned stored_hash")


def _require_auth_or_federated(request):
    """Require either session or FederatedBearer authentication.

    Returns ``(user, None)`` when the request carries a valid Django session,
    or ``(None, (peer, remote_user_id))`` when it carries a valid
    ``FederatedBearer`` JWT from a trusted peer.

    Raises 401 when neither auth method is present or valid.  Session auth
    takes priority: if both a session cookie and a FederatedBearer header are
    present the session is used.
    """
    user = getattr(request, "user", None)
    if user and user.is_authenticated:
        enforce_session_csrf(request)
        return user, None

    fed = _try_federated_auth(request)
    if fed is not None:
        return None, fed

    raise HttpError(401, "Authentication credentials were not provided")


def _try_federated_auth(request):
    """Non-destructive ``FederatedBearer`` JWT check.

    Returns ``(FederatedPeer, remote_user_id)`` when the request carries a
    valid token from a trusted peer; ``None`` otherwise.  Thin wrapper around
    :func:`federation.auth.try_federation_auth` — the local name is preserved
    so existing tests can mock ``recordings.api.v1.ninja._try_federated_auth``
    directly.
    """
    return try_federation_auth(request)


def _compute_download_sizes_for_peer(recordings, peer, remote_user_id, meta_by_pk):
    """Compute server-side post-pipeline file sizes for a list of recordings.

    For each recording the requesting peer is served with ``apply_middleware=True``
    (resolved by ``get_federated_access_terms``, as the download endpoint resolves it), returns the byte count that the server will
    actually transmit after the pipeline is applied.  Recordings without that
    flag, or where the pipeline is isometric (no size change), return the raw
    ``file_size``.

    Returns a ``{recording.pk: download_size}`` dict.

    Cost
    ----
    Size-preserving pipelines (default ``[DeidentifyEDFHeader, StripAnnotationTextMiddleware]``):
        Free — file size is unchanged, returned directly.

    Signal pipelines (:class:`~federation.middleware.EDFSignalMiddleware`):
        Pure DB query — ``RecordingMeta.signals`` (prefetched by the caller)
        provides per-channel sample counts needed to compute the output record
        size without any filesystem reads.

    Full-file pipelines (:class:`~federation.middleware.EDFFullFileMiddleware`):
        ``compute_output_size()`` is called; free for simple multipliers.
    """
    recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)

    # The terms each recording is served on, resolved with the download path's own precedence: an
    # exact-user grant over the peer-wide wildcard, a direct row over a dataset share. Collecting every
    # de-identifying grant instead advertises a transformed size for a recording an overriding grant
    # serves raw, and a peer sizing a transfer by this field is then wrong by what the pipeline changes.
    terms_by_id = get_federated_access_terms(peer, remote_user_id, recording_ct, [r.pk for r in recordings])
    middleware_object_ids = {object_id for object_id, terms in terms_by_id.items() if terms.apply_middleware}

    # Server-side pipeline for the API scope: the same stages download_recording uses, and sized
    # alike for every recording because the header pass is isometric.
    pipeline = _build_serve_pipeline(None)

    result = {}
    for recording in recordings:
        if str(recording.pk) not in middleware_object_ids:
            result[recording.pk] = recording.file_size
            continue

        ext = (recording.file_extension or "").lower()
        if ext not in (".edf", ".bdf"):
            # Non-EDF files are never transformed; size is always unchanged.
            result[recording.pk] = recording.file_size
            continue

        meta = (meta_by_pk or {}).get(recording.pk)
        if meta is None or pipeline.is_empty:
            result[recording.pk] = recording.file_size
            continue

        header_size = 256 * (1 + meta.signal_count)

        if pipeline.is_size_preserving:
            # Pipeline does not change file size (isometric or size-invariant
            # signal transforms such as StripAnnotationTextMiddleware).
            result[recording.pk] = recording.file_size

        elif pipeline.has_signal_middleware:
            # Derive output size from DB signal infos — no filesystem read needed.
            try:
                signal_infos = sorted(meta.signals.all(), key=lambda s: s.index)
                bps = 3 if (meta.format or "").lower().startswith("bdf") else 2
                ctx = pipeline.build_signal_context_from_infos(signal_infos, bps, meta.data_record_count, header_size)
                result[recording.pk] = ctx.output_file_size
            except Exception as exc:
                logger.warning(
                    "Could not compute signal pipeline download_size for recording %s: %s",
                    recording.pk,
                    exc,
                )
                result[recording.pk] = recording.file_size

        else:
            # Full-file pipeline: delegate to compute_output_size.
            result[recording.pk] = pipeline.compute_output_size(recording.file_size, header_size)

    return result


def _parse_access_flags(raw_rights: str) -> tuple[bool, bool, bool, bool, bool]:
    """Parse compact access-right string into read/write/share/annotate/middleware booleans.

    Recognised tokens (comma- or pipe-separated):
    - ``r`` / ``read``       → can_read
    - ``w`` / ``write``      → can_write, and can_read with it (write implies read)
    - ``s`` / ``share``      → can_share
    - ``a`` / ``annotate``   → can_annotate, and can_read with it (annotating takes reading)
    - ``raw``                → serve the raw file (``apply_middleware=False``)
    - ``m`` / ``middleware`` → apply_middleware; accepted and the default, so it changes nothing

    A grant de-identifies unless ``raw`` is named, as every other grant surface does: an empty string is
    de-identified read. ``raw`` together with ``m`` is a contradiction and refused.
    """

    normalized = (raw_rights or "").strip().lower().replace("|", ",")
    if not normalized:
        return True, False, False, False, True

    tokens = {item.strip() for item in normalized.split(",") if item.strip()}
    can_write = bool(tokens & {"w", "write"})
    can_annotate = bool(tokens & {"a", "annotate"})
    can_read = bool(tokens & {"r", "read"}) or can_write or can_annotate
    can_share = bool(tokens & {"s", "share"})
    raw = "raw" in tokens
    if raw and tokens & {"m", "middleware"}:
        raise HttpError(400, "Invalid access rights: 'raw' and 'middleware' contradict each other.")
    unknown = tokens - {"r", "read", "w", "write", "s", "share", "a", "annotate", "m", "middleware", "raw"}

    if unknown or not (can_read or can_share):
        raise HttpError(
            400,
            "Invalid access rights. Use read/write/share/annotate (or r/w/s/a), "
            "optionally with raw to serve the raw file.",
        )

    return can_read, can_write, can_share, can_annotate, not raw


def _parse_target_access_list(
    raw_value: str | None, target_label: str
) -> list[tuple[int, tuple[bool, bool, bool, bool, bool]]]:
    """Parse semicolon-delimited target access list of form '<id>:<rights>'."""

    text = (raw_value or "").strip()
    if not text:
        return []

    assignments = []
    for chunk in [part.strip() for part in text.split(";") if part.strip()]:
        if ":" not in chunk:
            raise HttpError(
                400,
                f"Invalid {target_label} format: '{chunk}'. Expected '<id>:<rights>'.",
            )
        id_part, rights_part = chunk.split(":", 1)
        try:
            target_id = int(id_part.strip())
        except ValueError as exc:
            raise HttpError(400, f"Invalid {target_label} id: '{id_part}'.") from exc

        assignments.append((target_id, _parse_access_flags(rights_part)))

    seen: set[int] = set()
    duplicates: set[int] = set()
    for target_id, _ in assignments:
        if target_id in seen:
            duplicates.add(target_id)
        seen.add(target_id)
    if duplicates:
        # One AccessRight row per (object, target) — enforced by a database
        # constraint, so a repeated id would otherwise surface as a 500 at
        # create time. Refuse it here with the ids named.
        raise HttpError(400, f"Duplicate ids in {target_label}: {sorted(duplicates)}")

    return assignments


def _parse_optional_expiration(raw_value: str | None):
    """Parse optional ISO datetime string and normalize into aware datetime."""

    text = (raw_value or "").strip()
    if not text:
        return None

    try:
        parsed = parse_datetime(text)
    except ValueError:
        parsed = None
    if parsed is None:
        raise HttpError(400, "Invalid share token expiration datetime. Use ISO format.")
    return expiry_or_400(parsed)


def _serve_recording_file(request, file_path: Path, filename: str):
    """Serve a recording file with HTTP Range request support (RFC 7233).

    Returns 206 Partial Content when the caller supplies a ``Range: bytes=``
    header, or a plain 200 FileResponse for the full file.  The
    ``Accept-Ranges: bytes`` header is always included so clients know they
    may request ranges without a prior 416 probe.
    """
    file_size = file_path.stat().st_size
    range_header = request.META.get("HTTP_RANGE", "").strip()

    if not range_header:
        response = FileResponse(
            file_path.open("rb"),
            as_attachment=True,
            filename=filename,
            content_type="application/octet-stream",
        )
        response["Accept-Ranges"] = "bytes"
        response["Content-Length"] = str(file_size)
        return response

    # Parse "bytes=start-end"  (end is optional → means through EOF)
    match = re.fullmatch(r"bytes=(\d+)-(\d*)", range_header)
    if not match:
        response = HttpResponse(status=416)
        response["Content-Range"] = f"bytes */{file_size}"
        return response

    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2) else file_size - 1

    if start > end or start >= file_size:
        response = HttpResponse(status=416)
        response["Content-Range"] = f"bytes */{file_size}"
        return response

    end = min(end, file_size - 1)
    length = end - start + 1

    def _stream():
        chunk_size = 64 * 1024
        with file_path.open("rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                data = f.read(min(chunk_size, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    response = StreamingHttpResponse(_stream(), status=206, content_type="application/octet-stream")
    response["Content-Range"] = f"bytes {start}-{end}/{file_size}"
    response["Content-Length"] = str(length)
    response["Accept-Ranges"] = "bytes"
    response["Content-Disposition"] = content_disposition_header(as_attachment=True, filename=filename)
    return response


def _build_serve_pipeline(recording):
    """Return the API-scope middleware pipeline used for download and size computation.

    Always applies :class:`~federation.middleware.DeidentifyEDFHeader` followed
    by :class:`~federation.middleware.StripAnnotationTextMiddleware` so that
    clinical annotation text is never transmitted to ``apply_middleware``
    consumers (federated peers and other grantees).

    :func:`_serve_recording_with_middleware`,
    :func:`_compute_download_sizes_for_peer`, and
    :func:`_serve_recording_slice` all call this function so that the
    pipeline stays in sync across every serving path.

    *recording* is required so a new serving path has to say what it serves: the header pass is
    re-run on the way out, and a pass that strips references renames a study's ``C4-M1`` to ``C4``,
    which a montage then references a second time. A file this platform wrote already holds the
    labels it should have, so the pass keeps them, whatever the modality says now: it can change
    after the file was written. A linked file was never rewritten, so its labels are worked out
    here, and its modality cannot change to or from ``psg``. The declared modality is passed as it
    stands, since it cannot change to or from a type a channel pattern reads either: a stored
    contact is read back as itself only under it. The size computation passes ``None``, since the
    pass is isometric.
    """
    from federation.middleware import (
        DeidentifyEDFHeader,
        MiddlewarePipeline,
        StripAnnotationTextMiddleware,
    )

    keep_reference = recording is not None and (
        recording.storage != recording.Storage.LINKED or recording.modality == PSG
    )
    modality = recording.modality if recording is not None else ""
    return MiddlewarePipeline(
        [DeidentifyEDFHeader(modality=modality, keep_reference=keep_reference), StripAnnotationTextMiddleware()]
    ).for_scope("api")


def _serve_recording_with_middleware(
    request, file_path: Path, filename: str, recording, *, header_size: int | None = None
) -> object:
    """Serve an EDF/BDF recording with the API-scope middleware pipeline applied.

    *header_size* is given when *file_path* is one of the recording's reconstructed versions rather than its stored
    file: a version can carry channels the stored metadata does not describe (a stage that keeps the uncorrected
    signal beside the corrected one), so its header is cut by its own size. The platform built that file from the
    de-identified source, and the same pipeline still runs over it. The metadata row is required either way.

    Three serving strategies, tried in order:

    1. **Signal middleware** (:class:`~federation.middleware.EDFSignalMiddleware`) —
       the header is rewritten and each data record is transformed independently.
       Only the records overlapping the requested byte range are read from disk.
       No full-file buffering.  Supports Range requests correctly even when the
       output file size differs from the input.

    2. **Isometric** (header-only
       :class:`~federation.middleware.EDFHeaderMiddleware`) — the header is
       transformed in memory and signal bytes are streamed raw.  File size is
       unchanged so Range requests work with no extra logic.

    3. **Refusal** — an :class:`~federation.middleware.EDFFullFileMiddleware`
       pipeline: full-file buffering on the HTTP path is intentionally not
       supported.

    The caller asked for de-identification, so every case this function cannot
    de-identify is refused with **403** and a structured code rather than served
    as stored: an empty pipeline or a file that is not EDF/BDF
    (``recording_not_deidentifiable``), a missing ``RecordingMeta``
    (``recording_unprocessed``: a FAILED recording, or the rare partial-ingest
    race), and a file whose length disagrees with its header
    (``recording_layout_mismatch``: a file stored by an older pass, or a linked
    file grown or cut since it was read), and a file whose header the wire pass
    cannot rewrite (``recording_not_deidentifiable``). A linked recording is de-identified
    by this pass alone, so none of these is safe to serve raw.
    """
    pipeline = _build_serve_pipeline(recording)

    ext = (recording.file_extension or "").lower()
    if pipeline.is_empty or ext not in (".edf", ".bdf"):
        logger.warning("Refusing to serve recording %s raw to a de-identifying reader", recording.pk)
        return _not_deidentifiable("recording_not_deidentifiable")

    from recordings.models import RecordingMeta

    recording_ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
    meta = RecordingMeta.objects.filter(
        content_type=recording_ct,
        object_id=str(recording.pk),
    ).first()
    if meta is None:
        return JsonResponse(
            {
                "code": "recording_unprocessed",
                "detail": ("This recording could not be processed and cannot be served in de-identified form."),
            },
            status=403,
        )

    if header_size is None:
        header_size = 256 * (1 + meta.signal_count)
    file_size = file_path.stat().st_size
    geometry = _stored_geometry(file_path, header_size, file_size)
    if geometry is None:
        logger.warning("Refusing to serve recording %s: its length disagrees with its header", recording.pk)
        return _not_deidentifiable("recording_layout_mismatch")
    raw_header, n_records = geometry[0], geometry[1].data_record_count

    from federation.middleware import HeaderNotDeidentifiable

    try:
        # ── Strategy 1: signal middleware ────────────────────────────────────
        if pipeline.has_signal_middleware:
            ctx = pipeline.build_signal_context(raw_header, n_records)
            return _serve_signal_pipeline(request, file_path, filename, ctx, header_size)

        # ── Strategy 2: isometric (header-only) pipeline ─────────────────────
        if pipeline.is_isometric:
            transformed_header = pipeline.apply_header(raw_header)
            return _serve_isometric_pipeline(request, file_path, filename, transformed_header, header_size, file_size)
    except HeaderNotDeidentifiable:
        return _not_deidentifiable("recording_not_deidentifiable")

    # ── Strategy 3: EDFFullFileMiddleware — refuse ───────────────────────────
    # Full-file buffering on the HTTP path is intentionally not supported;
    # use EDFSignalMiddleware for transforms that change record size. This
    # branch is unreachable with the default _build_serve_pipeline, but a
    # fork that configures a full-file de-identifier must get a refusal
    # here — falling back to raw bytes would silently serve un-sanitised
    # PHI with a 200 while every test on the configured middleware passes.
    logger.error(
        "EDFFullFileMiddleware is not supported on the HTTP download path; refusing to serve recording %s",
        recording.pk,
    )
    return JsonResponse(
        {
            "code": "middleware_unsupported",
            "detail": ("This recording's configured transform cannot be applied on the download path."),
        },
        status=403,
    )


def _not_deidentifiable(code: str):
    """The 403 a de-identifying reader gets for a file this server cannot de-identify, by *code*."""
    return JsonResponse(
        {"code": code, "detail": "This recording cannot be served in de-identified form."},
        status=403,
    )


def _stored_geometry(file_path: Path, header_size: int, file_size: int, *, raw: bool = False):
    """The raw header and parsed header of the file at *file_path*, or ``None`` when its length disagrees with them.

    Every serving path that cuts a file into records takes the geometry from the file's own header and refuses one
    that is not exactly the header and its declared records (``record_layout_error``): bytes past the declared
    records are bytes no pass reads, and a record count read from anything else cuts the records wrong.
    *header_size* is the header length the caller expects, from the metadata or a version's own header.

    *raw* is for a caller who reads the stored bytes as they are, the author or a raw grantee: bytes after the
    declared records are tolerated, since such a caller can download them anyway and the cut never reaches them. A
    file shorter than its declared records is refused for everyone.
    """
    from recordings.processors.edf import EdfParseError, parse_edf_header, parse_signal_infos, record_layout_error

    if header_size > file_size:
        return None
    with file_path.open("rb") as handle:
        raw_header = handle.read(header_size)
    try:
        header = parse_edf_header(raw_header)
        parse_signal_infos(raw_header, header)
    except EdfParseError:
        return None
    if header.header_record_bytes != header_size:
        return None
    if raw and header.data_record_count >= 0 and header.record_byte_size > 0:
        declared = header.header_record_bytes + header.data_record_count * header.record_byte_size
        return (raw_header, header) if file_size >= declared else None
    if record_layout_error(header, file_size) is not None:
        return None
    return raw_header, header


_VERSION_ID_RE = re.compile(r"[0-9a-f]{64}")


def _requested_version(recording, version: str | None) -> str:
    """The version id a request names: ``source`` when it names none, the recording's default for ``default``.

    Answers 400 for something that is not a version id. ``default`` falls back to the source when no provider lists
    versions for the recording, so the stored file is served.
    """
    if version is None or version == SOURCE_VERSION_ID:
        return SOURCE_VERSION_ID
    if version == "default":
        listing = lifecycle.versions(recording)
        if listing is None:
            return SOURCE_VERSION_ID
        return listing["default_version"]
    if not _VERSION_ID_RE.fullmatch(version):
        raise HttpError(400, "A version is 'source', 'default' or a 64-character hex id.")
    return version


def _serve_version_file(request, recording, version_id: str, *, apply_middleware: bool):
    """Serve a reconstructed version of *recording* as a whole EDF, on the caller's access terms.

    The proxy offload is never asked: a version lives in the artifact cache, outside the root the proxy reads from,
    so the bytes stream from here. A caller reading under middleware gets them through ``_build_serve_pipeline`` like
    any stored file.
    """
    from recordings.processors.edf_window import read_header

    path = lifecycle.version_file(recording, version_id)
    if path is None or not path.is_file():
        raise HttpError(409, "That version is not materialised.")
    header_size = read_header(path)[0].header_record_bytes
    if header_size > path.stat().st_size:
        # The middleware path streams a file shorter than its header as it is, unsanitised; a version is the
        # platform's own file, so one that short is damaged, and refusing costs nothing.
        raise HttpError(409, "That version's file is damaged.")
    log_activity(
        verb="recordings.download",
        target=recording,
        metadata={"apply_middleware": apply_middleware, "version_id": version_id},
    )
    filename = _download_filename(recording)
    if apply_middleware:
        return _serve_recording_with_middleware(request, path, filename, recording, header_size=header_size)
    return _serve_recording_file(request, path, filename)


def _serve_isometric_pipeline(
    request,
    file_path: Path,
    filename: str,
    transformed_header: bytes,
    header_size: int,
    file_size: int,
) -> object:
    """Serve an isometric-pipeline response: transformed header + raw signal stream."""

    range_header = request.META.get("HTTP_RANGE", "").strip()

    if not range_header:

        def _stream_full():
            yield transformed_header
            chunk_size = 64 * 1024
            with file_path.open("rb") as fh:
                fh.seek(header_size)
                while True:
                    data = fh.read(chunk_size)
                    if not data:
                        break
                    yield data

        response = StreamingHttpResponse(_stream_full(), content_type="application/octet-stream")
        response["Content-Disposition"] = content_disposition_header(as_attachment=True, filename=filename)
        response["Content-Length"] = str(file_size)
        response["Accept-Ranges"] = "bytes"
        return response

    match = re.fullmatch(r"bytes=(\d+)-(\d*)", range_header)
    if not match:
        response = HttpResponse(status=416)
        response["Content-Range"] = f"bytes */{file_size}"
        return response

    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2) else file_size - 1
    if start > end or start >= file_size:
        response = HttpResponse(status=416)
        response["Content-Range"] = f"bytes */{file_size}"
        return response
    end = min(end, file_size - 1)
    length = end - start + 1

    def _stream_range():
        pos = start
        remaining = length
        if pos < header_size:
            hdr_end = min(end, header_size - 1)
            chunk = transformed_header[pos : hdr_end + 1]
            remaining -= len(chunk)
            pos = hdr_end + 1
            yield chunk
        if remaining > 0:
            chunk_size = 64 * 1024
            with file_path.open("rb") as fh:
                fh.seek(pos)
                while remaining > 0:
                    data = fh.read(min(chunk_size, remaining))
                    if not data:
                        break
                    remaining -= len(data)
                    yield data

    response = StreamingHttpResponse(_stream_range(), status=206, content_type="application/octet-stream")
    response["Content-Range"] = f"bytes {start}-{end}/{file_size}"
    response["Content-Length"] = str(length)
    response["Accept-Ranges"] = "bytes"
    response["Content-Disposition"] = content_disposition_header(as_attachment=True, filename=filename)
    return response


def _serve_signal_pipeline(
    request,
    file_path: Path,
    filename: str,
    ctx,
    original_header_size: int,
) -> object:
    """Serve a signal-middleware response using per-record transformation.

    Maps output byte ranges back to input record indices and transforms only
    the overlapping records.  The output file size may differ from the input.
    """
    output_size = ctx.output_file_size
    range_header = request.META.get("HTTP_RANGE", "").strip()

    if not range_header:

        def _stream_full():
            yield ctx.new_header
            with file_path.open("rb") as fh:
                fh.seek(original_header_size)
                for _ in range(ctx.n_records):
                    rec = fh.read(ctx.input_record_size)
                    yield ctx.transform_record(rec)

        response = StreamingHttpResponse(_stream_full(), content_type="application/octet-stream")
        response["Content-Disposition"] = content_disposition_header(as_attachment=True, filename=filename)
        response["Content-Length"] = str(output_size)
        response["Accept-Ranges"] = "bytes"
        return response

    match = re.fullmatch(r"bytes=(\d+)-(\d*)", range_header)
    if not match:
        response = HttpResponse(status=416)
        response["Content-Range"] = f"bytes */{output_size}"
        return response

    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2) else output_size - 1
    if start > end or start >= output_size:
        response = HttpResponse(status=416)
        response["Content-Range"] = f"bytes */{output_size}"
        return response
    end = min(end, output_size - 1)
    length = end - start + 1

    new_hdr_size = ctx.new_header_size

    def _stream_range():
        pos = start
        remaining = length

        # Header portion.
        if pos < new_hdr_size:
            hdr_end = min(end, new_hdr_size - 1)
            chunk = ctx.new_header[pos : hdr_end + 1]
            remaining -= len(chunk)
            pos = hdr_end + 1
            yield chunk

        if remaining <= 0:
            return

        # Signal portion: one transformed record at a time, the first and the last cut to the range.
        out_sig_start = pos - new_hdr_size
        out_sig_end = end - new_hdr_size
        size = ctx.output_record_size
        first_rec = out_sig_start // size
        last_rec = out_sig_end // size

        with file_path.open("rb") as fh:
            fh.seek(original_header_size + first_rec * ctx.input_record_size)
            for rec_idx in range(first_rec, last_rec + 1):
                record = ctx.transform_record(fh.read(ctx.input_record_size))
                rec_start = rec_idx * size
                yield record[max(0, out_sig_start - rec_start) : out_sig_end - rec_start + 1]

    response = StreamingHttpResponse(_stream_range(), status=206, content_type="application/octet-stream")
    response["Content-Range"] = f"bytes {start}-{end}/{output_size}"
    response["Content-Length"] = str(length)
    response["Accept-Ranges"] = "bytes"
    response["Content-Disposition"] = content_disposition_header(as_attachment=True, filename=filename)
    return response


# EDF/BDF fixed-header layout constants (all offsets in bytes).
_NRECS_OFFSET = 236  # byte offset of the 8-char data_record_count field
_NRECS_WIDTH = 8


def _patch_record_count(header_bytes: bytes, n_records: int) -> bytes:
    """Return a copy of *header_bytes* with data_record_count set to *n_records*.

    The field at offset 236 is overwritten in-place (as ASCII, space-padded to
    8 bytes).  All other header bytes are preserved unchanged, so the function
    works on both raw and de-identified headers.
    """
    nrecs = str(n_records).ljust(_NRECS_WIDTH).encode("ascii")
    return header_bytes[:_NRECS_OFFSET] + nrecs + header_bytes[_NRECS_OFFSET + _NRECS_WIDTH :]


def _serve_recording_slice(
    file_path: Path,
    filename: str,
    first_rec: int,
    n_slice_records: int,
    header_size: int,
    input_record_size: int,
    apply_middleware: bool,
    pipeline=None,
    recording=None,
) -> object:
    """Stream a time-range slice as a self-contained EDF/BDF file.

    Builds the slice header (patching data_record_count to *n_slice_records*),
    then streams the *n_slice_records* records starting at *first_rec*.

    Three serving strategies, mirroring the full-file download path:

    1. **Signal middleware** — per-record transform via
       :class:`~federation.middleware.EDFSignalMiddleware`; the transformed
       header from :class:`~federation.middleware.SignalPipelineContext` is
       used as the base.
    2. **Isometric** — header de-identified, signal bytes streamed raw.
    3. **Raw** — no transform; original header and records served verbatim.
    """
    from federation.middleware import HeaderNotDeidentifiable, MiddlewarePipeline

    with file_path.open("rb") as f:
        raw_header = f.read(header_size)

    if pipeline is None:
        if apply_middleware:
            pipeline = _build_serve_pipeline(recording)
        else:
            pipeline = MiddlewarePipeline([])

    if pipeline.has_signal_middleware:
        from recordings.processors.edf import parse_edf_header

        n_total = parse_edf_header(raw_header).data_record_count
        try:
            ctx = pipeline.build_signal_context(raw_header, n_total)
        except HeaderNotDeidentifiable:
            return _not_deidentifiable("recording_not_deidentifiable")
        slice_header = _patch_record_count(ctx.new_header, n_slice_records)
        out_record_size = ctx.output_record_size

        def _iter_records():
            with file_path.open("rb") as fh:
                for r in range(first_rec, first_rec + n_slice_records):
                    fh.seek(header_size + r * input_record_size)
                    yield ctx.transform_record(fh.read(input_record_size))
    else:
        if not pipeline.is_empty:
            try:
                base_header = pipeline.apply_header(raw_header)
            except HeaderNotDeidentifiable:
                return _not_deidentifiable("recording_not_deidentifiable")
        else:
            base_header = raw_header
        slice_header = _patch_record_count(base_header, n_slice_records)
        out_record_size = input_record_size

        def _iter_records():
            chunk_size = 64 * 1024
            with file_path.open("rb") as fh:
                fh.seek(header_size + first_rec * input_record_size)
                remaining = n_slice_records * input_record_size
                while remaining > 0:
                    data = fh.read(min(chunk_size, remaining))
                    if not data:
                        break
                    remaining -= len(data)
                    yield data

    output_size = len(slice_header) + n_slice_records * out_record_size

    def _stream():
        yield slice_header
        yield from _iter_records()

    stem = Path(filename).stem
    ext = Path(filename).suffix.lstrip(".")
    slice_filename = f"{stem}_r{first_rec}-{first_rec + n_slice_records - 1}.{ext}"

    response = StreamingHttpResponse(_stream(), content_type="application/octet-stream")
    response["Content-Length"] = str(output_size)
    response["Content-Disposition"] = content_disposition_header(as_attachment=True, filename=slice_filename)
    return response


def _recording_meta_by_pk(recording) -> dict:
    """The ``meta_by_pk`` mapping :func:`_build_recording_out` takes, for one recording.

    Every single-recording response passes it: without the metadata row the builder cannot tell that ``stored_hash``
    digests annotation text the caller's grant strips, and would serve it (2b-04).
    """
    from recordings.models import RecordingMeta

    recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
    return {
        int(m.object_id): m
        for m in RecordingMeta.objects.filter(
            content_type=recording_ct,
            object_id=str(recording.pk),
        ).prefetch_related("signals")
    }


def _build_recording_out(
    recording,
    meta_by_pk: dict | None = None,
    download_size: int | None = None,
    *,
    user=None,
    fed=None,
    trashed_collection_by_pk: dict | None = None,
    release_month_by_pk: dict | None = None,
    digest_withheld_ids: set | None = None,
    share_token: str | None = None,
    middleware_ids: set | None = None,
) -> dict:
    """Assemble a RecordingOut-compatible dict for a single Recording instance.

    *download_size* is the server-side post-pipeline byte count for this
    specific requester.  Pass ``None`` (default) when the requester is not a
    federated peer or when the pipeline is a no-op; the field is omitted from
    the response in that case.

    *user* and *fed* control viewer-conditional fields.  When neither is
    supplied, ``original_name`` is omitted from the response — call sites
    that have already established authorship pass the *user* so the author
    sees their original filename.

    *middleware_ids* is a listing's batch answer to which recordings the caller
    reads under ``apply_middleware`` (string pks); without it the terms are
    resolved per recording, with *share_token*, when ``stored_hash`` depends on them.
    """
    meta_obj = (meta_by_pk or {}).get(recording.pk)
    can_see_author_fields = _can_see_original_name(user, recording, fed)
    release_month = _release_month_of(
        recording, can_see_author_fields=can_see_author_fields, release_month_by_pk=release_month_by_pk
    )
    digest_withheld = _stored_digest_withheld(
        recording, can_see_author_fields=can_see_author_fields, user=user, withheld_ids=digest_withheld_ids
    ) or _text_digest_withheld(
        meta_obj,
        can_see_author_fields=can_see_author_fields,
        under_middleware=lambda: (
            str(recording.pk) in middleware_ids
            if middleware_ids is not None
            else _reads_under_middleware(recording, user=user, fed=fed, share_token=share_token)
        ),
    )
    out = {
        "hash": recording.stored_name.split(".", 1)[0],
        "original_name": (recording.original_name if can_see_author_fields else None),
        "display_name": _resolve_display_name(recording),
        "has_custom_name": _has_custom_display_name(recording),
        "is_author": _is_author(user, recording, fed),
        "processing_error": ((recording.processing_error or None) if can_see_author_fields else None),
        "file_extension": recording.file_extension,
        "file_size": recording.file_size,
        "stored_hash": "" if digest_withheld else recording.stored_hash,
        "content_hash": recording.content_hash,
        "status": recording.status,
        "modality": recording.modality,
        "public_source": recording.public_source,
        "created_at": _visible_created_at(recording, exact=can_see_author_fields, release_month=release_month),
        "deleted_at": recording.deleted_at,
        "meta": {
            "format": meta_obj.format,
            "duration": meta_obj.duration,
            "data_record_count": meta_obj.data_record_count,
            "data_record_duration": meta_obj.data_record_duration,
            "signal_count": meta_obj.signal_count,
            "discontinuous": meta_obj.discontinuous,
            "channel_layout": meta_obj.channel_layout,
            "unresolved_channel_count": meta_obj.unresolved_channel_count,
            "channel_order_version": meta_obj.channel_order_version,
            "deidentification_version": meta_obj.deidentification_version,
            "annotation_text_preserved": meta_obj.annotation_text_preserved,
            "signals": [
                {
                    "index": si.index,
                    "label": si.label,
                    "sample_count": si.sample_count,
                    "sampling_rate": si.sampling_rate,
                    "is_annotation_channel": si.is_annotation_channel,
                    "signal_type": si.signal_type,
                    # A pass before version 11 stored the source's unit text; a grantee gets its canonical token.
                    "physical_unit": (
                        si.physical_unit
                        if can_see_author_fields or not si.physical_unit
                        else canonical_unit(si.physical_unit)
                    ),
                    "physical_min": si.physical_min,
                    "physical_max": si.physical_max,
                    "digital_min": si.digital_min,
                    "digital_max": si.digital_max,
                    "transducer_type": si.transducer_type,
                    "prefiltering": si.prefiltering,
                    "source_label": (si.source_label if can_see_author_fields else None),
                    "source_transducer_type": (si.source_transducer_type if can_see_author_fields else None),
                    "source_prefiltering": (si.source_prefiltering if can_see_author_fields else None),
                    "source_physical_unit": (si.source_physical_unit if can_see_author_fields else None),
                    "source_index": (si.source_index if can_see_author_fields else None),
                }
                for si in sorted(meta_obj.signals.all(), key=lambda s: s.index)
            ],
        }
        if meta_obj
        else None,
        "events": [{"object_hash": e.object_hash} for e in recording.events.all()],
        "interruptions": [
            {"object_hash": i.object_hash, "start": i.timestamp, "duration": i.duration or 0.0}
            for i in recording.interruptions.all()
        ],
        "labels": [{"object_hash": lbl.object_hash} for lbl in recording.labels.all()],
        "trashed_collection": (trashed_collection_by_pk or {}).get(recording.pk),
    }
    if download_size is not None:
        out["download_size"] = download_size
    return out


def _clamp_annotation(
    timestamp: float,
    duration: float | None,
    t_start: float,
    t_end: float,
) -> tuple[float, float | None]:
    """Return (sliced_timestamp, sliced_duration) relative to *t_start*, clamped to the window.

    The returned timestamp is always ≥ 0.  For annotations with a duration the
    returned duration is clamped so the annotation does not extend past *t_end*.
    Point annotations (``duration=None``) are returned unchanged except for the
    shift.
    """
    sliced_ts = max(0.0, timestamp - t_start)
    if duration is None:
        return sliced_ts, None
    eff_end = min(timestamp + duration, t_end)
    sliced_dur = max(0.0, eff_end - max(timestamp, t_start))
    return sliced_ts, sliced_dur


def _read_upload_hypnogram(file, hypnogram, extension: str, modality: str) -> list[dict] | None:
    """The scoring of the hypnogram sent with an upload, refused before a byte of either file is staged.

    Read here rather than in the worker because the study's raw header is what aligns it, and the hypnogram is not
    kept: see ``recordings.hypnogram``. Also refuses a zero-duration annotation file sent as the recording itself, the
    one shape ingest can only fail, on the grounds that the reason is more use now than a failed row is later.
    """
    if extension not in _EDF_EXTENSIONS:
        if hypnogram is not None:
            raise HttpError(400, "A hypnogram can only accompany an EDF or BDF recording.")
        return None
    block = read_header_block(file)
    file.seek(0)
    if fails_as_recording(block):
        raise HttpError(400, "This file holds annotations and no signals. Upload it as the hypnogram of its recording.")
    if hypnogram is None:
        return None
    if modality != PSG:
        raise HttpError(400, "A hypnogram can only accompany a polysomnography.")
    if hypnogram.size > MAX_HYPNOGRAM_BYTES:
        raise HttpError(413, "This file is too large to be a hypnogram.")
    try:
        return read_hypnogram(hypnogram.read(), block)
    except HypnogramError as exc:
        raise HttpError(400, str(exc))


@api.get("/upload-policy", response=UploadPolicyOut)
def get_upload_policy(request):
    """Whether the direct upload route is open to the caller, and the extensions their upload may have, for the
    upload page."""
    from recordings.direct_upload import direct_upload_allowed, prepared_extensions
    from recordings.pipelines import converter_extensions

    user = _require_auth(request)
    # The caller's own case: an account with an allowance sees the open route on a deployment that closes it.
    direct = direct_upload_allowed(user)
    extensions = (
        sorted({*_EDF_EXTENSIONS, *converter_extensions(available_only=True)})
        if direct
        else list(prepared_extensions())
    )
    log_activity(verb="recordings.upload_policy.read", metadata={"direct_upload": direct})
    return {"direct_upload": direct, "extensions": extensions}


@api.post("/upload", response={202: RecordingUploadOut, 422: UploadRejectedOut})
def upload_recording(
    request,
    file: UploadedFile = File(...),
    hypnogram: UploadedFile | None = File(None),
    user_access: str | None = None,
    group_access: str | None = None,
    share_link: bool = False,
    share_token: str | None = None,
    share_token_expires_at: str | None = None,
    share_token_apply_middleware: bool = True,
    preserve_annotations: bool = False,
    display_name: str | None = None,
    display_name_field: str | None = Form(None, alias="display_name"),
    public_source: str | None = None,
    modality: str | None = None,
    channel_map: str | None = None,
):
    """Save uploaded file to staging and enqueue background processing.

    Returns 202 Accepted immediately. Poll GET /status/{hash} until
    status reaches available or ready (or failed) before downloading.

    The optional ``display_name`` parameter sets the grantee-visible label
    for the recording.  When omitted, the field is left null and responses
    fall back to a hash-prefix default; the original filename is never used
    as the display name unless the author explicitly opts in by passing it
    here (or via a later PATCH). It belongs in the multipart body, which takes
    precedence: a label is free text, and a query string lands in the access log
    of every proxy and worker in front of this view. The query form stays for
    existing API callers. ``warnings`` flags a label that looks like
    an identifier; the upload is accepted either way. ``public_source`` is the
    DOI or URL of the published dataset the data was taken from, refused with
    400 when it is neither. ``hypnogram`` is a file of scored stages for a
    study declared ``psg``, which joins it as coded events and is not kept.

    ``share_link`` creates a share-token row with a token generated here and returned in ``share_token``; a
    client-chosen ``share_token`` is refused (``epicurrents.share_tokens``). ``share_token_expires_at`` and
    ``share_token_apply_middleware`` set that row's expiry and terms. Unknown user or group ids are refused without
    naming them.

    With ``RECORDINGS_DIRECT_UPLOAD`` off the endpoint takes only a file the viewer prepared, and answers anything
    else with 422 and every violation before it is staged, a file whose header fails before a byte of it is written.
    An account a project's allowance names keeps the direct route (``recordings.direct_upload``).
    """

    user = _require_auth(request)
    from recordings.direct_upload import direct_upload_enabled, held_to_prepared_files, upload_violations

    # True for an account a registered allowance lets through a closed route, which the audit row then says.
    under_allowance = not direct_upload_enabled() and not held_to_prepared_files(request, user)
    if held_to_prepared_files(request, user):
        violations = upload_violations(
            request,
            file,
            hypnogram_given=hypnogram is not None,
            channel_map=channel_map,
            preserve_annotations=preserve_annotations,
        )
        if violations:
            rows = [{"code": v.code, "message": v.message} for v in violations]
            # No target: nothing was created, and a message may quote the file, so only the codes are kept.
            log_activity(
                verb="recordings.upload.reject",
                metadata={
                    "violation_count": len(rows),
                    "violation_codes": sorted({row["code"] for row in rows}),
                },
            )
            return 422, {"accepted": False, "violations": rows}
    user_assignments = _parse_target_access_list(user_access, "user_access")
    group_assignments = _parse_target_access_list(group_access, "group_access")
    try:
        normalized_public_source = normalise_public_source(public_source)
        declared_modality = normalise_modality(modality)
        ensure_names_registered(declared_modality)
    except ValueError as exc:
        raise HttpError(400, str(exc))
    if any(target_id == user.pk for target_id, _ in user_assignments):
        # The uploader's own full-rights row is created unconditionally below;
        # a second row for the same target would violate the per-target
        # uniqueness constraint, and silently dropping the entry would hide
        # that the requested flags (e.g. apply_middleware) never apply to the
        # author. Refuse instead.
        raise HttpError(400, "user_access must not include the uploading user.")

    # Before the file is streamed: on Postgres an over-long value fails the insert, past the point where a staged file
    # would be cleaned up, and a staged file with no row is out of reach of every purge and erasure path.
    normalized_display_name = (display_name_field or display_name or "").strip() or None
    max_display_name = Recording._meta.get_field("display_name").max_length
    if normalized_display_name and len(normalized_display_name) > max_display_name:
        raise HttpError(400, f"display_name must be at most {max_display_name} characters.")

    # Refused here rather than in the task, where the recording would fail after the transfer.
    if channel_map and channel_map not in channel_map_paths():
        raise HttpError(400, "channel_map names no map on this deployment.")

    if share_token is not None:
        raise HttpError(400, CLIENT_TOKEN_REFUSED)
    token_expiration = _parse_optional_expiration(share_token_expires_at)
    if token_expiration and not share_link:
        raise HttpError(400, "share_token_expires_at requires share_link.")
    # Generated, so unique by construction: nothing asks the table whether a value is in use (2a-10).
    normalized_share_token = new_share_token() if share_link else None

    staging_root = Path(settings.RECORDINGS_STAGING_PATH)
    if not staging_root.is_absolute():
        staging_root = Path(settings.BASE_DIR) / staging_root
    staging_root.mkdir(parents=True, exist_ok=True)

    original_name = file.name or "upload.bin"
    # Lower-case the extension before persisting. Loader-name resolution downstream
    # (and the converter / processor pipelines) match by lower-case extension, and
    # an upload with an upper-case suffix (e.g. ``.EDF``) would otherwise round-trip
    # the upper-case form into ``file_extension`` and produce loader lookups like
    # ``eeg/EDF-file`` that don't match any registered importer.
    extension = Path(original_name).suffix.lower()
    if extension not in _EDF_EXTENSIONS and get_converter(extension) is None:
        supported = ", ".join(sorted(_EDF_EXTENSIONS))
        raise HttpError(
            400,
            f"Unsupported file type {extension or '(none)'!r}. Upload {supported}, "
            f"or a format with a registered converter.",
        )
    hypnogram_events = _read_upload_hypnogram(file, hypnogram, extension, declared_modality)

    stored_name = f"{secrets.token_hex(16).upper()}{extension}"
    while (staging_root / stored_name).exists():
        stored_name = f"{secrets.token_hex(16).upper()}{extension}"

    staging_path = staging_root / stored_name

    max_size = getattr(settings, "RECORDINGS_MAX_UPLOAD_SIZE", 2 * 1024 * 1024 * 1024)
    file_hasher = hashlib.sha256()
    total_size = 0
    try:
        with staging_path.open("wb") as destination:
            for chunk in file.chunks():
                total_size += len(chunk)
                if total_size > max_size:
                    raise HttpError(
                        413,
                        f"File exceeds maximum upload size ({max_size // (1024 * 1024)} MB).",
                    )
                destination.write(chunk)
                file_hasher.update(chunk)
    except HttpError:
        staging_path.unlink(missing_ok=True)
        raise

    file_hash = file_hasher.hexdigest()

    # Validate user/group IDs before opening a transaction.
    UserModel = get_user_model()
    user_ids = [target_id for target_id, _ in user_assignments]
    if user_ids:
        existing_user_ids = set(UserModel.objects.filter(id__in=user_ids).values_list("id", flat=True))
        missing_user_ids = sorted(set(user_ids) - existing_user_ids)
        if missing_user_ids:
            staging_path.unlink(missing_ok=True)
            # Not named: the answer would list which ids exist (2a-11).
            raise HttpError(400, "user_access names an unknown access target.")

    group_ids = [target_id for target_id, _ in group_assignments]
    if group_ids:
        existing_group_ids = set(Group.objects.filter(id__in=group_ids).values_list("id", flat=True))
        missing_group_ids = sorted(set(group_ids) - existing_group_ids)
        if missing_group_ids:
            staging_path.unlink(missing_ok=True)
            raise HttpError(400, "group_access names an unknown access target.")
        from user.dedicated_groups import dedicated_groups

        dedicated_ids = sorted(dedicated_groups(group_ids))
        if dedicated_ids:
            staging_path.unlink(missing_ok=True)
            raise HttpError(400, f"Groups that exist for one purpose grant nothing: {dedicated_ids}")

    # Create the Recording row and all AccessRights atomically so a partial
    # failure never leaves a row without its owner's access right. Enqueue the
    # processing task only after the transaction commits so the worker can
    # always find the row.
    from recordings.tasks import process_recording

    # Refused rather than silently downgraded: a client wired to always send the
    # flag should find out, instead of uploading recordings that quietly differ
    # from what it believes it asked for. The prohibition itself is enforced at
    # the point of use, not here — see _process_recording_body.
    if preserve_annotations and not getattr(settings, "RECORDINGS_ALLOW_PRESERVE_ANNOTATIONS", True):
        staging_path.unlink(missing_ok=True)
        raise HttpError(400, "preserve_annotations is not permitted on this deployment.")

    # Resolved before create() so a discarded filename is never written at all
    # rather than scrubbed afterwards. The rule itself lives in
    # recordings.models, so every route that creates a Recording shares one
    # implementation — this one did not, and import_recordings kept writing real
    # patient filenames on a deployment that had turned the setting on.
    name_for_db = stored_original_name(original_name, extension)

    with transaction.atomic():
        recording = Recording.objects.create(
            author=user,
            original_name=name_for_db,
            display_name=normalized_display_name,
            public_source=normalized_public_source,
            modality=declared_modality,
            pending_scoring=hypnogram_events,
            stored_name=stored_name,
            file_extension=extension,
            file_size=total_size,
            file_path=str(staging_path),
            file_hash=file_hash,
            content_hash="",
            status=Recording.Status.PENDING,
        )

        recording_ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)

        AccessRight.objects.create(
            content_type=recording_ct,
            object_id=str(recording.pk),
            access_giver=user,
            access_target=user,
            can_read=True,
            can_write=True,
            can_share=True,
            can_annotate=True,
        )

        for target_id, (
            can_read,
            can_write,
            can_share,
            can_annotate,
            apply_middleware,
        ) in user_assignments:
            AccessRight.objects.create(
                content_type=recording_ct,
                object_id=str(recording.pk),
                access_giver=user,
                access_target_id=target_id,
                can_read=can_read,
                can_write=can_write,
                can_share=can_share,
                can_annotate=can_annotate,
                apply_middleware=apply_middleware,
            )

        for target_id, (
            can_read,
            can_write,
            can_share,
            can_annotate,
            apply_middleware,
        ) in group_assignments:
            AccessRight.objects.create(
                content_type=recording_ct,
                object_id=str(recording.pk),
                access_giver=user,
                access_target_group_id=target_id,
                can_read=can_read,
                can_write=can_write,
                can_share=can_share,
                can_annotate=can_annotate,
                apply_middleware=apply_middleware,
            )

        if normalized_share_token:
            AccessRight.objects.create(
                content_type=recording_ct,
                object_id=str(recording.pk),
                access_giver=user,
                public_share_token=normalized_share_token,
                expires_at=token_expiration,
                can_read=True,
                can_write=False,
                can_share=False,
                apply_middleware=share_token_apply_middleware,
            )

        log_activity(
            verb="recordings.upload",
            target=recording,
            metadata={
                "granted_user_access_count": len(user_assignments),
                "granted_group_access_count": len(group_assignments),
                "granted_share_token": bool(normalized_share_token),
                # The file is not kept, so this is the record that one was given.
                "hypnogram_given": hypnogram is not None,
                # An upload the closed direct route let through for an account with an allowance.
                **({"direct_upload_allowance": True} if under_allowance else {}),
            },
        )

        recording_id = recording.pk
        _preserve = preserve_annotations
        _channel_map = channel_map or ""
        transaction.on_commit(
            lambda: process_recording.delay(recording_id, preserve_annotations=_preserve, channel_map=_channel_map)
        )

    return 202, {
        "original_name": recording.original_name,
        "display_name": _resolve_display_name(recording),
        "stored_name": recording.stored_name,
        "file_extension": recording.file_extension,
        "file_size": recording.file_size,
        "status": recording.status,
        "warnings": name_warnings(display_name=normalized_display_name, public_source=normalized_public_source),
        "share_token": normalized_share_token,
    }


@api.get("/status/{hash}", response=RecordingStatusOut)
def recording_status(request, hash: str):
    """Return the processing status of a recording. Lightweight — suitable for polling.

    Available immediately after upload. Transitions: pending → processing → available → ready; processing and
    available are skipped when the deployment has no post-ingest work for the recording, and failed ends ingest that
    left no usable file. The file can be opened from available onwards.
    A recording that disappeared (row deleted due to processing error) returns 404.
    """

    user, fed = _require_auth_or_federated(request)
    if normalise_recording_hash(hash) is None:
        raise HttpError(400, "Invalid recording hash.")
    recording = find_recording(hash, queryset=Recording.objects.only("id", "status", "author_id"))
    if recording is None:
        raise HttpError(404, "Recording not found")
    # Annotated before any refusal, so a 403 or 404 from the gate or the permission check
    # lands on the same verb and target as a served read: the dataset access report counts both.
    log_activity(verb="recordings.status", target=recording)

    if fed is not None:
        fed_peer, remote_user_id = fed
        if recording_hidden_from(recording, user, fed):
            log_federation_access(
                peer=fed_peer,
                remote_user_id=remote_user_id,
                action="recording_status",
                target=recording,
                status_code=404,
            )
            raise HttpError(404, "Recording not found")
        granted = get_federated_read_access_result(fed_peer, remote_user_id, recording).granted
        if not granted:
            log_federation_access(
                peer=fed_peer,
                remote_user_id=remote_user_id,
                action="recording_status",
                target=recording,
                status_code=403,
            )
            raise HttpError(403, "You do not have permission to view this recording")
        log_federation_access(
            peer=fed_peer,
            remote_user_id=remote_user_id,
            action="recording_status",
            target=recording,
            status_code=200,
        )
    elif recording_hidden_from(recording, user, None):
        raise HttpError(404, "Recording not found")
    elif not (
        getattr(user, "is_superuser", False)
        or recording.author_id == user.pk
        or can_read_object(user=user, obj=recording)
    ):
        raise HttpError(403, "You do not have permission to view this recording")

    if recording_hidden_from(recording, user, fed):
        raise HttpError(404, "Recording not found")

    log_activity(
        verb="recordings.status",
        target=recording,
        metadata={"status": recording.status},
    )
    return {"status": recording.status}


class ChannelCheckIn(Schema):
    """The channel labels of a file about to be uploaded, with the declaration it would be uploaded under."""

    labels: list[str]
    modality: str = ""
    channel_map: str | None = None


class ChannelCheckOut(Schema):
    """How many of the file's signal channels would be stored unnamed, and whether that is worth a warning."""

    channels: int
    unnamed: int
    warn: bool
    suggested_modality: str | None = None


@api.post("/channel-check", response=ChannelCheckOut)
def check_channels(request, payload: ChannelCheckIn):
    """Say how many of a file's channels the de-identification pass would leave unnamed under a declared modality.

    The upload page reads the labels from the file's header and asks before uploading: a recording declared as
    something it is not loses its channel names to ``MISC_<n>`` for good. Nothing is written, and the labels are
    counted and not kept (``recordings.channel_check``). ``modality`` is read as the upload reads it, an empty
    value as ``eeg``, and a modality this deployment cannot declare is answered 400 as the upload answers it.
    """
    _require_auth(request)
    if len(payload.labels) > MAX_LABELS or any(len(label) > MAX_LABEL_LENGTH for label in payload.labels):
        raise HttpError(400, "Too many channel labels, or a label too long to be one.")
    try:
        modality = normalise_modality(payload.modality) or "eeg"
        ensure_names_registered(modality)
    except ModalityError as exc:
        raise HttpError(400, str(exc)) from exc
    channel_map = None
    if payload.channel_map:
        if payload.channel_map not in channel_map_paths():
            raise HttpError(400, "channel_map names no map on this deployment.")
        channel_map = get_channel_map(payload.channel_map)
    result = check_channel_labels(payload.labels, modality=modality, channel_map=channel_map)
    log_activity(
        verb="recordings.channel.check",
        metadata={"modality": modality, "channel_count": result.channels, "unnamed_count": result.unnamed},
    )
    return {
        "channels": result.channels,
        "unnamed": result.unnamed,
        "warn": result.warn,
        "suggested_modality": result.suggested_modality,
    }


@api.get("/channel-maps", response=list[str])
def list_channel_maps(request):
    """The keys of the channel maps an upload may name, for choosing one when a source's labels need it."""
    _require_auth(request)
    keys = sorted(channel_map_paths())
    log_activity(verb="recordings.channel_map.list", metadata={"returned_count": len(keys)})
    return keys


class UploadExtensionOut(Schema):
    """One extension an upload is accepted with."""

    extension: str
    #: The modality its converter says it writes; ``None`` for EDF, BDF and a converter that says nothing.
    modality: str | None = None


@api.get("/upload-extensions", response=list[UploadExtensionOut])
def list_upload_extensions(request):
    """The file extensions an upload is accepted with: EDF and BDF, and each extension whose converter is installed.

    A converter registered but not installed is left out, since every file of its format would fail at processing.
    Each carries the modality its converter declares, so the upload page can say when a selection is declared as
    something else. A caller the direct upload route is closed to gets the prepared formats only, as
    ``/upload-policy`` answers, since a file needing conversion is refused from them.
    """
    from recordings.direct_upload import direct_upload_allowed, prepared_extensions
    from recordings.pipelines import converter_extensions, converter_modality

    user = _require_auth(request)
    if direct_upload_allowed(user):
        extensions = sorted(_EDF_EXTENSIONS | converter_extensions(available_only=True))
    else:
        extensions = list(prepared_extensions())
    log_activity(verb="recordings.upload_extension.list", metadata={"returned_count": len(extensions)})
    return [{"extension": extension, "modality": converter_modality(extension)} for extension in extensions]


@api.get("/", response=list[RecordingOut])
def list_recordings(
    request,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    trash: bool = Query(False, description="List soft-deleted recordings instead of active ones"),
    status: str | None = Query(None, description="Filter by status: pending, processing, available, ready, failed"),
    uncollected: bool = Query(
        False,
        description="List only recordings not in any of the caller's collections (the library root)",
    ),
):
    """List recordings visible to caller based on author/admin/read-access rights.

    Pass trash=true to browse the recycle bin. Only the recording's author and
    superusers can see deleted recordings; shared access does not extend to trash.
    Pass status=ready to show only recordings whose processing has fully settled. Pass
    uncollected=true to list only recordings the caller has filed in no collection; for a
    superuser, who sees every collection, those nobody has filed.
    """

    user, fed = _require_auth_or_federated(request)

    # Federated peers cannot browse trash — they have no concept of ownership.
    if fed is not None and trash:
        fed_peer, remote_user_id = fed
        log_federation_access(
            peer=fed_peer,
            remote_user_id=remote_user_id,
            action="list_recordings",
            target=None,
            status_code=403,
        )
        raise HttpError(403, "Federated peers cannot browse the recycle bin")

    queryset = _with_listing_order(Recording.objects.filter(deleted_at__isnull=not trash))

    if status is not None:
        normalized_status = status.strip().lower()
        valid_statuses = {s.value for s in Recording.Status}
        if normalized_status not in valid_statuses:
            raise HttpError(
                400,
                f"Invalid status '{status}'. Use one of: {', '.join(sorted(valid_statuses))}.",
            )
        queryset = queryset.filter(status=normalized_status)

    if uncollected and user is not None:
        # "Library root": recordings not filed in any *live* collection the caller
        # can see: their own, or anyone's for a superuser. Collections are private, so
        # counting another user's would let a grantee take a recording off its
        # author's root by filing it. A peer has no collections and is narrowed by
        # nobody's. A
        # membership in a trashed collection is soft-deleted, so a recording whose
        # only collection is in the trash surfaces at the root (and stays a
        # deletable, re-fileable object) until its collection is restored. Ids are
        # materialised and matched by pk — a NULL-deleted_at check on the joined
        # row would also drop no-membership recordings, and this avoids a
        # varchar↔int comparison on object_id.
        from library.models import CollectionItem

        recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
        memberships = CollectionItem.objects.filter(content_type=recording_ct, deleted_at__isnull=True)
        if not user.is_superuser:
            memberships = memberships.filter(owner=user)
        live_collected_ids = list(memberships.values_list("object_id", flat=True))
        queryset = queryset.exclude(pk__in=live_collected_ids)

    if fed is not None:
        # Federated listing: return only recordings covered by an explicit grant
        # for this peer + remote user.  A single AccessRight batch query replaces
        # the per-recording can_read_object loop used for local users.
        fed_peer, remote_user_id = fed
        recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
        now = timezone.now()
        rows = list(
            AccessRight.objects.filter(
                federated_peer=fed_peer,
                can_read=True,
                content_type=recording_ct,
            )
            .filter(Q(remote_user_id="") | Q(remote_user_id=remote_user_id))
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .values(*ROW_FIELDS)
        )
        # A grant from a delegate who may no longer share the recording conveys nothing, as in the per-object check.
        effects = settle_rows(recording_ct, rows)
        granted_ids = {row["object_id"] for row in rows if row["pk"] in effects}
        # Plus whatever the peer reaches without a row of its own — a recording in
        # a dataset shared with it. Left out, a peer holding a dataset grant is told
        # it can read nothing, while a per-object request for the same recording
        # succeeds: the listing and the object endpoint disagreeing about the same
        # grant is worse than either answer alone.
        granted_ids |= get_federated_visible_ids(fed_peer, remote_user_id, recording_ct)
        # A peer reads released members only: the batch form of the release gate
        # the per-object check applies with ``user=None``.
        from library.release import unreleased_member_ids

        granted_ids -= unreleased_member_ids(recording_ct)
        visible = list(
            queryset.filter(pk__in=granted_ids).exclude(status=Recording.Status.FAILED)[offset : offset + limit]
        )
    elif getattr(user, "is_superuser", False):
        visible = list(queryset[offset : offset + limit])
    elif trash:
        # Trash is personal: only show the caller's own deleted recordings.
        visible = list(queryset.filter(author=user)[offset : offset + limit])
    else:
        # Narrow to what the caller authored or might read through a grant, so the walk grows with what they hold and
        # not with the deployment, then decide the rows a chunk at a time and cut the page from those that passed.
        # The resolver decides each candidate as the per-object check does, so the gates it applies are unaffected.
        def readable(chunk):
            # FAILED uploads are hidden from grantees so processing-failure surface area does not leak to anyone but
            # the author and superusers. The read-visibility gate denies them as well; this is the endpoint's own layer.
            return readable_keys(
                user, [r for r in chunk if r.author_id == user.pk or r.status != Recording.Status.FAILED]
            )

        visible = read_page(narrow_to_candidates(user, queryset).iterator(), readable, offset=offset, limit=limit)

    prefetch_related_objects(visible, "events", "interruptions", "labels")

    # Batch-fetch RecordingMeta (with per-channel SignalInfo) to avoid N+1 queries.
    from library.release import release_months_by_id, stored_digest_withheld_ids
    from recordings.models import RecordingMeta

    recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
    release_month_by_pk = release_months_by_id(recording_ct, [r.pk for r in visible])
    digest_withheld_ids = stored_digest_withheld_ids(user, recording_ct, [r.pk for r in visible])
    meta_by_pk = {
        int(m.object_id): m
        for m in RecordingMeta.objects.filter(
            content_type=recording_ct,
            object_id__in=[str(r.pk) for r in visible],
        ).prefetch_related("signals")
    }

    # For federated requests, include per-recording download_size so the
    # mounting instance does not need to infer the server's pipeline output size.
    # For the default isometric pipeline (DeidentifyEDFHeader) this equals
    # file_size at zero extra cost.  Signal pipelines require one EDF header disk
    # read per affected recording — see _compute_download_sizes_for_peer.
    download_sizes: dict | None = None
    middleware_ids: set | None = None
    if fed is not None:
        download_sizes = _compute_download_sizes_for_peer(visible, fed_peer, remote_user_id, meta_by_pk)
        middleware_ids = {
            object_id
            for object_id, terms in get_federated_access_terms(
                fed_peer, remote_user_id, recording_ct, [r.pk for r in visible]
            ).items()
            if terms.apply_middleware
        }
        # List endpoint discloses *existence* of visible recordings, not their
        # content — one summary row per call rather than one per recording
        # listed, to keep the audit table compact.  Forensics that needs the
        # exact recording set listed at a given moment can reconstruct it from
        # the AccessRight table at that timestamp.
        log_federation_access(
            peer=fed_peer,
            remote_user_id=remote_user_id,
            action="list_recordings",
            target=None,
            status_code=200,
        )

    log_activity(
        verb="recordings.list",
        metadata={
            "limit": limit,
            "offset": offset,
            "trash": trash,
            "status_filter": status,
            "uncollected": uncollected,
            "returned_count": len(visible),
        },
    )

    # Cue: for recordings surfaced at the root only because their collection is
    # trashed, note which trashed collection they will return to on restore.
    # Scoped to the caller's own collections — the name is author-private free
    # text (PHI-shaped like original_name), and only the owner can restore it, so
    # a grantee/author/federated caller who can read the recording but not the
    # collection it was filed into by another user must not see the name.
    trashed_collection_by_pk: dict = {}
    if uncollected and visible and user is not None:
        from library.models import CollectionItem

        rec_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
        for membership in CollectionItem.objects.filter(
            content_type=rec_ct,
            object_id__in=[str(r.pk) for r in visible],
            deleted_at__isnull=False,
            collection__deleted_at__isnull=False,
            collection__author_id=user.pk,
        ).select_related("collection"):
            if is_integer_key(membership.object_id):
                trashed_collection_by_pk[int(membership.object_id)] = {
                    "id": membership.collection_id,
                    "name": membership.collection.name,
                }

    return [
        _build_recording_out(
            r,
            meta_by_pk,
            download_size=download_sizes.get(r.pk) if download_sizes else None,
            user=user,
            fed=fed,
            trashed_collection_by_pk=trashed_collection_by_pk,
            release_month_by_pk=release_month_by_pk,
            digest_withheld_ids=digest_withheld_ids,
            middleware_ids=middleware_ids,
        )
        for r in visible
    ]


#: Most recordings one attachment listing names. The names travel in the query string, and gunicorn refuses a request
#: line over 4094 bytes by default: 100 hashes with their separators percent-encoded come to about 3.5 kB, where 200
#: answered 400 before reaching the endpoint. A client holding more names asks in batches.
ATTACHMENT_LISTING_LIMIT = 100


class AttachmentOut(Schema):
    """One object attached to a recording, as ``epicurrents.attachments`` lists it.

    ``parent`` is the recording's hash and ``hash`` the attachment's own public identifier. ``platform_pass`` names
    the pass the platform applied to the stored content (``none``, or ``dicom-header`` for a study whose header the
    dicom plugin cleaned): a record of what was done, never an assurance, since an attachment's content is its
    submitter's to answer for. ``details`` is what a client needs to open the item, per type.
    """

    parent: str
    type: str
    hash: str
    name: str
    platform_pass: str
    details: dict[str, str | int | float | bool | None]


@api.get("/attachments/", response=list[AttachmentOut])
def list_attachments(request, recordings: str, share_token: str | None = None):
    """List what is attached to each named recording, for every recording and attachment the caller may read.

    *recordings* is a comma-separated list of up to ``ATTACHMENT_LISTING_LIMIT`` recording hashes, so a client lists
    a dataset browser page's attachments in a request or two. A recording the caller may not read, or that is
    hidden from them, contributes nothing and is not told apart from one that does not exist or has nothing attached.
    Each attachment is decided by its own type's read rule; see ``epicurrents.attachments``.
    """
    from epicurrents.attachments import attachments_of

    user = getattr(request, "user", None)
    if not (user and getattr(user, "is_authenticated", False)):
        user = None
        if not (share_token or "").strip():
            raise HttpError(401, "Authentication credentials were not provided")

    hashes = [h.strip().upper() for h in recordings.split(",") if h.strip()]
    if not hashes:
        raise HttpError(400, "Name at least one recording.")
    if len(hashes) > ATTACHMENT_LISTING_LIMIT:
        raise HttpError(400, f"Name at most {ATTACHMENT_LISTING_LIMIT} recordings.")
    if any(len(h) != 32 or not h.isalnum() for h in hashes):
        raise HttpError(400, "Invalid recording hash. Use 32 alphanumeric characters.")

    found = find_recordings(hashes)
    readable = [
        (h, found[h])
        for h in dict.fromkeys(hashes)
        if h in found
        and not recording_hidden_from(found[h], user, None, share_token)
        and can_read_object(user=user, obj=found[h], share_token=share_token)
    ]
    items = attachments_of(readable, user, share_token=share_token)
    log_activity(
        verb="recordings.attachments.list",
        metadata={
            "recordings_named": len(hashes),
            "recordings_readable": len(readable),
            "attachment_count": len(items),
            "share_token_used": bool((share_token or "").strip()),
        },
    )
    return items


@api.get("/{hash}/slice", response=RecordingSliceOut)
def recording_detail_slice(
    request,
    hash: str,
    t_start: float = Query(
        default=0.0,
        description=(
            "Start of the requested window in seconds from the beginning of the recording. "
            "Negative values are relative to the end (e.g. -60 = last 60 s)."
        ),
    ),
    t_end: float | None = Query(
        default=None,
        description=(
            "End of the requested window in seconds. Negative values are relative to the "
            "end of the recording. Defaults to the end of the recording."
        ),
    ),
):
    """Return recording metadata scoped to a time-range slice.

    The ``meta`` fields ``duration`` and ``data_record_count`` reflect the
    record-aligned slice window.  Events and interruptions that overlap
    ``[t_start, t_end)`` are included; their timestamps are shifted to be
    relative to the slice start and durations are clamped at the slice
    boundaries.  Labels and free-form annotation bundles are excluded because
    their scope cannot be reliably inferred for a sub-range.

    Only EDF and BDF files are supported.  Other formats return **422**.
    Negative offset semantics and record alignment match ``GET /{hash}/slice``.
    """
    user, fed = _require_auth_or_federated(request)
    if normalise_recording_hash(hash) is None:
        raise HttpError(400, "Invalid recording hash.")
    recording = find_recording(hash)
    if recording is None:
        raise HttpError(404, "Recording not found")
    # Annotated before any refusal, so a 403 or 404 from the gate or the permission check
    # lands on the same verb and target as a served read: the dataset access report counts both.
    log_activity(verb="recordings.read.slice", target=recording)

    if fed is not None:
        fed_peer, remote_user_id = fed
        if recording_hidden_from(recording, user, fed):
            log_federation_access(
                peer=fed_peer,
                remote_user_id=remote_user_id,
                action="recording_detail_slice",
                target=recording,
                status_code=404,
            )
            raise HttpError(404, "Recording not found")
        fed_terms = get_federated_read_access_result(fed_peer, remote_user_id, recording)
        if not fed_terms.granted:
            log_federation_access(
                peer=fed_peer,
                remote_user_id=remote_user_id,
                action="recording_detail_slice",
                target=recording,
                status_code=403,
            )
            raise HttpError(403, "You do not have permission to view this recording")
        log_federation_access(
            peer=fed_peer,
            remote_user_id=remote_user_id,
            action="recording_detail_slice",
            target=recording,
            status_code=200,
        )
    elif recording_hidden_from(recording, user, None):
        raise HttpError(404, "Recording not found")
    elif not (
        getattr(user, "is_superuser", False)
        or recording.author_id == user.pk
        or can_read_object(user=user, obj=recording)
    ):
        raise HttpError(403, "You do not have permission to view this recording")

    if recording_hidden_from(recording, user, fed):
        raise HttpError(404, "Recording not found")

    ext = (recording.file_extension or "").lower()
    if ext not in (".edf", ".bdf"):
        raise HttpError(422, "Time-range slicing is only supported for EDF and BDF files")

    from recordings.models import RecordingMeta

    recording_ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
    meta = RecordingMeta.objects.filter(
        content_type=recording_ct,
        object_id=str(recording.pk),
    ).first()
    if meta is None or not meta.data_record_count or not meta.data_record_duration:
        raise HttpError(422, "Recording metadata not available for time-range slicing")

    dr = float(meta.data_record_duration)
    n_records = meta.data_record_count
    total_duration = n_records * dr

    # Resolve negative offsets and apply defaults.
    if t_start < 0:
        t_start = total_duration + t_start
    if t_end is None:
        t_end = total_duration
    elif t_end < 0:
        t_end = total_duration + t_end

    t_start = max(0.0, min(float(t_start), total_duration))
    t_end = max(0.0, min(float(t_end), total_duration))

    if t_start >= t_end:
        raise HttpError(400, "t_start must be less than t_end")

    # Record-aligned slice boundaries.
    first_rec = max(0, int(t_start / dr))
    last_rec = min(n_records - 1, max(first_rec, math.ceil(t_end / dr) - 1))
    n_slice_records = last_rec - first_rec + 1
    actual_t_start = first_rec * dr
    actual_t_end = (last_rec + 1) * dr

    from annotations.models import Event, Interruption
    from annotations.redaction import withheld_row_ids

    # Annotation text follows the same de-identification decision as the bytes: under
    # a sanitising grant a caller gets each event's timing without its text, unless
    # they wrote the row themselves. An author or superuser reads on stated raw terms,
    # which withhold nothing; a peer owns no local row, so it sees no text at all.
    if fed is not None:
        text_caller, text_terms = None, fed_terms
    elif getattr(user, "is_superuser", False) or recording.author_id == user.pk:
        text_caller, text_terms = user, ReadAccessTerms(granted=True, apply_middleware=False)
    else:
        text_caller, text_terms = user, get_read_access_result(user=user, obj=recording)

    def _overlaps(ts: float, dur: float | None) -> bool:
        if ts >= actual_t_end:
            return False
        if dur is None:
            return ts >= actual_t_start
        return ts + dur > actual_t_start

    all_events = list(
        Event.objects.filter(
            target_content_type=recording_ct,
            target_object_id=str(recording.pk),
        ).order_by("timestamp")
    )
    withheld_events = withheld_row_ids(all_events, caller=text_caller, terms=text_terms)
    slice_events = []
    for event in all_events:
        if not _overlaps(event.timestamp, event.duration):
            continue
        sliced_ts, sliced_dur = _clamp_annotation(event.timestamp, event.duration, actual_t_start, actual_t_end)
        withhold = event.pk in withheld_events
        slice_events.append(
            {
                "object_hash": event.object_hash,
                "name": "" if withhold else event.name,
                "timestamp": sliced_ts,
                "duration": sliced_dur,
                "value": None if withhold else event.value,
                "text_withheld": withhold,
            }
        )

    all_interruptions = list(
        Interruption.objects.filter(
            target_content_type=recording_ct,
            target_object_id=str(recording.pk),
        ).order_by("timestamp")
    )
    slice_interruptions = []
    for intr in all_interruptions:
        if not _overlaps(intr.timestamp, intr.duration):
            continue
        sliced_ts, sliced_dur = _clamp_annotation(intr.timestamp, intr.duration, actual_t_start, actual_t_end)
        slice_interruptions.append(
            {
                "object_hash": intr.object_hash,
                "timestamp": sliced_ts,
                "duration": sliced_dur,
            }
        )

    log_activity(
        verb="recordings.read.slice",
        target=recording,
        metadata={
            "t_start": actual_t_start,
            "t_end": actual_t_end,
            "event_count": len(slice_events),
            "interruption_count": len(slice_interruptions),
        },
    )

    can_see_author_fields = _can_see_original_name(user, recording, fed)
    release_month = _release_month_of(recording, can_see_author_fields=can_see_author_fields)
    digest_withheld = _stored_digest_withheld(
        recording, can_see_author_fields=can_see_author_fields, user=user
    ) or _text_digest_withheld(
        meta,
        can_see_author_fields=can_see_author_fields,
        under_middleware=lambda: text_terms is not None and text_terms.apply_middleware,
    )
    return {
        "hash": recording.stored_name.split(".", 1)[0],
        "original_name": (recording.original_name if can_see_author_fields else None),
        "display_name": _resolve_display_name(recording),
        "has_custom_name": _has_custom_display_name(recording),
        "file_extension": recording.file_extension,
        "file_size": recording.file_size,
        "stored_hash": "" if digest_withheld else recording.stored_hash,
        "content_hash": recording.content_hash,
        "status": recording.status,
        "modality": recording.modality,
        "public_source": recording.public_source,
        "created_at": _visible_created_at(recording, exact=can_see_author_fields, release_month=release_month),
        "deleted_at": recording.deleted_at,
        "meta": {
            "format": meta.format,
            "duration": n_slice_records * dr,
            "data_record_count": n_slice_records,
            "data_record_duration": meta.data_record_duration,
            "signal_count": meta.signal_count,
            "discontinuous": meta.discontinuous,
            # The recording-level facts a slice inherits unchanged. Left out,
            # the schema serves its defaults, which read as "unknown layout" and
            # "written by no pass" for a recording that is neither.
            "channel_layout": meta.channel_layout,
            "unresolved_channel_count": meta.unresolved_channel_count,
            "channel_order_version": meta.channel_order_version,
            "deidentification_version": meta.deidentification_version,
            "annotation_text_preserved": meta.annotation_text_preserved,
        },
        "t_start": actual_t_start,
        "t_end": actual_t_end,
        "events": slice_events,
        "interruptions": slice_interruptions,
    }


@api.get("/{hash}/annotations")
def list_recording_annotations(
    request,
    hash: str,
    author_id: int | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Return the annotation sets (Annotation objects) for a recording.

    Events, interruptions, and labels are included in the recording list
    response directly. This endpoint exposes the free-form Annotation bundles
    separately so callers can fetch them on demand.
    """

    user = _require_auth(request)
    if normalise_recording_hash(hash) is None:
        raise HttpError(400, "Invalid recording hash.")
    recording = find_recording(hash)
    if recording is None:
        raise HttpError(404, "Recording not found")
    # Annotated before any refusal, so a 403 or 404 from the gate or the permission check
    # lands on the same verb and target as a served read: the dataset access report counts both.
    log_activity(verb="recordings.annotations.list", target=recording)

    if recording_hidden_from(recording, user, None):
        raise HttpError(404, "Recording not found")

    # Resolved as terms rather than a boolean, for the same reason the slice endpoint
    # does it: these bundles hold the text a de-identifying grant strips out of the
    # bytes. An author or superuser reads on stated raw terms, so everything.
    if getattr(user, "is_superuser", False) or recording.author_id == user.pk:
        text_caller, text_terms = user, ReadAccessTerms(granted=True, apply_middleware=False)
    else:
        text_terms = get_read_access_result(user=user, obj=recording)
        if not text_terms.granted:
            raise HttpError(403, "You do not have permission to view this recording")
        text_caller = user

    from annotations.models import Annotation
    from annotations.redaction import withheld_row_ids

    recording_ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
    queryset = Annotation.objects.filter(
        target_content_type=recording_ct,
        target_object_id=str(recording.pk),
    )
    if author_id is not None:
        queryset = queryset.filter(author_id=author_id)
    queryset = queryset.order_by("-created_at")

    annotations = list(queryset[offset : offset + limit])

    log_activity(
        verb="recordings.annotations.list",
        target=recording,
        metadata={
            "author_id_filter": author_id,
            "limit": limit,
            "offset": offset,
            "returned_count": len(annotations),
        },
    )

    withheld = withheld_row_ids(annotations, caller=text_caller, terms=text_terms)

    def _serialize(ann, *, withhold_text: bool):
        import json as _json

        base = {
            "author_id": ann.author_id,
            "object_hash": ann.object_hash,
            # A digest of the withheld content is withheld with it (6b-01).
            "content_hash": None if withhold_text else ann.content_hash,
            "text_withheld": withhold_text,
        }
        if withhold_text:
            return {**base, "value": None}
        content = ann.content
        if isinstance(content, str):
            try:
                content = _json.loads(content)
            except (ValueError, _json.JSONDecodeError):
                return {**base, "value": "Invalid annotation content"}
        if isinstance(content, dict):
            return {**base, **content}
        return {**base, "value": content}

    return [_serialize(ann, withhold_text=ann.pk in withheld) for ann in annotations]


# ── Batch operations on a literal path ───────────────────────────────────────
#
# Registered ABOVE the ``/{hash}`` routes on purpose. Ninja emits URL patterns in
# registration order and ``{hash}`` compiles to a ``str`` converter, which matches
# any single segment — a literal one included. While this lived at the end of the
# module, ``POST /set-mains`` resolved to ``download_recording`` with
# ``hash="set-mains"``, a path view that has no POST, so every call answered 405;
# resolution precedes authentication, so even the unauthenticated case answered
# 405 instead of 401. ``epicurrents/tests/test_route_shadowing.py`` enforces the
# ordering for every mounted API so it does not have to be remembered.


class BulkSetMainsIn(Schema):
    """Payload for the batch mains-frequency setter."""

    hashes: list[str]
    # Environment mains frequency in Hz (50 EU / 60 US); null clears the override
    # so the recording inherits the deployment EEG_MAINS_HZ default.
    power_line_frequency: float | None = None


class BulkSetMainsOut(Schema):
    updated: int
    skipped: int


@api.post("/set-mains", response=BulkSetMainsOut)
def bulk_set_mains(request, payload: BulkSetMainsIn):
    """Set or clear the mains-frequency override on a batch of recordings.

    ``power_line_frequency`` is the recording environment's mains frequency in Hz
    (50 EU / 60 US); ``null`` clears the override so the recording inherits the
    deployment ``EEG_MAINS_HZ`` default — the intended tool when importing a
    dataset recorded in another mains region. Invalid hashes and recordings the
    caller cannot write are counted as ``skipped`` (hidden/soft-deleted rows are
    silently ignored, mirroring the collection bulk-rename).
    """
    from epicurrents.permissions import can_write_object

    user = _require_auth(request)
    hz = payload.power_line_frequency
    if hz is not None and not (0 < hz < 10_000):
        raise HttpError(
            400,
            "power_line_frequency must be a positive frequency in Hz, or null to clear.",
        )

    updated = 0
    skipped = 0
    with transaction.atomic():
        for raw in payload.hashes:
            recording = find_recording(raw)
            # A hidden recording counts as skipped, as a missing one does (2b-03).
            if (
                recording is None
                or recording_hidden_from(recording, user)
                or not can_write_object(user=user, obj=recording)
            ):
                skipped += 1
                continue
            recording.power_line_frequency = hz
            recording.save(update_fields=["power_line_frequency", "modified_at"])
            log_activity(
                verb="recordings.set_mains",
                target=recording,
                metadata={"power_line_frequency": hz},
            )
            updated += 1

    return {"updated": updated, "skipped": skipped}


# Single-segment ``{hash}`` routes. Nothing below this line may be a route whose
# path is a single literal segment — ``{hash}`` would swallow it (see above).
@api.get("/{hash}", response=RecordingOut)
def recording_detail(request, hash: str, share_token: str | None = None):
    """Return full recording metadata (including format meta) for a single recording.

    Used by the viewer and other single-recording contexts that need full header
    information without downloading the file. Unauthenticated access is allowed
    when a valid *share_token* is supplied.
    """

    user = getattr(request, "user", None)
    fed = None
    if user and getattr(user, "is_authenticated", False):
        pass  # session auth
    else:
        fed = _try_federated_auth(request)
        if fed is None and not (share_token or "").strip():
            raise HttpError(401, "Authentication credentials were not provided")

    if normalise_recording_hash(hash) is None:
        raise HttpError(400, "Invalid recording hash.")
    recording = find_recording(hash)
    if recording is None:
        raise HttpError(404, "Recording not found")
    # Annotated before any refusal, so a 403 or 404 from the gate or the permission check
    # lands on the same verb and target as a served read: the dataset access report counts both.
    log_activity(verb="recordings.read", target=recording)

    if fed is not None:
        fed_peer, remote_user_id = fed
        if recording_hidden_from(recording, user, fed):
            log_federation_access(
                peer=fed_peer,
                remote_user_id=remote_user_id,
                action="recording_detail",
                target=recording,
                status_code=404,
            )
            raise HttpError(404, "Recording not found")
        granted = get_federated_read_access_result(fed_peer, remote_user_id, recording).granted
        if not granted:
            log_federation_access(
                peer=fed_peer,
                remote_user_id=remote_user_id,
                action="recording_detail",
                target=recording,
                status_code=403,
            )
            raise HttpError(403, "You do not have permission to view this recording")
        log_federation_access(
            peer=fed_peer,
            remote_user_id=remote_user_id,
            action="recording_detail",
            target=recording,
            status_code=200,
        )
    elif recording_hidden_from(recording, user, None, share_token=share_token):
        raise HttpError(404, "Recording not found")
    elif not (
        (user and getattr(user, "is_superuser", False))
        or (user and getattr(user, "is_authenticated", False) and recording.author_id == user.pk)
        or can_read_object(user=user, obj=recording, share_token=share_token)
    ):
        raise HttpError(403, "You do not have permission to view this recording")

    if recording_hidden_from(recording, user, fed, share_token=share_token):
        raise HttpError(404, "Recording not found")

    prefetch_related_objects([recording], "events", "interruptions", "labels")

    meta_by_pk = _recording_meta_by_pk(recording)

    log_activity(
        verb="recordings.read",
        target=recording,
        metadata={"share_token_used": bool((share_token or "").strip())},
    )
    return _build_recording_out(recording, meta_by_pk, user=user, fed=fed, share_token=share_token)


@api.get("/{hash}/file")
def download_recording(
    request,
    hash: str,
    share_token: str | None = None,
    expect_stored_hash: str | None = Query(
        None,
        description="Content pin: answer 412 unless the recording's stored_hash equals this SHA-256 digest.",
    ),
    version: str | None = Query(
        None,
        description="A version id from GET /{hash}/versions, or 'default'. Omitted, the stored file is served.",
    ),
):
    """Download file content by stored recording hash, with Range request support.

    Supports ``Range: bytes=start-end`` for partial content retrieval (HTTP 206).
    Clients that do not send a Range header receive the full file (HTTP 200).
    The ``Accept-Ranges: bytes`` header is always present so viewers can seek
    without an initial probe request.  Unauthenticated access is allowed when a
    valid *share_token* is supplied. ``expect_stored_hash`` pins the content:
    a recording whose ``stored_hash`` differs answers **412** and serves nothing.

    ``version`` serves one of the recording's reconstructed versions instead of the stored file, as a whole EDF in
    the same access terms and through the same sanitising pipeline; ``default`` names the one the recording opens
    in. A version that is not materialised answers **409**. The content pin covers the stored file only, so it is
    refused beside a version.
    """

    user = getattr(request, "user", None)
    fed = None
    if user and getattr(user, "is_authenticated", False):
        pass  # session auth
    else:
        fed = _try_federated_auth(request)
        if fed is None and not (share_token or "").strip():
            raise HttpError(401, "Authentication credentials were not provided")

    if normalise_recording_hash(hash) is None:
        raise HttpError(400, "Invalid recording hash. Use 32 alphanumeric characters.")
    recording = find_recording(hash)
    if recording is None:
        raise HttpError(404, "Recording not found")
    # Annotated before any refusal, so a 403 or 404 from the gate or the permission check
    # lands on the same verb and target as a served read: the dataset access report counts both.
    log_activity(verb="recordings.download", target=recording)

    # Determine apply_middleware from the appropriate access right.
    # Federated peers always go through their explicit grant — there is no
    # author/superuser bypass for remote callers.
    apply_middleware = False
    if fed is not None:
        fed_peer, remote_user_id = fed
        if recording_hidden_from(recording, user, fed, share_token=share_token):
            log_federation_access(
                peer=fed_peer,
                remote_user_id=remote_user_id,
                action="download_recording",
                target=recording,
                status_code=404,
            )
            raise HttpError(404, "Recording not found")
        result = get_federated_read_access_result(fed_peer, remote_user_id, recording)
        if not result.granted:
            log_federation_access(
                peer=fed_peer,
                remote_user_id=remote_user_id,
                action="download_recording",
                target=recording,
                status_code=403,
            )
            raise HttpError(403, "You do not have permission to view this recording")
        # FAILED-hidden short-circuit BEFORE the quota check so a probed
        # FAILED recording does not burn the peer's daily byte budget on a
        # response that the peer never received.
        # Per-peer rate / byte-quota check.  Charging the *full* file size
        # against the daily budget over-counts when the client uses Range to
        # fetch only part of the file; that bias is intentional — it makes
        # the budget a true bound on what the peer can pull, not on what
        # they actually consume.
        try:
            check_peer_download_limits(fed_peer, expected_bytes=int(recording.file_size or 0))
        except QuotaExceeded as exc:
            log_federation_access(
                peer=fed_peer,
                remote_user_id=remote_user_id,
                action="download_recording",
                target=recording,
                status_code=429,
            )
            raise HttpError(429, str(exc))
        log_federation_access(
            peer=fed_peer,
            remote_user_id=remote_user_id,
            action="download_recording",
            target=recording,
            status_code=200,
        )
        apply_middleware = result.apply_middleware
    elif recording_hidden_from(recording, user, None, share_token=share_token):
        raise HttpError(404, "Recording not found")
    elif (
        user
        and getattr(user, "is_authenticated", False)
        and (getattr(user, "is_superuser", False) or recording.author_id == user.pk)
    ):
        pass  # author and superusers always receive raw data
    else:
        result = get_read_access_result(user=user, obj=recording, share_token=share_token)
        if not result.granted:
            raise HttpError(403, "You do not have permission to view this recording")
        apply_middleware = result.apply_middleware

    if recording_hidden_from(recording, user, fed, share_token=share_token):
        raise HttpError(404, "Recording not found")

    if recording.status not in _SERVABLE_STATUSES:
        raise HttpError(
            409,
            f"Recording is not yet available for download (status: {recording.status})",
        )

    def digest_withheld() -> bool:
        return _version_digest_withheld(
            recording,
            user=user,
            author_view=_can_see_original_name(user, recording, fed),
            apply_middleware=apply_middleware,
        )

    # A version id is a SHA-256 over the stored digest and the public stage list, so a caller the digest is withheld
    # from could compute one from candidate bytes and read 200 against 409 as whether the guess was right (2b-08).
    # Such a caller names the stored file or the recording's default version, never an id.
    if version not in (None, SOURCE_VERSION_ID, "default") and digest_withheld():
        raise HttpError(400, "Only 'source' or 'default' can be requested for this recording.")
    version_id = _requested_version(recording, version)
    if version_id != SOURCE_VERSION_ID:
        if expect_stored_hash is not None:
            raise HttpError(400, "The content pin covers the stored file and cannot be combined with a version.")
        return _serve_version_file(request, recording, version_id, apply_middleware=apply_middleware)

    _ensure_pinned_content(
        recording,
        expect_stored_hash,
        digest_withheld=expect_stored_hash is not None and digest_withheld(),
    )

    file_path = _servable_file(recording)

    log_activity(
        verb="recordings.download",
        target=recording,
        metadata={"apply_middleware": apply_middleware},
    )

    download_filename = _download_filename(recording)
    # Raw grants can be handed to the reverse proxy instead of occupying a
    # gunicorn thread for the length of the transfer. Declines to None whenever
    # the capability is off, no proxy is in front, or the grant is
    # middleware-applied — in which case the bytes are computed and no file on
    # disk holds them. See epicurrents/offload.py.
    # A linked file lies outside the offload root by construction, so it is streamed here without asking.
    offloaded = None
    if recording.storage == Recording.Storage.MANAGED:
        offloaded = offload_file_response(
            request,
            file_path,
            root=settings.RECORDINGS_UPLOAD_PATH,
            namespace="recordings",
            filename=download_filename,
            apply_middleware=apply_middleware,
        )
    if offloaded is not None:
        return offloaded
    if apply_middleware:
        return _serve_recording_with_middleware(request, file_path, download_filename, recording)
    return _serve_recording_file(request, file_path, download_filename)


@api.get("/{hash}/file/slice")
def slice_recording(
    request,
    hash: str,
    t_start: float = Query(
        default=0.0,
        description=(
            "Start of the requested window in seconds from the beginning of the file. "
            "Negative values are relative to the end of the file (e.g. -60 = last 60 s)."
        ),
    ),
    t_end: float | None = Query(
        default=None,
        description=(
            "End of the requested window in seconds. Negative values are relative to the "
            "end of the file. Defaults to the end of the file."
        ),
    ),
    expect_stored_hash: str | None = Query(
        None,
        description="Content pin: answer 412 unless the recording's stored_hash equals this SHA-256 digest.",
    ),
):
    """Download a time-range slice of an EDF/BDF recording as a valid EDF/BDF file.

    The response body is a self-contained EDF/BDF file whose ``data_record_count``
    header field reflects the number of records in the slice.  The full header
    (channel metadata, physical/digital ranges, etc.) is preserved so the file
    can be read by any EDF library without extra context.

    The slice is record-aligned: the returned window is the smallest set of
    whole data records that covers ``[t_start, t_end)``.

    Middleware is applied (patient-identification removal, channel dropping,
    etc.) under the same rules as the main download endpoint — the caller's
    ``AccessRight.apply_middleware`` flag controls this.

    Only EDF and BDF files are supported.  Other formats return **422**.
    """
    user, fed = _require_auth_or_federated(request)
    if normalise_recording_hash(hash) is None:
        raise HttpError(400, "Invalid recording hash. Use 32 alphanumeric characters.")
    recording = find_recording(hash)
    if recording is None:
        raise HttpError(404, "Recording not found")
    # Annotated before any refusal, so a 403 or 404 from the gate or the permission check
    # lands on the same verb and target as a served read: the dataset access report counts both.
    log_activity(verb="recordings.download.slice", target=recording)

    apply_middleware = False
    if fed is not None:
        fed_peer, remote_user_id = fed
        if recording_hidden_from(recording, user, fed):
            log_federation_access(
                peer=fed_peer,
                remote_user_id=remote_user_id,
                action="slice_recording",
                target=recording,
                status_code=404,
            )
            raise HttpError(404, "Recording not found")
        result = get_federated_read_access_result(fed_peer, remote_user_id, recording)
        if not result.granted:
            log_federation_access(
                peer=fed_peer,
                remote_user_id=remote_user_id,
                action="slice_recording",
                target=recording,
                status_code=403,
            )
            raise HttpError(403, "You do not have permission to view this recording")
        # FAILED-hidden short-circuit BEFORE the quota check (same reason as
        # download_recording — don't burn the peer's daily budget on a
        # response that never reaches them).
        # Per-peer rate / byte-quota check.  Charge the full file size: the
        # slice endpoint can be called repeatedly for different time ranges,
        # so bounding by per-call slice size would let a peer fetch the whole
        # file as 1000 small slices and bypass the daily budget.
        try:
            check_peer_download_limits(fed_peer, expected_bytes=int(recording.file_size or 0))
        except QuotaExceeded as exc:
            log_federation_access(
                peer=fed_peer,
                remote_user_id=remote_user_id,
                action="slice_recording",
                target=recording,
                status_code=429,
            )
            raise HttpError(429, str(exc))
        log_federation_access(
            peer=fed_peer,
            remote_user_id=remote_user_id,
            action="slice_recording",
            target=recording,
            status_code=200,
        )
        apply_middleware = result.apply_middleware
    elif recording_hidden_from(recording, user, None):
        raise HttpError(404, "Recording not found")
    elif getattr(user, "is_superuser", False) or recording.author_id == user.pk:
        pass  # author and superusers always receive raw data
    else:
        result = get_read_access_result(user=user, obj=recording)
        if not result.granted:
            raise HttpError(403, "You do not have permission to view this recording")
        apply_middleware = result.apply_middleware

    if recording_hidden_from(recording, user, fed):
        raise HttpError(404, "Recording not found")

    if recording.status not in _SERVABLE_STATUSES:
        raise HttpError(409, f"Recording is not yet available (status: {recording.status})")

    ext = (recording.file_extension or "").lower()
    if ext not in (".edf", ".bdf"):
        raise HttpError(422, "Time-range slicing is only supported for EDF and BDF files")

    from recordings.models import RecordingMeta

    recording_ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
    meta = RecordingMeta.objects.filter(
        content_type=recording_ct,
        object_id=str(recording.pk),
    ).first()
    if meta is None or not meta.data_record_count or not meta.data_record_duration:
        raise HttpError(422, "Recording metadata not available for time-range slicing")

    _ensure_pinned_content(
        recording,
        expect_stored_hash,
        digest_withheld=expect_stored_hash is not None
        and (
            _stored_digest_withheld(
                recording, can_see_author_fields=_can_see_original_name(user, recording, fed), user=user
            )
            or (apply_middleware and _annotation_text_preserved(recording))
        ),
    )

    file_path = _servable_file(recording)

    # The geometry is the stored header's own: a record size worked out from the file's length cuts a record past
    # the count into a slice. Under middleware a file holding anything but the header and its declared records is
    # refused; a raw reader's slice is cut from the declared records and leaves the rest.
    header_size = 256 * (1 + meta.signal_count)
    file_size = file_path.stat().st_size
    geometry = _stored_geometry(file_path, header_size, file_size, raw=not apply_middleware)
    if geometry is None:
        raise HttpError(422, "Recording file size is inconsistent with its header")
    stored = geometry[1]
    n_records = stored.data_record_count
    input_record_size = stored.record_byte_size
    dr = float(stored.data_record_duration)
    if n_records <= 0 or dr <= 0:
        raise HttpError(422, "Recording metadata not available for time-range slicing")
    duration = n_records * dr

    # Resolve negative offsets (relative to end) and apply defaults.
    if t_start < 0:
        t_start = duration + t_start
    if t_end is None:
        t_end = duration
    elif t_end < 0:
        t_end = duration + t_end

    t_start = max(0.0, min(float(t_start), duration))
    t_end = max(0.0, min(float(t_end), duration))

    if t_start >= t_end:
        raise HttpError(400, "t_start must be less than t_end")

    # Convert to record indices (record-aligned superset of [t_start, t_end)).
    first_rec = max(0, int(t_start / dr))
    last_rec = min(n_records - 1, max(first_rec, math.ceil(t_end / dr) - 1))
    n_slice_records = last_rec - first_rec + 1

    log_activity(
        verb="recordings.download.slice",
        target=recording,
        metadata={
            "t_start": first_rec * dr,
            "t_end": (last_rec + 1) * dr,
            "apply_middleware": apply_middleware,
        },
    )

    return _serve_recording_slice(
        file_path=file_path,
        filename=_download_filename(recording),
        first_rec=first_rec,
        n_slice_records=n_slice_records,
        header_size=header_size,
        input_record_size=input_record_size,
        apply_middleware=apply_middleware,
        recording=recording,
    )


# ── Post-ingest jobs and versions ─────────────────────────────────────────────
#
# The lifecycle's read and control surface (``recordings.lifecycle``): the stages and jobs a recording runs after
# ingest, and the versions its stages build (``version-fetch-contract.md``). The data comes from the app that runs the
# work; the routes are here so they answer on the recording's own access terms.


class RecordingJobOut(Schema):
    """One reconstruction stage or derive job of a recording, in run order."""

    name: str
    phase: Literal["reconstruct", "derive"]
    order: int | None
    enabled: bool
    requires: list[str]
    state: str
    version_id: str
    started_at: datetime | None
    finished_at: datetime | None
    # Author and superusers only: a stage's error can quote a path or a library's message about the file.
    error: str | None


class RecordingJobsOut(Schema):
    """A recording's post-ingest jobs, with the counts a progress badge shows."""

    status: str
    done: int
    failed: int
    skipped: int
    total: int
    jobs: list[RecordingJobOut]


class RecordingVariantsOut(Schema):
    """The kept variants of the version a recording opens in: each kept channel's name, and the channel it holds."""

    variants: dict[str, str]


class RecordingJobChangeIn(Schema):
    """One stage's per-recording enable override."""

    name: str
    enabled: bool


class RecordingJobsPatchIn(Schema):
    """Per-recording stage overrides. ``order`` lists every reconstruction stage once, in the order to run them."""

    stages: list[RecordingJobChangeIn] = []
    order: list[str] | None = None


#: The most samples one signal request decodes: 32 M floats, 128 MB on the wire.
_MAX_SIGNAL_SAMPLES = 32 * 1024 * 1024


#: What one step of a signal response copies out of the decoded samples.
_SIGNAL_CHUNK_BYTES = 1024 * 1024


def _signal_frame(head: bytes, windows: list):
    """Yield the body of a signal response: *head*, then each window's samples as little-endian float32.

    Takes the decoded windows out of *windows* as it goes, so that a channel's samples are freed once they are sent
    and the response never holds a second copy of the window.
    """
    yield head
    windows.reverse()
    while windows:
        samples = memoryview(windows.pop().samples.astype("<f4", copy=False)).cast("B")
        for start in range(0, len(samples), _SIGNAL_CHUNK_BYTES):
            yield bytes(samples[start : start + _SIGNAL_CHUNK_BYTES])
        del samples


def _require_reader(request, hash: str, share_token: str | None):
    """Resolve the recording a version or job read names, on the caller's read terms.

    Returns ``(recording, user, apply_middleware, author_view)``. Session callers and share-token holders only;
    a federated peer reads files through ``/file``. The session CSRF check runs too, a no-op on the reads that use
    this today, so a write that adopts the helper cannot skip it.
    """
    user = getattr(request, "user", None)
    authenticated = bool(user and getattr(user, "is_authenticated", False))
    if not authenticated and not (share_token or "").strip():
        raise HttpError(401, "Authentication credentials were not provided")
    if authenticated:
        enforce_session_csrf(request)
    recording = resolve_recording(hash, user, share_token=share_token)
    author_view = authenticated and (getattr(user, "is_superuser", False) or recording.author_id == user.pk)
    apply_middleware = False
    if not author_view:
        result = get_read_access_result(user=user, obj=recording, share_token=share_token)
        if not result.granted:
            raise HttpError(403, "You do not have permission to view this recording")
        apply_middleware = result.apply_middleware
    return recording, user, apply_middleware, author_view


def _version_digest_withheld(recording, *, user, author_view: bool, apply_middleware: bool) -> bool:
    """Whether *recording*'s ``stored_hash`` is withheld from this caller, by the rules every recording response
    applies (``_stored_digest_withheld``, ``_text_digest_withheld``).

    A version id is the hash of a manifest that names the stored digest, so it is the digest in another form: with a
    version id and its manifest in hand, a guessed digest can be confirmed offline. Where the digest is withheld, so
    is every version id.
    """
    if author_view:
        return False
    if _stored_digest_withheld(recording, can_see_author_fields=False, user=user):
        return True
    from recordings.models import RecordingMeta

    meta = RecordingMeta.objects.filter(
        content_type=ContentType.objects.get_for_model(recording, for_concrete_model=False),
        object_id=str(recording.pk),
    ).first()
    return _text_digest_withheld(meta, can_see_author_fields=False, under_middleware=lambda: apply_middleware)


#: The first pass whose channel cleaning a digest pins. A file stored by an earlier pass, or before the record existed
#: (version 0), may carry channel names as the source wrote them.
_CHANNEL_CLEANING_PINNED = 3


def _stored_before_channel_cleaning(recording) -> bool:
    """Whether *recording*'s stored file was written by a pass older than :data:`_CHANNEL_CLEANING_PINNED`."""
    from recordings.models import RecordingMeta

    recording_ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
    version = (
        RecordingMeta.objects.filter(content_type=recording_ct, object_id=str(recording.pk))
        .values_list("deidentification_version", flat=True)
        .first()
    )
    return version is None or version < _CHANNEL_CLEANING_PINNED


def _refuse_version_surfaces(recording, *, user, author_view: bool, apply_middleware: bool) -> None:
    """403 from the version listing and the signal route for a caller they cannot be served to.

    Three cases. A linked recording read under middleware: a stored file carries de-identified channel names, which
    these routes name, but a linked file keeps the operator's, which only ``/file``'s serve pipeline rewrites. A
    recording stored by a pass before version 3, or before the pass was recorded (version 0), read under middleware,
    for the same reason; one not yet ingested has no versions, which the routes answer with 409. And a caller from whom the stored digest is withheld: every version id these routes carry
    would hand it back (:func:`_version_digest_withheld`). Each can still open the default version through
    ``/file?version=default``, which names no id.
    """
    if apply_middleware and recording.storage == Recording.Storage.LINKED:
        raise HttpError(403, "This recording's channels can be read de-identified only as a file download.")
    if apply_middleware and recording.ingested_at is not None and _stored_before_channel_cleaning(recording):
        raise HttpError(403, "This recording's channels can be read de-identified only as a file download.")
    if _version_digest_withheld(recording, user=user, author_view=author_view, apply_middleware=apply_middleware):
        raise HttpError(403, "This recording's versions can be opened only as a file download.")


@api.get("/{hash}/jobs", response=RecordingJobsOut)
def list_recording_jobs(request, hash: str, share_token: str | None = None):
    """The stages and jobs a recording runs after ingest, with the counts its progress badge shows."""
    recording, user, apply_middleware, author_view = _require_reader(request, hash, share_token)
    log_activity(verb="recordings.job.list", target=recording)
    withheld = _version_digest_withheld(
        recording, user=user, author_view=author_view, apply_middleware=apply_middleware
    )
    return _jobs_body(recording, author_view=author_view, version_ids_withheld=withheld)


def _jobs_body(recording, *, author_view: bool, version_ids_withheld: bool = False) -> dict:
    """The jobs response for *recording*.

    The author and superusers see everything. Everyone else sees the states and counts the progress badge needs,
    without a stage's error (it can quote a path), without times (a stage starts within minutes of the upload, which
    ``created_at`` is truncated to the month to hide), and without version ids where the stored digest is withheld.
    """
    jobs = lifecycle.jobs(recording)
    if not author_view:
        jobs = [
            dict(
                job,
                error=None,
                started_at=None,
                finished_at=None,
                version_id="" if version_ids_withheld else job["version_id"],
            )
            for job in jobs
        ]
    states = [job["state"] for job in jobs]
    return {
        "status": recording.status,
        "done": states.count("done"),
        "failed": states.count("failed"),
        "skipped": states.count("skipped"),
        "total": len(jobs),
        "jobs": jobs,
    }


@api.patch("/{hash}/jobs", response=RecordingJobsOut)
def update_recording_jobs(request, hash: str, payload: RecordingJobsPatchIn):
    """Enable, disable or reorder a recording's reconstruction stages, and rerun them when that changed anything.

    Requires write access. A stage may only move after the stages it requires (409 otherwise), and nothing may change
    while a stage is running (409). When a stage is to run, the recording goes back to ``processing`` until the new
    default version is built; with every stage disabled it settles straight to ``available`` or ``ready``.
    """
    user = _require_auth(request)
    recording = resolve_recording(hash, user)
    ensure_can_write_object(user=user, obj=recording)
    if recording.ingested_at is None or recording.status == Recording.Status.FAILED:
        raise HttpError(409, "The recording has no stages to change before its ingest has finished.")
    enabled = {change.name: change.enabled for change in payload.stages}
    try:
        with transaction.atomic():
            changed = lifecycle.update_jobs(recording, enabled=enabled, order=payload.order)
    except LookupError as exc:
        raise HttpError(404, str(exc)) from None
    except (ValueError, RuntimeError) as exc:
        raise HttpError(409, str(exc)) from None
    log_activity(
        verb="recordings.job.update",
        target=recording,
        metadata={"changed": changed, "enabled": enabled, "order": payload.order},
    )
    if changed:
        lifecycle.settle(recording.pk)
        pk = recording.pk
        transaction.on_commit(lambda: lifecycle.start(pk), robust=True)
        recording.refresh_from_db()
    # A writer who is not the author gets the reader's view; version ids withheld, as the digest may be.
    author_view = user.is_superuser or recording.author_id == user.pk
    return _jobs_body(recording, author_view=author_view, version_ids_withheld=not author_view)


@api.get("/{hash}/versions")
def list_recording_versions(request, hash: str, share_token: str | None = None):
    """The recording's versions (``version-fetch-contract.md`` §2.1): the source, every built version, and the
    default one it opens in. An EDF/BDF recording with no stages lists its source alone; one the pipeline does not
    apply to answers 404. A caller from whom the stored digest is withheld gets 403 (``_refuse_version_surfaces``)."""
    recording, user, apply_middleware, author_view = _require_reader(request, hash, share_token)
    _refuse_version_surfaces(recording, user=user, author_view=author_view, apply_middleware=apply_middleware)
    if recording.ingested_at is None or recording.status == Recording.Status.FAILED:
        raise HttpError(409, f"Recording has no versions yet (status: {recording.status})")
    log_activity(verb="recordings.version.list", target=recording)
    listing = lifecycle.versions(recording)
    if listing is None:
        raise HttpError(404, "This recording has no versions to list.")
    return {"recording": recording.stored_name.split(".", 1)[0], **listing}


def _default_version_variants(recording, *, apply_middleware: bool) -> dict[str, str]:
    """The kept variants of *recording*'s default version, named as ``/file?version=default`` names them to the caller.

    Each key is a kept channel and its value the channel it is a variant of. Under middleware both are read through
    ``_build_serve_pipeline``, the pipeline the file is served through, so the map names the channels the caller
    receives: a linked file's labels are worked out on the way out, and its version carries them as the source had
    them. A variant whose served names cannot be worked out is left out.
    """
    listing = lifecycle.versions(recording)
    if listing is None:
        return {}
    default = next((v for v in listing["versions"] if v["version_id"] == listing["default_version"]), None)
    if default is None or default["state"] != "ready":
        return {}
    variants = {
        channel["name"]: channel["variant_of"]["channel"]
        for channel in default["channels"]
        if channel.get("variant_of", {}).get("channel")
    }
    if not variants or not apply_middleware:
        return variants
    from recordings.processors.edf import parse_edf_header, parse_signal_infos
    from recordings.processors.edf_window import read_header

    path = lifecycle.version_file(recording, default["version_id"])
    if path is None or not path.is_file():
        return {}
    try:
        header_size = read_header(path)[0].header_record_bytes
        with path.open("rb") as handle:
            raw_header = handle.read(header_size)
        served_header = _build_serve_pipeline(recording).apply_header(raw_header)
        stored = parse_signal_infos(raw_header, parse_edf_header(raw_header))
        served = parse_signal_infos(served_header, parse_edf_header(served_header))
    except Exception:
        logger.exception("Could not read the served channel names of a default version")
        return {}
    if len(stored) != len(served):
        return {}
    served_name: dict[str, str] = {}
    for before, after in zip(stored, served, strict=True):
        served_name.setdefault(before.label.strip(), after.label.strip())
    return {
        served_name[kept]: served_name[channel]
        for kept, channel in variants.items()
        if kept in served_name and channel in served_name
    }


@api.get("/{hash}/variants", response=RecordingVariantsOut)
def list_recording_variants(request, hash: str, share_token: str | None = None):
    """The kept variants of the version the recording opens in, the one ``/file?version=default`` serves.

    A stage can keep a channel as it read it beside the corrected one; the kept channel is stored as ``MISC_<n>`` and
    this names the channel it is a variant of, both as the caller's file names them. It carries no version id, so it
    is served to every reader of the recording, including those ``/versions`` refuses. A recording with no kept
    variant, no versions, or a default version that is not built answers an empty map.
    """
    recording, _user, apply_middleware, _author_view = _require_reader(request, hash, share_token)
    log_activity(
        verb="recordings.variant.list",
        target=recording,
        metadata={"apply_middleware": apply_middleware},
    )
    if recording.ingested_at is None or recording.status == Recording.Status.FAILED:
        return {"variants": {}}
    return {"variants": _default_version_variants(recording, apply_middleware=apply_middleware)}


@api.get("/{hash}/versions/{version_id}/signal")
def read_version_signal(
    request,
    hash: str,
    version_id: str,
    channels: str = Query(..., description="Comma-separated stored channel names, returned in this order."),
    start_sec: float = Query(0.0, description="Window start; an integer multiple of record_duration_sec."),
    duration_sec: float | None = Query(None, description="Window length; a multiple too. Default: to the end."),
    share_token: str | None = None,
):
    """Per-channel float32 samples of one version over a record-aligned window (``version-fetch-contract.md`` §2.2).

    Answers 202 while the version is being built, 409 when its build failed. The body is a little-endian ``uint32``
    header length, the header as UTF-8 JSON, then each channel's samples at its own rate in the order asked for.
    Only signal channels are decoded — never annotation text. A de-identifying grant reads them as the wire pass
    serves them (``read_window``'s *deidentify*): a signal whose bytes in a record are a TAL is zero there, which
    matters for a file a pass before version 11 stored, and the unit is canonical.
    Unlike the contract's draft, the response is not marked cacheable: the platform keeps every PHI-bearing response
    out of shared caches (``SecurityHeadersMiddleware``).
    """
    from recordings.processors.edf_window import WindowError, WindowTooLarge, read_header, read_window

    recording, user, apply_middleware, author_view = _require_reader(request, hash, share_token)
    # Annotated before any refusal or early answer, so a 202 poll or a 409 lands on the verb and target too.
    log_activity(
        verb="recordings.download.signal",
        target=recording,
        metadata={"version_id": version_id, "apply_middleware": apply_middleware},
    )
    _refuse_version_surfaces(recording, user=user, author_view=author_view, apply_middleware=apply_middleware)
    if recording.ingested_at is None or recording.status == Recording.Status.FAILED:
        raise HttpError(409, f"Recording has no versions yet (status: {recording.status})")
    if version_id != SOURCE_VERSION_ID and not _VERSION_ID_RE.fullmatch(version_id):
        raise HttpError(404, "Unknown version")
    listing = lifecycle.versions(recording)
    entry = None
    if listing is not None:
        entry = next((v for v in listing["versions"] if v["version_id"] == version_id), None)
    if entry is None and version_id != SOURCE_VERSION_ID:
        raise HttpError(404, "Unknown version")
    state = entry["state"] if entry is not None else "ready"
    if state == "building":
        return JsonResponse(
            {"state": "building", "version_id": version_id, "poll_after_ms": 1000, "progress": None}, status=202
        )
    if state != "ready":
        return JsonResponse({"state": state, "version_id": version_id}, status=409)
    path = (
        _servable_file(recording) if version_id == SOURCE_VERSION_ID else lifecycle.version_file(recording, version_id)
    )
    if path is None:
        raise HttpError(409, "That version is not materialised.")

    header, _infos = read_header(path)
    record = header.data_record_duration
    total = header.data_record_count
    if record <= 0:
        raise HttpError(422, "The recording has no record grid to address a window on.")
    start_record = start_sec / record
    n_records = (duration_sec / record) if duration_sec is not None else total - start_record
    if not (float(start_record).is_integer() and float(n_records).is_integer()):
        return JsonResponse(
            {
                "detail": "start_sec and duration_sec must be multiples of the record duration.",
                "record_duration_sec": record,
            },
            status=400,
        )
    names = [name.strip() for name in channels.split(",") if name.strip()]
    if not names:
        raise HttpError(400, "Name at least one channel.")
    try:
        windows = read_window(
            path,
            names,
            int(start_record),
            int(n_records),
            max_samples=_MAX_SIGNAL_SAMPLES,
            deidentify=apply_middleware,
        )
    except WindowTooLarge as exc:
        raise HttpError(400, str(exc)) from exc
    except WindowError as exc:
        return JsonResponse({"detail": str(exc), "duration_seconds": total * record}, status=400)

    log_activity(
        verb="recordings.download.signal",
        target=recording,
        metadata={"version_id": version_id, "channels": len(names), "apply_middleware": apply_middleware},
    )
    frame_header = json.dumps(
        {
            "version_id": version_id,
            "source_hash": f"sha256:{recording.stored_hash}",
            "start_sec": start_sec,
            "duration_sec": n_records * record,
            "dtype": "float32",
            "endian": "little",
            "channels": [
                {"name": w.name, "fs": w.fs, "start": w.start, "count": int(w.samples.size), "units": w.units}
                for w in windows
            ],
        }
    ).encode("utf-8")
    head = len(frame_header).to_bytes(4, "little") + frame_header
    length = len(head) + sum(window.samples.nbytes for window in windows)
    response = StreamingHttpResponse(_signal_frame(head, windows), content_type="application/octet-stream")
    response["Content-Length"] = str(length)
    response["ETag"] = f'"{version_id}:{",".join(names)}:{int(start_record)}:{int(n_records)}"'
    return response


@api.delete("/{hash}")
def delete_recording(request, hash: str):
    """Soft-delete a recording by moving it to the recycle bin.

    Sets deleted_at to the current timestamp. The recording is excluded from
    normal listings and downloads immediately. It can be restored by rolling back
    the resulting ObjectChangeLog entry via POST /api/v1/rollback/{change_id}.
    The file is permanently removed by the purge_deleted_recordings background task
    once the configured retention window (RECORDINGS_TRASH_RETENTION_DAYS) elapses.

    Author or superuser only: the purge that follows destroys the recording, which a write grant does not
    delegate (2a-14).
    """

    user = _require_auth(request)
    # Hidden before the author check, which asks no gate: a 403 would confirm a recording the caller may not see
    # (2a-03, 6a-02).
    recording = resolve_recording(hash, user)

    ensure_can_modify_object(user=user, obj=recording)

    with transaction.atomic():
        recording.deleted_at = timezone.now()
        recording.save(update_fields=["deleted_at", "modified_at"])
        log_activity(verb="recordings.trash", target=recording)

    return {"status": "ok"}


@api.patch("/{hash}", response=RecordingPatchOut)
def update_recording(request, hash: str, payload: RecordingPatchIn):
    """Update a recording's editable metadata: display name, modality and public source.

    Only fields included in the request body are updated.  The underlying
    file, the original filename, and all parsed EDF/BDF data are immutable
    — only ``display_name``, ``modality`` and ``public_source`` may be changed
    via this endpoint.

    Send ``display_name=""`` to clear the field; responses will fall back to
    the ``stored_name`` hash prefix. ``warnings`` flags a new label that looks
    like an identifier; the rename happens either way.

    Requires write access (author, superuser, or an ``AccessRight`` row with
    ``can_write=True``).
    """
    user = _require_auth(request)
    # Hidden before the write check: can_write_object asks no gate, and a 403 or a 200 would confirm a recording
    # the caller may not see (2a-03, 6a-02).
    recording = resolve_recording(hash, user)

    ensure_can_write_object(user=user, obj=recording)

    fields_updated: list[str] = []
    if payload.display_name is not None:
        normalized = payload.display_name.strip()
        # An empty string clears the field — responses fall back to the
        # hash-prefix default in _resolve_display_name.
        recording.display_name = normalized or None
        fields_updated.append("display_name")
    if payload.modality is not None:
        declared = payload.modality.strip().lower()
        # Only a change is validated: a value the channel vote stored stays saveable, because
        # the edit dialog sends the field back whether or not it was touched.
        if declared != recording.modality:
            try:
                declared = normalise_modality(declared)
                if recording.storage == recording.Storage.LINKED and PSG in (declared, recording.modality):
                    # Its labels were worked out at import from this value, and the file holds no others.
                    raise ModalityError("A linked recording cannot change to or from a polysomnography.")
                ensure_declared_names_keep(recording.modality, declared)
                if declared == PSG:
                    changed = linked_file_change(recording)
                    if changed:
                        raise ModalityError(changed)
                    ensure_continuous_file(Path(recording.file_path))
            except ModalityError as exc:
                raise HttpError(400, str(exc))
        recording.modality = declared
        fields_updated.append("modality")
    if payload.public_source is not None:
        try:
            recording.public_source = normalise_public_source(payload.public_source)
        except ValueError as exc:
            raise HttpError(400, str(exc))
        fields_updated.append("public_source")

    with transaction.atomic():
        recording.save(update_fields=fields_updated + ["modified_at"])
        log_activity(
            verb="recordings.update",
            target=recording,
            metadata={"fields_updated": fields_updated},
        )

    # Warnings are for the labels being written, so a modality-only patch
    # reports nothing about a label it did not touch. ``public_source`` is served
    # to every reader as typed, so it is checked as a display name is.
    written_labels = {}
    if payload.display_name is not None:
        written_labels["display_name"] = recording.display_name
    if payload.public_source is not None:
        written_labels["public_source"] = recording.public_source
    label_warnings = name_warnings(**written_labels)
    return {
        **_build_recording_out(recording, _recording_meta_by_pk(recording), user=user),
        "warnings": label_warnings,
    }


def _require_access_manager(request, hash: str):
    """Resolve a recording the caller may manage access on, or raise.

    Mirrors the collection and dataset rule: the data owner decides, where owner
    means ``can_modify_object`` (author or superuser) or the holder of a
    ``can_share`` grant that stands. Deliberately *not* staff — who may see a recording is
    the author's call, not an operator's, and an account administrator with no
    grant of their own has no business reading the guest list.

    A FAILED recording answers 404 to everyone but its author and superusers,
    per the FAILED-hidden rule; the access list would otherwise disclose that a
    failed upload exists.
    """
    user = _require_auth(request)
    recording = resolve_recording(hash, user)

    if can_modify_object(user=user, obj=recording):
        return user, recording

    # A share row stands only while whoever gave it may still share the recording (conferrable_rights).
    if not conferrable_rights(user, recording).can_share:
        raise HttpError(403, "You do not have permission to manage access for this recording")
    return user, recording


@api.get("/{hash}/access/", response=list[AccessRightOut])
def list_recording_access(request, hash: str):
    """List the access rights granted on a recording.

    Includes share-token rows. A token's value is served only to a caller who
    could have conferred the row (``epicurrents.share_tokens``): the author and
    superusers see every link, a delegated sharer only those within their own
    terms, so one who reads de-identified is not handed a raw link (2b-02).
    """
    user, recording = _require_access_manager(request, hash)
    caller_rights = conferrable_rights(user, recording)
    recording_ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
    rights = list(
        AccessRight.objects.filter(content_type=recording_ct, object_id=str(recording.pk))
        .select_related("access_target", "access_target_group")
        .order_by("id")
    )
    # A grant a workflow holds is its own to show and revoke: a review claim names the reviewer, and the
    # recording's author is the one reader that name is withheld from.
    held = held_grant_ids(rights)
    rights = [right for right in rights if right.pk not in held]
    log_activity(
        verb="recordings.access.list",
        target=recording,
        metadata={"returned_count": len(rights)},
    )
    return [
        access_right_out(right, rights=caller_rights, assessment_visible=assessment_visible(right, user, recording))
        for right in rights
    ]


@api.patch("/{hash}/access/{right_id}/", response=AccessRightOut)
def assess_recording_access(request, hash: str, right_id: int, payload: AssessmentIn):
    """Record, update or clear the sharer's contextual assessment on a grant.

    The one editable part of a recording grant. Requires the same authority as
    managing access, and then the row's giver, the recording's author or a
    superuser: the assessment is the sharer's record, and a delegated sharer
    edits their own grants only. Both fields or neither; an empty pair clears.
    """
    user, recording = _require_access_manager(request, hash)
    recording_ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)

    right = (
        AccessRight.objects.filter(pk=right_id, content_type=recording_ct, object_id=str(recording.pk))
        .select_related("access_target", "access_target_group")
        .first()
    )
    if right is None or held_grant_ids([right]):
        raise HttpError(404, "Access right not found")
    ensure_can_assess(request, user, recording, right, object_label="recording")

    apply_assessment(right, payload)
    with transaction.atomic():
        right.save(update_fields=["assessment_reference", "assessment_date", "modified_at"])
        log_activity(
            verb="recordings.access.assess",
            target=right,
            metadata={"assessed": bool(right.assessment_reference)},
        )
    return access_right_out(right, rights=conferrable_rights(user, recording), assessment_visible=True)


@api.delete("/{hash}/access/{right_id}/", response=dict)
def revoke_recording_access(request, hash: str, right_id: int):
    """Revoke one access right on a recording.

    Refuses to revoke the grant that targets the recording's own author. Reading
    a recording resolves through ``AccessRight`` with no author fast-path — only
    superusers get one — so the author reads their own upload solely by virtue of
    the self-grant written at upload time. Deleting it would leave them able to
    rename and delete the recording (``can_modify_object`` *does* check author)
    while unable to read or download it, and with no endpoint that creates a
    grant there would be no way back.
    """
    user, recording = _require_access_manager(request, hash)
    recording_ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)

    right = AccessRight.objects.filter(
        pk=right_id,
        content_type=recording_ct,
        object_id=str(recording.pk),
    ).first()
    if right is None or held_grant_ids([right]):
        raise HttpError(404, "Access right not found")

    if right.access_target_id is not None and right.access_target_id == recording.author_id:
        raise HttpError(
            409,
            "This grant is what gives the recording's author read access to it. Revoking it would leave the "
            "author unable to read their own recording, with no way to restore the grant.",
        )
    target_kind = (
        "user"
        if right.access_target_id is not None
        else "group"
        if right.access_target_group_id is not None
        else "share_token"
        if right.public_share_token
        else "federated_peer"
    )
    with transaction.atomic():
        # A delegate does not widen their own terms by revoking a row that keeps them de-identified.
        ensure_can_revoke(request, user, recording, right, conferrable_rights(user, recording))
        log_activity(
            verb="recordings.access.revoke",
            target=recording,
            metadata={"target_kind": target_kind},
        )
        right.delete()
    return {"status": "ok"}


# ── Validating submissions to a submission pool ──────────────────────────────
#
# The pooled counterpart of /upload. A contributor lists the open pools whose
# group they belong to, then adds files one request at a time; each is checked
# against the pool's ingest profile in memory and is written nowhere unless the
# gate passes (recordings/submissions.py). An accepted file is recorded on the
# contributor's ledger for the pool, which the server creates with their first
# accepted file and never names to them. Every accepted request audits against
# the ledger and every refusal against the pool, never a recording: the
# recordings are created later by the pooled ingest task under the system user,
# in random order across ledgers, and carry no reference back.


class SubmissionProfileOut(Schema):
    """The public shape of an ingest profile: every value the gate checks a submission against."""

    key: str
    channels: list[str]
    sampling_rate: float | None
    physical_unit: str | None
    physical_min: float | None
    physical_max: float | None
    digital_min: int | None
    digital_max: int | None
    durations_seconds: list[float]
    required_sidecar_keys: list[str]
    forbidden_sidecar_keys: list[str]
    min_recording_age_months: int | None
    # The exact value a contributor's sidecar carries under ``attestation``; null where the profile sets no embargo.
    attestation: dict | None


class SubmissionSubjectFieldOut(Schema):
    """One field of a pool's subject schema, which a sidecar's ``subject_fields`` key is checked against."""

    key: str
    label: str
    choices: list[str]


class SubmissionPoolOut(Schema):
    """An open pool the caller may submit to, with the profile a file is prepared against and its subject fields."""

    dataset_hash: str
    name: str
    profile: SubmissionProfileOut
    subject_fields: list[SubmissionSubjectFieldOut]


class SubmissionViolationOut(Schema):
    """One reason a submission was refused."""

    code: str
    message: str


class SubmissionRejectedOut(Schema):
    """The gate's answer to a refused file. Nothing was written."""

    accepted: bool = False
    violations: list[SubmissionViolationOut]


class SubmissionAcceptedOut(Schema):
    """The gate's answer to an accepted file: it now waits in the spool for the pooled run."""

    accepted: bool = True


def _get_submission_pool(user, identifier: str):
    """Resolve a pool the caller may submit to by its dataset hash, or 404.

    A dataset that exists but is not open to the caller reads as absent, so the endpoint does not tell a
    non-member which datasets are pools.
    """
    from library.models import Dataset
    from recordings.submissions import can_submit_to_dataset

    value = (identifier or "").strip()
    dataset = None
    if len(value) == 32 and value.isalnum():
        dataset = Dataset.objects.filter(deleted_at__isnull=True, object_hash=value.upper()).first()
    if dataset is None or not can_submit_to_dataset(user, dataset):
        raise HttpError(404, "Submission pool not found")
    return dataset


@api.get("/submissions/profiles", response=list[SubmissionProfileOut])
def list_submission_profiles(request):
    """Every ingest profile this deployment registers, for choosing one when configuring a pool."""
    from recordings.submissions import public_profile, registered_ingest_profiles

    _require_auth(request)
    profiles = [public_profile(profile) for profile in registered_ingest_profiles()]
    log_activity(verb="recordings.submission.profile.list", metadata={"returned_count": len(profiles)})
    return profiles


@api.get("/submissions/pools", response=list[SubmissionPoolOut])
def list_submission_pools(request):
    """The open pools the caller may submit to, each with its published profile, ordered by name.

    A pool whose profile this deployment no longer registers is left out: nothing sent to it could pass.
    """
    from library.models import Dataset
    from library.subjects import schema_of
    from recordings.submissions import get_ingest_profile, public_profile

    user = _require_auth(request)
    candidates = Dataset.objects.filter(
        deleted_at__isnull=True,
        release_gated=True,
        submissions_open=True,
        submission_group__in=user.groups.all(),
    ).exclude(submission_profile="")
    pools = []
    for dataset in candidates.order_by("name", "pk"):
        profile = get_ingest_profile(dataset.submission_profile)
        if profile is None:
            continue
        pools.append(
            {
                "dataset_hash": dataset.object_hash,
                "name": dataset.name,
                "profile": public_profile(profile),
                "subject_fields": schema_of(dataset),
            }
        )
    log_activity(verb="recordings.submission.pool.list", metadata={"returned_count": len(pools)})
    return pools


@api.post(
    "/submissions/pools/{dataset_hash}/files",
    response={202: SubmissionAcceptedOut, 422: SubmissionRejectedOut},
)
def submit_file(
    request,
    dataset_hash: str,
    file: UploadedFile = File(...),
    sidecar: UploadedFile = File(...),
):
    """Submit one prepared recording with its sidecar to a pool.

    Both parts are read into memory under ``RECORDINGS_SUBMISSION_MAX_SIZE`` and checked
    against the pool's ingest profile. A file that fails answers 422 with every violation
    and writes nothing: no row, no file, and an audit row against the pool carrying the
    violation codes and their count, never a message. An accepted file is written to the
    spool with a random name (the client filename is not kept), recorded on the caller's
    ledger for the pool, created now if this is their first accepted file, and waits for
    the pooled ingest run.

    The pool must be open and the caller in its group at the time of the request: a
    membership withdrawn or intake closed since answers as though the pool did not exist.
    """
    from recordings.submissions import (
        PoolUnavailable,
        SubmissionRefused,
        Violation,
        accept_submission,
        get_ingest_profile,
        parse_sidecar,
        validate_file,
    )

    user = _require_auth(request)
    dataset = _get_submission_pool(user, dataset_hash)
    profile = get_ingest_profile(dataset.submission_profile)
    if profile is None:
        raise HttpError(409, "The pool's ingest profile is no longer registered")

    max_size = getattr(settings, "RECORDINGS_SUBMISSION_MAX_SIZE", 64 * 1024 * 1024)
    if file.size > max_size or sidecar.size > max_size:
        raise HttpError(413, f"A submission exceeds the maximum size ({max_size // (1024 * 1024)} MB).")
    extension = Path(file.name or "").suffix.lower()
    if extension not in _EDF_EXTENSIONS:
        supported = ", ".join(sorted(_EDF_EXTENSIONS))
        raise HttpError(400, f"A submission must be one of {supported}; converters do not apply on this path.")

    data = file.read()
    try:
        sidecar_document = parse_sidecar(sidecar.read())
    except ValueError:  # UnicodeDecodeError, malformed JSON, NaN / Infinity, nesting past the parser
        violations = validate_file(profile, data)
        violations.append(Violation("sidecar_shape", "The sidecar is not valid JSON."))
    else:
        try:
            # One transaction with the audit row, so an acceptance is never committed without it; bytes left
            # by a rollback here have no row, and the spool sweep removes them.
            with transaction.atomic():
                accepted = accept_submission(dataset, user, sidecar=sidecar_document, data=data, extension=extension)
                log_activity(
                    verb="recordings.submission.file.accept",
                    target=accepted.ledger,
                    metadata={"ledger_created": accepted.ledger_created},
                )
        except SubmissionRefused as refused:
            violations = refused.violations
        except PoolUnavailable:
            # A dissolve, a closed intake or a withdrawn membership that committed since the check above.
            raise HttpError(404, "Submission pool not found") from None
        else:
            return 202, {"accepted": True}
    rows = [{"code": v.code, "message": v.message} for v in violations]
    # Against the pool rather than the ledger: a refusal writes nothing, and a
    # contributor's first file may be refused before any ledger exists.
    log_activity(
        verb="recordings.submission.file.reject",
        target=dataset,
        metadata={
            "violation_count": len(rows),
            "violation_codes": sorted({row["code"] for row in rows}),
        },
    )
    return 422, {"accepted": False, "violations": rows}


# Aliases for the helpers ``recordings.lookup`` replaced, kept for one minor release because project repositories
# import them (the cross-cutting rules once named ``_hidden_for_caller``). Removed in 0.5; call ``recordings.lookup``.
def _failed_hidden_for_caller(recording, user, fed) -> bool:
    """Deprecated alias of :func:`recordings.lookup.failed_hidden_from`."""
    return failed_hidden_from(recording, user, fed)


def _hidden_for_caller(recording, user, fed, share_token: str | None = None) -> bool:
    """Deprecated alias of :func:`recordings.lookup.recording_hidden_from`."""
    return recording_hidden_from(recording, user, fed, share_token)


def _resolve_recording_by_hash(hash: str):
    """Deprecated: the live recording whose hash is *hash*, without the hiding rule; 400 for a non-hash, else 404.

    Use :func:`recordings.lookup.resolve_recording`, which also hides what the caller may not see.
    """
    if normalise_recording_hash(hash) is None:
        raise HttpError(400, "Invalid recording hash. Use 32 alphanumeric characters.")
    recording = find_recording(hash)
    if recording is None:
        raise HttpError(404, "Recording not found")
    return recording
