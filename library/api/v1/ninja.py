"""Library API v1 — Collections, Datasets, and Tags with generic item membership.

Endpoints
---------
Collections
    POST   /collections/                     Create a collection.
    GET    /collections/                     List collections (root or children of parent).
    GET    /collections/{id}/                Retrieve a collection.
    PATCH  /collections/{id}/                Update name, description, or parent.
    DELETE /collections/{id}/                Soft-delete a collection.
    GET    /collections/{id}/items/          List items in the collection.
    POST   /collections/{id}/items/          Add an object to the collection.
    DELETE /collections/{id}/items/{iid}/   Remove an item from the collection.
    POST   /collections/{id}/export/         Export the subtree into a new dataset.

Datasets
    POST   /datasets/                        Create a dataset.
    GET    /datasets/                        List datasets.
    GET    /datasets/{id}/                   Retrieve a dataset.
    PATCH  /datasets/{id}/                   Update name, description, viewer config, licence.
    DELETE /datasets/{id}/                   Soft-delete a dataset.
    GET    /datasets/{id}/items/             List items in the dataset.
    POST   /datasets/{id}/items/             Add an object to the dataset.
    DELETE /datasets/{id}/items/{iid}/      Remove an item from the dataset.
    POST   /datasets/{id}/items/{iid}/move   Place an item in a folder (or the root).
    POST   /datasets/{id}/items/{iid}/order  Move an item within its folder's manual order, or take it out.
    GET   /datasets/{id}/folders/           List the folder tree.
    POST   /datasets/{id}/folders/           Create a folder.
    PATCH  /datasets/{id}/folders/{fid}/     Rename, move, or reposition a folder.
    DELETE /datasets/{id}/folders/{fid}/     Delete a folder (items fall to the root).
    GET    /datasets/{id}/access/            List access rights.
    POST   /datasets/{id}/access/            Grant an access right.
    DELETE /datasets/{id}/access/{rid}/     Revoke an access right.
    GET    /datasets/{id}/public-listing/    The dataset's public listing and why it is not listed.
    PUT    /datasets/{id}/public-listing/    List the dataset publicly through one of its share tokens.
    DELETE /datasets/{id}/public-listing/    Take the dataset off the public listing.
    GET    /public-datasets/                 The public dataset listing; needs no account.
    POST   /datasets/{id}/tags/{tid}/      Tag every member matching the browser filters.
    DELETE /datasets/{id}/tags/{tid}/        Untag every member matching the browser filters.
    POST   /datasets/{id}/snapshots/         Seal current membership (create-only).
    GET    /datasets/{id}/snapshots/         List snapshots, newest first.
    GET    /datasets/snapshots/{hash}/       One snapshot, manifest included.

Tags
    GET    /tags/                            List tags (root or children of parent).
    POST   /tags/                            Create a tag.
    GET    /tags/{id}/                       Retrieve a tag.
    PATCH  /tags/{id}/                       Update a tag.
    DELETE /tags/{id}/                       Delete a tag.
    GET    /tags/{id}/items/                 List tagged items (optionally with descendants).
    POST   /tags/{id}/items/                 Tag an object.
    DELETE /tags/{id}/items/                 Untag an object named by content type and identifier.
    DELETE /tags/{id}/items/{iid}/          Untag by tagged-item id.
    GET    /recording-tags/                  The tags on recordings named by hash.
"""

import hashlib
import json
from datetime import UTC, date, datetime
from itertools import islice
from typing import Any, Literal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from ninja import NinjaAPI, Query, Schema
from ninja.errors import HttpError

from activity.audit import log_activity
from epicurrents.api.schemas import AccessRightOut, AssessmentIn, access_right_out, apply_assessment, assessment_values
from epicurrents.assessment import assessment_visible, ensure_can_assess
from epicurrents.auth import enforce_session_csrf
from epicurrents.granting import (
    conferrable_rights,
    ensure_can_confer,
    ensure_can_manage_access,
    ensure_can_revoke,
    expiry_or_400,
    share_refusal,
)
from epicurrents.listings import iter_readable, narrow_to_candidates, read_page, readable_keys
from epicurrents.models import AccessRight
from epicurrents.parsers import JSONParser
from epicurrents.permissions import can_modify_object, is_integer_key
from epicurrents.security_log import log_security_event
from epicurrents.share_tokens import CLIENT_TOKEN_REFUSED, new_share_token
from epicurrents.text_hygiene import NameWarningOut, name_warnings
from library import pools
from library.item_access import narrow_to_read_candidates, readable_item_refs, user_can_read_item
from library.models import (
    Collection,
    CollectionItem,
    Dataset,
    DatasetFolder,
    DatasetItem,
    DatasetMeta,
    DatasetSnapshot,
    Tag,
    TaggedItem,
    month_start,
)
from library.permissions import (
    ensure_can_read_collection,
    ensure_can_write_collection,
)
from library.tag_scope import can_create_tag, tag_reachable, tags_on_objects, visible_tag_ids
from user.dedicated_groups import dedicated_group

api = NinjaAPI(
    title="Library API",
    version="1",
    urls_namespace="library-api-v1",
    docs_url=settings.API_DOCS_URL,
    openapi_url=settings.API_OPENAPI_URL,
    parser=JSONParser(),
)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class CollectionIn(Schema):
    """Payload for creating a collection."""

    name: str
    description: str = ""
    parent_id: int | None = None


class DatasetIn(Schema):
    """Payload for creating a dataset with an initial set of recordings."""

    name: str
    description: str = ""
    recording_hashes: list[str] = []


class CollectionPatchIn(Schema):
    """Payload for partial update of a collection."""

    name: str | None = None
    description: str | None = None
    parent_id: int | None = None
    # Datasets only — per-dataset viewer-config overrides. Ignored for collections.
    viewer_config: dict | None = None
    # Datasets only — the DatasetMeta licence pair. Ignored for collections;
    # empty string clears a previously declared value.
    license_spdx: str | None = None
    license_url: str | None = None
    # Datasets only — release gating (library/release.py). The author or a
    # superuser may change it; turning it off publishes every unreleased member.
    # A submission pool's gate is its configuration's (library/pools.py).
    release_gated: bool | None = None
    # Datasets only — load every member in the viewer when the dataset is opened. Refused above
    # LIBRARY_DATASET_PRELOAD_LIMIT members.
    preload_members: bool | None = None


class CollectionOut(Schema):
    """Collection response."""

    # Null for a dataset read through a share token without an account: the key would let a token find its dataset.
    id: int | None
    name: str
    description: str
    parent_id: int | None
    # Null for a dataset read through a share token without an account, whose reader may be anyone.
    author_id: int | None
    created_at: datetime
    modified_at: datetime
    deleted_at: datetime | None = None
    # Per-dataset viewer-config overrides; always empty for collections.
    viewer_config: dict = {}
    # Datasets only — opaque public identifier; null for collections.
    object_hash: str | None = None
    # Datasets only — the DatasetMeta licence pair; null for collections and
    # for datasets with nothing declared.
    license_spdx: str | None = None
    license_url: str | None = None
    # Datasets only — members are hidden until a release run publishes them.
    release_gated: bool = False
    # Datasets only — the viewer loads every member when the dataset is opened.
    preload_members: bool = False


class CollectionWriteOut(CollectionOut):
    """A create or update response: the collection or dataset plus free-text warnings.

    ``warnings`` names each of ``name`` and ``description`` that looks like an
    identifier (see ``epicurrents.text_hygiene``). The write has happened
    regardless; the client surfaces the warning against the field.
    """

    warnings: list[NameWarningOut] = []


class CollectionItemIn(Schema):
    """An object to add to a collection or a dataset, or to tag.

    ``object_id`` is the public hash of a recording, a media file or a registered member type, and never its primary
    key; an object of a type without a hash is named by its primary key as a string (``_resolve_item_object_id``).
    """

    content_type_id: int
    object_id: str


class MoveCollectionItemIn(Schema):
    """Payload for moving an item to a different collection."""

    target_collection_id: int


class TagChipOut(Schema):
    """A tag as a row shows it: its id, its name and whether it is curated."""

    id: int
    name: str
    curated: bool


class RecordingTagsOut(Schema):
    """The tags on one recording, named by its hash, in display order."""

    hash: str
    tags: list[TagChipOut]


class DatasetBrowseRowOut(Schema):
    """One recording of a dataset as the dataset browser shows it.

    The ingest metadata a reader chooses recordings by, nothing author-private and no sequential id:
    ``hash`` names the recording. ``display_name`` is the grantee-visible name for every caller, the
    author included, so the table reads the same to everyone it is shared with. ``file_extension`` is the
    stored file's, as ``RecordingOut`` serves it, which with ``modality`` names the viewer importer that opens it. ``created_at`` is the
    date the recording surfaces serve this caller: exact for its author and superusers, otherwise a
    released gated member's release month or the first of its upload month. The metadata columns are
    null until ingest has written them. ``channel_count`` and the sampling rates count signal channels
    only, never an annotation channel. ``subject`` maps each subject field the caller is shown to the
    member's value, a key without a value absent (``library.subjects``). ``tags`` are at most three of the
    tags on the recording, curated first, then the caller's own, then the rest, and ``tag_count`` counts them all
    (``library.tag_scope.tags_on_objects``); a share-token caller without an account gets none, as on the tag endpoints.
    """

    hash: str
    display_name: str
    modality: str
    file_extension: str
    public_source: str
    created_at: datetime
    duration: float | None
    channel_count: int | None
    sampling_rate_max: float | None
    sampling_rate_min: float | None
    channel_layout: str | None
    deidentification_version: int | None
    subject: dict[str, str | float]
    tags: list[TagChipOut]
    tag_count: int


class SubjectFieldOut(Schema):
    """One field of a dataset's subject schema: its key, its label, its type, its choices in declared order (none for
    a number field), and whether a reader who does not manage a release-gated dataset is shown it."""

    key: str
    label: str
    type: Literal["choice", "number"] = "choice"
    choices: list[str] = []
    displayed: bool = False


class FacetValueOut(Schema):
    """One value of a browser facet and how many members it would match."""

    value: str
    count: int


class TagFacetOut(Schema):
    """One tag of the browser's tag facet and how many matching members carry it."""

    id: int
    name: str
    curated: bool
    count: int


class RangeFacetOut(Schema):
    """A shown number field's facet: the lowest and highest value among the members that would match, and how many
    of them carry a value; ``min`` and ``max`` are null when none does."""

    min: float | None
    max: float | None
    count: int


class DatasetFacetsOut(Schema):
    """The browser's facets: the modalities present, each shown subject field's choices by key, each shown number
    field's range by key, and the tags."""

    modality: list[FacetValueOut]
    subject: dict[str, list[FacetValueOut]]
    ranges: dict[str, RangeFacetOut]
    tags: list[TagFacetOut]


class DatasetBrowseOut(Schema):
    """A page of the dataset browser, with the number of matching rows across every page and the subject fields shown."""

    count: int
    subject_fields: list[SubjectFieldOut]
    facets: DatasetFacetsOut
    items: list[DatasetBrowseRowOut]


class SubjectSchemaIn(Schema):
    """A dataset's whole subject schema, replacing the one it has; validated by ``library.subjects``."""

    fields: list


class SubjectSchemaOut(Schema):
    """A dataset's subject schema as the caller is shown it."""

    fields: list[SubjectFieldOut]


class SubjectSchemaWriteOut(SubjectSchemaOut):
    """A schema write response, with a warning for each label or choice that looks like an identifier."""

    warnings: list[NameWarningOut] = []


class MemberSubjectIn(Schema):
    """Subject values to set on a member, each a choice of its field or a number for a number field, or ``null`` to
    clear it; other keys are kept."""

    values: dict


class MemberSubjectOut(Schema):
    """A member's subject values after the write."""

    values: dict[str, str | float]


class CollectionItemOut(Schema):
    """Collection item response.

    ``object_name`` and ``object_hash`` are populated for known content types
    (``recordings.Recording`` and ``media.MediaFile`` today) so the frontend
    can display a human-readable label and navigate to the object without
    knowing its internal primary key.

    ``object_type`` is the lowercased model name — frontends dispatch on it
    to pick the right row component (e.g. ``"recording"`` vs ``"mediafile"``).

    ``media_type``, ``file_extension``, and ``is_supported`` are populated
    only for ``media.MediaFile`` items: ``is_supported`` reflects whether
    the file's extension is in the live ``MEDIA_ALLOWED_UPLOAD_EXTENSIONS``,
    so the frontend can grey out items the current project can no longer
    open without hiding them from the list.

    ``id`` is sequential, the item id in add order, so a dataset serves it only to a caller who can act on the row
    with it: the dataset's managers, who are its author, superusers and the holders of a write grant on it. Every
    other reader of a dataset, gated or not, gets it as null, and so does anyone but a superuser or a manager of
    its pool for a pooled recording. The member's own primary key is served to nobody; ``object_hash`` names the
    member to everyone. A collection is read by its author only.

    ``platform_pass`` is set for a registered member type that declares one: the pass the platform applied to the
    member's stored content, or ``"none"`` for content stored as uploaded. A record of what was done, as on the
    attachments listing, and never an assurance about the content.
    """

    id: int | None
    content_type_id: int
    platform_pass: str | None = None
    added_at: datetime
    # Dataset items only — the containing folder, or null for the dataset root.
    folder_id: int | None = None
    # Dataset items only — the month the item was published by a release run
    # of a release-gated dataset; null in other datasets and for unreleased
    # members, which only the dataset's managers are listed.
    release_month: datetime | None = None
    object_name: str | None = None
    object_hash: str | None = None
    object_type: str | None = None
    media_type: str | None = None
    file_extension: str | None = None
    is_supported: bool | None = None


class DatasetItemOut(CollectionItemOut):
    """Dataset item response: a collection item's row plus the member's place in the manual order.

    ``position`` is the member's place among the arranged members of its folder, null for an unsorted one. It is
    served where ``id`` is, to a caller who can act on the row, and null to every other reader: the order of the
    listing already tells a reader what was arranged, and the number would add how many members stand ahead of a
    row, the unreleased ones of a gated dataset included.
    """

    position: int | None = None


class BulkRenameRecordingsIn(Schema):
    """Payload for the per-collection recording bulk-rename action."""

    prefix: str = "Recording"


class BulkRenameRecordingsOut(Schema):
    """Result of the per-collection recording bulk-rename action.

    ``warnings`` covers the prefix, since every renamed recording carries it.
    """

    renamed: int
    skipped: int
    warnings: list[NameWarningOut] = []


class GrantAccessIn(Schema):
    """Payload for granting an access right on a collection or dataset.

    ``assessment_reference`` and ``assessment_date`` record the sharer's contextual
    assessment for the grant where one already exists; both or neither.
    """

    access_target_id: int | None = None
    access_target_group_id: int | None = None
    # A share link: the server generates the token and returns it on the new row.
    share_link: bool = False
    # Refused when sent: tokens are never chosen by a client (epicurrents.share_tokens).
    public_share_token: str | None = None
    can_read: bool = True
    can_write: bool = False
    can_share: bool = False
    can_annotate: bool = False
    apply_middleware: bool = True
    expires_at: datetime | None = None
    assessment_reference: str = ""
    assessment_date: date | None = None


class TagIn(Schema):
    """Payload for creating a tag."""

    name: str
    description: str = ""
    parent_id: int | None = None


class TagPatchIn(Schema):
    """Payload for partial update of a tag."""

    name: str | None = None
    description: str | None = None
    parent_id: int | None = None


class TagOut(Schema):
    """Tag response.

    ``curated`` is stamped at creation from the author's staff flag and decides
    whether the tag is listed to everyone or only to those who can reach it.
    """

    id: int
    name: str
    description: str
    parent_id: int | None
    author_id: int
    curated: bool = False
    created_at: datetime
    modified_at: datetime


class TagWriteOut(TagOut):
    """A tag create or update response plus free-text warnings for ``name`` and ``description``."""

    warnings: list[NameWarningOut] = []


class TaggedItemOut(Schema):
    """Tagged item response.

    ``id`` is sequential and is served to a superuser, to the author of the tagged object and, for a pooled
    recording, to a manager of its pool; every other caller gets it as null and addresses the row by
    ``object_hash``, which ``DELETE /tags/{id}/items/`` takes. ``object_hash`` names a recording, a media file or a
    member of a registered type whoever is listed it; null for other types. The tagged object's own primary key is
    served to nobody.
    """

    id: int | None
    tag_id: int
    content_type_id: int
    object_hash: str | None = None
    tagged_at: datetime


class DatasetTagBatchOut(Schema):
    """The outcome of tagging or untagging the members a browser query matches.

    ``matched`` members the caller can read pass the filters; of those, ``changed`` were tagged or untagged,
    ``unchanged`` already were, and ``skipped`` the caller may not tag or untag.
    """

    matched: int
    changed: int
    unchanged: int
    skipped: int


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _require_auth(request):
    """Return authenticated user or raise 401."""
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        raise HttpError(401, "Authentication credentials were not provided")
    enforce_session_csrf(request)
    return user


def _get_active_collection(collection_id: int) -> Collection:
    """Return active (non-deleted) collection or raise 404."""
    collection = Collection.objects.filter(pk=collection_id, deleted_at__isnull=True).first()
    if collection is None:
        raise HttpError(404, "Collection not found")
    return collection


def _subtree_collection_ids(root_id: int) -> set[int]:
    """Return the ids of *root_id* and every collection beneath it in the tree."""
    ids = {root_id}
    frontier = [root_id]
    while frontier:
        children = list(Collection.objects.filter(parent_id__in=frontier).values_list("pk", flat=True))
        frontier = [pk for pk in children if pk not in ids]
        ids.update(frontier)
    return ids


def _resolve_parent(parent_id: int | None, user) -> Collection | None:
    """Validate and return parent collection, or None for root."""
    if parent_id is None:
        return None
    parent = Collection.objects.filter(pk=parent_id, deleted_at__isnull=True).first()
    if parent is None:
        raise HttpError(404, f"Parent collection {parent_id} not found")
    # Collections are author-private: only the parent's author or a superuser
    # may place children in it.
    is_author = parent.author_id == getattr(user, "pk", None)
    if not is_author and not getattr(user, "is_superuser", False):
        ensure_can_read_collection(user=user, collection=parent)
    return parent


def _resolve_media_object_id(object_id: str) -> str:
    """The primary key string of the live media file whose ``content_hash`` is *object_id*: 400 for a malformed
    value, 404 for one that names no live media file.

    The hash only, as for a recording: a media file's sequential key was an existence oracle (6a-01).
    """
    from media.models import MediaFile

    # Treat as a content_hash (case-insensitive hex).
    normalized = object_id.strip().upper()
    if not normalized or not normalized.isalnum():
        raise HttpError(400, "Invalid media identifier (expected content hash)")

    # Exact match, same as media's _get_media_or_404: values are written upper-case and normalised here.
    media = MediaFile.objects.filter(content_hash=normalized, deleted_at__isnull=True).only("id").first()
    if media is None:
        raise HttpError(404, "Media file not found")
    return str(media.pk)


def _resolve_recording_object_id(object_id: str) -> str:
    """The primary key string of the live recording whose hash is *object_id*: 400 for a value that is not a hash, 404
    for one that names no live recording.

    A recording is named by its hash only (``recordings.lookup.find_recording``). Its primary key was accepted too, and
    keys are sequential, so walking them told any signed-in user how many recordings exist, their order and which
    failed (6a-01). Whether the caller may see the recording is decided by ``_check_item_readable``.
    """
    from recordings.lookup import find_recording, normalise_recording_hash

    if normalise_recording_hash(object_id) is None:
        raise HttpError(400, "Invalid recording identifier (expected 32-char hash)")
    recording = find_recording(object_id)
    if recording is None:
        raise HttpError(404, "Recording not found")
    return str(recording.pk)


def _resolve_item_object_id(ct: ContentType, object_id: str) -> str:
    """The primary key string an item payload's *object_id* names: a recording's, a media file's or a registered
    type's hash resolved (``library.item_types``), any other type's taken as given. The three hashed types are named by
    their hash alone; a type without a hash is named by key, and ``_check_item_readable`` answers its missing and
    unreadable rows with the same 404."""
    from library.item_types import item_type_for, resolve_hash

    if ct.app_label == "recordings" and ct.model == "recording":
        return _resolve_recording_object_id(object_id)
    if ct.app_label == "media" and ct.model == "mediafile":
        return _resolve_media_object_id(object_id)
    item_type = item_type_for(ct)
    if item_type is not None:
        # The hash only, never the primary key: a caller posting integers would read 404 against 403 as which keys
        # are live, which gives away how many objects of the type exist and the order they arrived in.
        resolved = resolve_hash(item_type, object_id)
        if resolved is None:
            raise HttpError(404, "Object not found")
        return resolved
    return object_id


def _tag_target(user, ct: ContentType, object_id: str) -> str:
    """The primary key string of the object a tag write names, or 404 alike for one that does not exist and one the
    caller cannot read, so a tag endpoint answers nothing about an object the caller could not already see.

    A malformed identifier is still 400: that is the shape of the request, not a fact about any object.
    """
    try:
        resolved = _resolve_item_object_id(ct, object_id)
    except HttpError as exc:
        if exc.status_code != 404:
            raise
        resolved = None
    if resolved is None or not user_can_read_item(user, ct, resolved):
        raise HttpError(404, "Object not found")
    return resolved


#: The key a row under construction carries its member's primary key by. Neither response schema has the field, so
#: it is never serialised: the member's sequential key is served to nobody, and ``object_hash`` names the member.
MEMBER_PK = "_object_id"


def _object_hashes(rows: list[dict]) -> dict[tuple[int, str], str]:
    """The public hash of each recording and media file among *rows*, keyed by content type id and primary key."""
    from django.apps import apps

    from recordings.models import Recording

    found: dict[tuple[int, str], str] = {}
    recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
    recording_pks = {row[MEMBER_PK] for row in rows if row["content_type_id"] == recording_ct.pk}
    recording_pks = {pk for pk in recording_pks if pk and is_integer_key(pk)}
    for pk, stored_name in Recording.objects.filter(pk__in=recording_pks).values_list("pk", "stored_name"):
        found[(recording_ct.pk, str(pk))] = stored_name.split(".", 1)[0]
    if apps.is_installed("media"):
        from media.models import MediaFile

        media_ct = ContentType.objects.get_for_model(MediaFile, for_concrete_model=False)
        media_pks = {row[MEMBER_PK] for row in rows if row["content_type_id"] == media_ct.pk}
        media_pks = {pk for pk in media_pks if pk and is_integer_key(pk)}
        for pk, content_hash in MediaFile.objects.filter(pk__in=media_pks).values_list("pk", "content_hash"):
            found[(media_ct.pk, str(pk))] = content_hash
    from library.item_types import registered_item_types

    for item_type in registered_item_types():
        type_ct = item_type.content_type
        type_pks = {row[MEMBER_PK] for row in rows if row["content_type_id"] == type_ct.pk}
        type_pks = {pk for pk in type_pks if pk and is_integer_key(pk)}
        for pk, public in item_type.model.objects.filter(pk__in=type_pks).values_list("pk", item_type.hash_field):
            found[(type_ct.pk, str(pk))] = public
    return found


def _tagged_item_rows(items: list, user) -> list[dict]:
    """Serialise ``TaggedItem`` rows for *user*: each named by its object's hash, the item id kept only on the rows
    of objects the caller wrote (and of pooled recordings whose pool they manage) unless they are a superuser."""
    rows = [
        {
            "id": item.pk,
            "tag_id": item.tag_id,
            "content_type_id": item.content_type_id,
            MEMBER_PK: item.object_id,
            "tagged_at": item.tagged_at,
        }
        for item in items
    ]
    hashes = _object_hashes(rows)
    for row in rows:
        row["object_hash"] = hashes.get((row["content_type_id"], row[MEMBER_PK]))
    _null_sequential_ids(rows, user, all_rows=False, authored_only=True)
    return rows


def _enrich_collection_items(items: list, user) -> list[dict]:
    """Attach resolved display metadata to a list of CollectionItem or DatasetItem rows.

    For ``recordings.Recording`` items the returned dicts include
    ``object_name`` (the display name resolved for *user*) and ``object_hash``
    (the public hash used in viewer URLs).

    For ``media.MediaFile`` items the dicts additionally include
    ``media_type``, ``file_extension``, and ``is_supported`` so the
    frontend can render a media-appropriate row and grey out items the
    current project can no longer open. Unsupported items are kept in the
    list (greyed on the frontend) — only soft-deleted ones are dropped.

    ``object_name`` is author-aware for recordings: the author and superusers
    see ``original_name`` until they set a custom ``display_name``, while
    grantees always get the resolved display name. The original filename can
    carry PHI, so it never reaches a non-author surface — the same gate as
    ``_can_see_original_name`` in the recordings API.

    Soft-deleted recordings are dropped from the enriched result, and so is a
    FAILED one for everyone but its author and superusers, as on every
    recordings route (``recordings.lookup.failed_hidden_from``). Soft-deleted
    media files are dropped on the same grounds.
    """
    from media.api.v1.ninja import _is_supported
    from media.api.v1.ninja import _resolve_display_name as _media_display_name
    from media.models import MediaFile
    from recordings.api.v1.ninja import _can_see_original_name, _resolve_display_name
    from recordings.lookup import failed_hidden_from
    from recordings.models import Recording

    recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
    media_ct = ContentType.objects.get_for_model(MediaFile, for_concrete_model=False)

    recording_pks = {item.object_id for item in items if item.content_type_id == recording_ct.id}
    media_pks = {item.object_id for item in items if item.content_type_id == media_ct.id}

    recording_map: dict[str, tuple[str, str]] = {}
    if recording_pks:
        for rec in Recording.objects.filter(pk__in=recording_pks, deleted_at__isnull=True).only(
            "id", "display_name", "original_name", "author_id", "stored_name", "status"
        ):
            if failed_hidden_from(rec, user):
                continue
            # Author and superusers keep seeing the original filename until a
            # grantee-safe label is set; grantees (and any labeled recording)
            # get the resolved display name, so the filename's potential PHI
            # never reaches a non-author surface.
            if not (rec.display_name or "").strip() and _can_see_original_name(user, rec, None):
                name = rec.original_name
            else:
                name = _resolve_display_name(rec)
            recording_map[str(rec.pk)] = (
                name,
                rec.stored_name.split(".", 1)[0],
            )

    media_map: dict[str, dict] = {}
    if media_pks:
        for m in MediaFile.objects.filter(pk__in=media_pks, deleted_at__isnull=True).only(
            "id",
            "display_name",
            "stored_name",
            "content_hash",
            "media_type",
            "file_extension",
        ):
            media_map[str(m.pk)] = {
                "object_name": _media_display_name(m),
                "object_hash": m.content_hash,
                "media_type": m.media_type,
                "file_extension": m.file_extension,
                "is_supported": _is_supported(m),
            }

    from library.item_types import registered_item_types

    # Registered types, by content type id: each live member's (name, hash), and the type's listed name.
    # The third value is the pass the platform applied to the member's content, None for a type declaring none.
    registered: dict[int, tuple[str, dict[str, tuple[str, str, str | None]]]] = {}
    for item_type in registered_item_types():
        type_ct = item_type.content_type
        pks = {item.object_id for item in items if item.content_type_id == type_ct.id}
        if not pks:
            continue
        members = item_type.live(item_type.model.objects.filter(pk__in=pks))
        applied = item_type.platform_pass
        registered[type_ct.id] = (
            item_type.object_type,
            {
                str(obj.pk): (
                    item_type.display_name(obj),
                    getattr(obj, item_type.hash_field),
                    applied(obj) if applied is not None else None,
                )
                for obj in members
            },
        )

    result = []
    for item in items:
        base = {
            "id": item.id,
            "content_type_id": item.content_type_id,
            MEMBER_PK: item.object_id,
            "platform_pass": None,
            "added_at": item.added_at,
            "folder_id": getattr(item, "folder_id", None),
            "position": getattr(item, "position", None),
            "release_month": None,
            "object_name": None,
            "object_hash": None,
            "object_type": None,
            "media_type": None,
            "file_extension": None,
            "is_supported": None,
        }
        if item.content_type_id == recording_ct.id:
            entry = recording_map.get(item.object_id)
            if entry is None:
                # Recording is soft-deleted, missing, or FAILED and not the caller's — drop from response.
                continue
            base["object_name"], base["object_hash"] = entry
            base["object_type"] = "recording"
        elif item.content_type_id == media_ct.id:
            entry = media_map.get(item.object_id)
            if entry is None:
                # Media file is soft-deleted or missing — drop from response.
                continue
            base.update(entry)
            base["object_type"] = "mediafile"
        elif item.content_type_id in registered:
            object_type, members = registered[item.content_type_id]
            entry = members.get(item.object_id)
            if entry is None:
                # Not live (trashed or gone) — dropped, as a trashed media file is.
                continue
            base["object_name"], base["object_hash"], base["platform_pass"] = entry
            base["object_type"] = object_type
        result.append(base)
    return result


def _listed_row(item, user, missing: str) -> dict:
    """The one row the enrichment gives for *item*, or 404 with *missing* when it drops the member as trashed or
    FAILED, so a route cannot take the first row of an empty answer as the item it was asked for (rm-03)."""
    rows = _enrich_collection_items([item], user)
    if not rows:
        raise HttpError(404, missing)
    return rows[0]


def _listed_collection_row(item, user) -> dict:
    """*item* as its collection's listing would serve it to *user*, or 404 when the listing leaves it out.

    The listing serves the members the caller reads, so a member they do not read, hidden or shared with them no
    longer, answers as a missing one on the routes that name an item by its id.
    """
    missing = "Item not found in this collection"
    listed = _listable_items(CollectionItem.objects.filter(pk=item.pk), user)
    if getattr(user, "is_superuser", False):
        found = listed.exists()
    else:
        found = bool(_filter_readable(user, listed, order_by="pk", offset=0, limit=1))
    if not found:
        raise HttpError(404, missing)
    return _listed_row(item, user, missing)


def _listed_dataset_row(item, dataset: Dataset, user) -> dict:
    """*item* as the dataset's listing would serve it to *user*, a manager, or 404 when the listing leaves it out.

    The routes that take an item id answer for the members the listing shows and no others: ids are sequential, so an
    answer about a hidden member would confirm it. A lapsed member the caller does not read is listed, by its item id
    alone, and comes back here the same way.
    """
    missing = "Item not found in this dataset"
    if not _listed_dataset_items(dataset, user, item_id=item.pk).exists():
        raise HttpError(404, missing)
    row = _listed_row(item, user, missing)
    _withhold_unshared_members([row], dataset, user)
    # The caller manages the dataset, so the item id stays, a pooled recording's excepted as on the listing.
    _null_sequential_ids([row], user, all_rows=False)
    return row


def _listed_dataset_items(dataset: Dataset, user, share_token: str | None = None, *, item_id: int | None = None):
    """The ``DatasetItem`` queryset *dataset*'s listing serves *user*, unordered; only *item_id*'s row when given."""
    from library.item_types import without_unservable_members

    members, _manager = _visible_members(dataset, user, share_token, item_id=item_id)
    return without_unservable_members(_listable_items(members, user), dataset, user, share_token)


def _listable_items(qs, user):
    """Narrow a ``CollectionItem`` or ``DatasetItem`` queryset to the rows ``_enrich_collection_items`` serves *user*.

    Leaves out the items whose recording is trashed or gone, or FAILED and neither the caller's nor a superuser's, whose media file is trashed or gone, and whose
    registered member type (``library.item_types``) does not count the member live, which the enrichment would drop. Applied before a page is sliced, so a page comes back short only at the end of the
    listing: a client reading pages until a short one reads every row, and its next offset is the rows it holds.
    """
    from django.db.models import CharField, Q
    from django.db.models.functions import Cast

    from media.models import MediaFile
    from recordings.models import Recording

    live_recordings = Recording.objects.filter(deleted_at__isnull=True)
    if not getattr(user, "is_superuser", False):
        live_recordings = live_recordings.exclude(
            Q(status=Recording.Status.FAILED) & ~Q(author_id=getattr(user, "pk", None))
        )
    live_recordings = live_recordings.annotate(key=Cast("pk", CharField())).values("key")
    live_media = MediaFile.objects.filter(deleted_at__isnull=True).annotate(key=Cast("pk", CharField())).values("key")
    from library.item_types import registered_item_types

    recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
    media_ct = ContentType.objects.get_for_model(MediaFile, for_concrete_model=False)
    qs = qs.exclude(Q(content_type=recording_ct) & ~Q(object_id__in=live_recordings)).exclude(
        Q(content_type=media_ct) & ~Q(object_id__in=live_media)
    )
    for item_type in registered_item_types():
        live = item_type.live(item_type.model.objects.all()).annotate(key=Cast("pk", CharField())).values("key")
        qs = qs.exclude(Q(content_type=item_type.content_type) & ~Q(object_id__in=live))
    return qs


# ---------------------------------------------------------------------------
# Collection CRUD
# ---------------------------------------------------------------------------


@api.post("/collections/", response={201: CollectionWriteOut})
def create_collection(request, payload: CollectionIn):
    """Create a new collection.

    Collections are author-private; the author's access is implicit and no
    AccessRight row is created. Set ``parent_id`` to nest the collection
    inside an existing one. ``warnings`` flags a name or description that
    looks like an identifier; the collection is created either way.
    """
    user = _require_auth(request)
    parent = _resolve_parent(payload.parent_id, user)

    with transaction.atomic():
        collection = Collection.objects.create(
            author=user,
            name=payload.name,
            description=payload.description,
            parent=parent,
        )
        log_activity(verb="library.collection.create", target=collection)
    return 201, _collection_write_out(collection, name_warnings(name=payload.name, description=payload.description))


@api.get("/collections/", response=list[CollectionOut])
def list_collections(
    request,
    parent_id: int | None = Query(None, description="List children of this collection. Omit for root collections."),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    trash: bool = Query(False, description="List soft-deleted collections instead of active ones"),
):
    """List collections accessible to the caller.

    - Omit ``parent_id`` to browse root-level collections (no parent).
    - Pass ``parent_id`` to browse a collection's direct children; requires
      read access to the parent (its author or a superuser).
    - Pass ``trash=true`` to list your own soft-deleted collections.
    """
    user = _require_auth(request)

    if parent_id is not None:
        parent = Collection.objects.filter(pk=parent_id, deleted_at__isnull=True).first()
        if parent is None:
            raise HttpError(404, "Parent collection not found")
        ensure_can_read_collection(user=user, collection=parent)
        qs = Collection.objects.filter(
            parent_id=parent_id,
            deleted_at__isnull=not trash,
        ).order_by("name", "pk")
        visible = list(qs[offset : offset + limit])
    elif trash:
        qs = Collection.objects.filter(
            deleted_at__isnull=False,
            author=user,
        ).order_by("-deleted_at", "pk")
        visible = list(qs[offset : offset + limit])
    elif getattr(user, "is_superuser", False):
        qs = Collection.objects.filter(parent__isnull=True, deleted_at__isnull=True).order_by("name", "pk")
        visible = list(qs[offset : offset + limit])
    else:
        # Collections are author-private, so a plain author filter is the
        # complete visibility rule — no per-row permission walk.
        qs = Collection.objects.filter(parent__isnull=True, deleted_at__isnull=True, author=user).order_by("name", "pk")
        visible = list(qs[offset : offset + limit])

    log_activity(
        verb="library.collection.list",
        metadata={
            "parent_id": parent_id,
            "limit": limit,
            "offset": offset,
            "trash": trash,
            "returned_count": len(visible),
        },
    )
    return visible


@api.get("/collections/{collection_id}/", response=CollectionOut)
def get_collection(request, collection_id: int):
    """Retrieve a single collection by ID."""
    user = _require_auth(request)
    collection = _get_active_collection(collection_id)
    if not (getattr(user, "is_superuser", False) or collection.author_id == user.pk):
        ensure_can_read_collection(user=user, collection=collection)
    log_activity(verb="library.collection.read", target=collection)
    return collection


@api.patch("/collections/{collection_id}/", response=CollectionWriteOut)
def update_collection(request, collection_id: int, payload: CollectionPatchIn):
    """Update collection name, description, or parent.

    Requires write access (author, superuser, or can_write AccessRight).
    Moving a collection to a new parent requires read access to the new parent.
    ``warnings`` flags a new name or description that looks like an identifier.
    """
    user = _require_auth(request)
    collection = _get_active_collection(collection_id)
    ensure_can_write_collection(user=user, collection=collection)

    fields_updated: list[str] = []
    if payload.name is not None:
        collection.name = payload.name
        fields_updated.append("name")
    if payload.description is not None:
        collection.description = payload.description
        fields_updated.append("description")
    if "parent_id" in payload.model_fields_set:
        parent = _resolve_parent(payload.parent_id, user)
        if payload.parent_id is not None:
            _check_no_cycle(collection, payload.parent_id)
        collection.parent = parent
        fields_updated.append("parent_id")

    with transaction.atomic():
        collection.save()
        log_activity(
            verb="library.collection.update",
            target=collection,
            metadata={"fields_updated": fields_updated},
        )
    return _collection_write_out(collection, name_warnings(name=payload.name, description=payload.description))


def _check_no_cycle(collection: Collection, new_parent_id: int):
    """Raise 400 if setting new_parent_id would create a cycle."""
    visited = {collection.pk}
    cursor_id = new_parent_id
    while cursor_id is not None:
        if cursor_id in visited:
            raise HttpError(400, "Cannot move a collection into one of its own descendants")
        visited.add(cursor_id)
        row = Collection.objects.filter(pk=cursor_id).values("parent_id").first()
        if row is None:
            break
        cursor_id = row["parent_id"]


@api.delete("/collections/{collection_id}/")
def delete_collection(request, collection_id: int):
    """Soft-delete a collection and everything filed under it.

    Recursively soft-deletes the collection, all its sub-collections, and every
    item membership beneath them — the whole subtree moves to the trash at once,
    sharing one ``deleted_at`` timestamp so a later restore lifts exactly the
    rows this action trashed. The referenced objects themselves (recordings,
    media) are untouched; only their membership is trashed, so a recording whose
    only collection is trashed reappears at the library root and stays a
    first-class, deletable object. Restore via
    ``POST /collections/{collection_id}/restore``.
    """
    user = _require_auth(request)
    collection = _get_active_collection(collection_id)
    ensure_can_write_collection(user=user, collection=collection)

    with transaction.atomic():
        now = timezone.now()
        subtree_ids = _subtree_collection_ids(collection.pk)
        collections = list(Collection.objects.filter(pk__in=subtree_ids, deleted_at__isnull=True))
        items = list(CollectionItem.objects.filter(collection_id__in=subtree_ids, deleted_at__isnull=True))
        # Per-object saves (not a bulk update) so the audit signals fire for
        # every trashed row.
        for col in collections:
            col.deleted_at = now
            col.save(update_fields=["deleted_at", "modified_at"])
        for item in items:
            item.deleted_at = now
            item.save(update_fields=["deleted_at"])
        log_activity(
            verb="library.collection.trash",
            target=collection,
            metadata={
                "collections_trashed": len(collections),
                "items_trashed": len(items),
            },
        )
    return {"status": "ok"}


@api.post("/collections/{collection_id}/restore")
def restore_collection(request, collection_id: int):
    """Restore a soft-deleted collection and the subtree trashed with it.

    Lifts the collection, its sub-collections, and their memberships back out of
    the trash — exactly the rows trashed together with it, matched by the shared
    ``deleted_at`` timestamp (so a sub-collection trashed separately, earlier,
    stays trashed). A membership is skipped when the object has since been filed
    into a live collection of the same author: an explicit re-filing wins over the restore, so the
    object stays where the user last put it.
    """
    user = _require_auth(request)
    collection = Collection.objects.filter(pk=collection_id, deleted_at__isnull=False).first()
    if collection is None:
        raise HttpError(404, "Trashed collection not found")
    ensure_can_write_collection(user=user, collection=collection)

    trashed_at = collection.deleted_at
    with transaction.atomic():
        subtree_ids = _subtree_collection_ids(collection.pk)
        collections = list(Collection.objects.filter(pk__in=subtree_ids, deleted_at=trashed_at))
        items = list(CollectionItem.objects.filter(collection_id__in=subtree_ids, deleted_at=trashed_at))
        for col in collections:
            col.deleted_at = None
            col.save(update_fields=["deleted_at", "modified_at"])
        restored_items = 0
        skipped_items = 0
        for item in items:
            # The author may have re-filed the object into a live collection while this
            # one sat in the trash; un-trashing would then breach the one-active-
            # membership rule, so leave it trashed — the re-filing wins.
            if CollectionItem.objects.filter(
                owner_id=item.owner_id,
                content_type_id=item.content_type_id,
                object_id=item.object_id,
                deleted_at__isnull=True,
            ).exists():
                skipped_items += 1
                continue
            item.deleted_at = None
            item.save(update_fields=["deleted_at"])
            restored_items += 1
        log_activity(
            verb="library.collection.restore",
            target=collection,
            metadata={
                "collections_restored": len(collections),
                "items_restored": restored_items,
                "items_skipped": skipped_items,
            },
        )
    return {
        "status": "ok",
        "collections_restored": len(collections),
        "items_restored": restored_items,
        "items_skipped": skipped_items,
    }


# ---------------------------------------------------------------------------
# Item membership (generic)
# ---------------------------------------------------------------------------


@api.get("/collections/{collection_id}/items/", response=list[CollectionItemOut])
def list_items(
    request,
    collection_id: int,
    content_type_id: int | None = Query(None, description="Filter items by content type"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """List items in the collection.

    Requires read access to the collection. Use ``content_type_id`` to filter
    by object type (e.g. show only Recordings).
    """
    user = _require_auth(request)
    collection = _get_active_collection(collection_id)
    if not (getattr(user, "is_superuser", False) or collection.author_id == user.pk):
        ensure_can_read_collection(user=user, collection=collection)

    qs = _listable_items(CollectionItem.objects.filter(collection=collection, deleted_at__isnull=True), user)
    if content_type_id is not None:
        qs = qs.filter(content_type_id=content_type_id)

    # Superusers see everything without per-item checks.
    if getattr(user, "is_superuser", False):
        items = list(qs.order_by("added_at", "pk")[offset : offset + limit])
    else:
        items = _filter_readable(user, qs, order_by=("added_at", "pk"), offset=offset, limit=limit)
    log_activity(
        verb="library.collection.item.list",
        target=collection,
        metadata={
            "content_type_id": content_type_id,
            "limit": limit,
            "offset": offset,
            "returned_count": len(items),
        },
    )
    return _enrich_collection_items(items, user)


@api.post("/collections/{collection_id}/items/", response={201: CollectionItemOut})
def add_item(request, collection_id: int, payload: CollectionItemIn):
    """Add an object to the collection.

    Requires write access to the collection. The caller must also be able to
    read the referenced object (enforced per type via ``_check_item_readable``).
    ``content_type_id`` is a Django ``ContentType`` primary key — use
    ``GET /annotations/api/v1/content-types`` to look up type ids by app/model.
    ``object_id`` is the object's public hash for a recording, a media file and
    a registered member type, whose primary key is refused, and the primary key
    as a string for any other type.
    """
    user = _require_auth(request)
    collection = _get_active_collection(collection_id)
    ensure_can_write_collection(user=user, collection=collection)

    ct = ContentType.objects.filter(pk=payload.content_type_id).first()
    if ct is None:
        raise HttpError(404, f"ContentType {payload.content_type_id} not found")

    object_id = _resolve_item_object_id(ct, payload.object_id)

    _check_item_readable(user=user, ct=ct, object_id=object_id)

    if CollectionItem.objects.filter(
        collection=collection,
        content_type=ct,
        object_id=object_id,
        deleted_at__isnull=True,
    ).exists():
        raise HttpError(409, "This object is already in the collection")

    try:
        with transaction.atomic():
            # A trashed membership in this same collection (e.g. skipped on a
            # restore) is revived rather than duplicated; otherwise a fresh one is
            # created. The partial unique-per-owner constraint makes either fail only
            # when the object is already filed in another *live* collection of the
            # same author.
            item = CollectionItem.objects.filter(
                collection=collection,
                content_type=ct,
                object_id=object_id,
                deleted_at__isnull=False,
            ).first()
            if item is not None:
                item.deleted_at = None
                item.save(update_fields=["deleted_at"])
            else:
                item = CollectionItem.objects.create(collection=collection, content_type=ct, object_id=object_id)
            log_activity(verb="library.collection.item.add", target=item)
    except IntegrityError:
        raise HttpError(409, "This object is already in another collection")

    return 201, _enrich_collection_items([item], user)[0]


@api.delete("/collections/{collection_id}/items/{item_id}/")
def remove_item(request, collection_id: int, item_id: int):
    """Remove an item from the collection.

    Requires write access to the collection. An item the caller's listing leaves out answers 404.
    """
    user = _require_auth(request)
    collection = _get_active_collection(collection_id)
    ensure_can_write_collection(user=user, collection=collection)

    item = CollectionItem.objects.filter(pk=item_id, collection=collection).first()
    if item is None:
        raise HttpError(404, "Item not found in this collection")
    _listed_collection_row(item, user)

    with transaction.atomic():
        log_activity(verb="library.collection.item.remove", target=item)
        item.delete()
    return {"status": "ok"}


@api.post(
    "/collections/{collection_id}/items/{item_id}/move",
    response=CollectionItemOut,
)
def move_item(request, collection_id: int, item_id: int, payload: MoveCollectionItemIn):
    """Move an item to a different collection.

    Requires write access on both the source and target collections.  Within one
    author's tree the one-collection-per-object rule is preserved by the
    single-row update — no remove/add window where the recording belongs
    to neither side.  A superuser's move into another author's collection
    answers 409 when that author has already filed the object.  Moving an item
    to its current collection is a no-op (returns the existing row unchanged)
    so the call is idempotent.
    """
    user = _require_auth(request)
    source = _get_active_collection(collection_id)
    ensure_can_write_collection(user=user, collection=source)

    item = CollectionItem.objects.filter(pk=item_id, collection=source).first()
    if item is None:
        raise HttpError(404, "Item not found in this collection")

    row = _listed_collection_row(item, user)
    if payload.target_collection_id == source.id:
        return row

    target = _get_active_collection(payload.target_collection_id)
    ensure_can_write_collection(user=user, collection=target)

    try:
        with transaction.atomic():
            item.collection = target
            item.save(update_fields=["collection"])
            log_activity(
                verb="library.collection.item.move",
                target=item,
                metadata={
                    "source_collection_id": source.id,
                    "target_collection_id": target.id,
                },
            )
    except IntegrityError:
        raise HttpError(409, "This object is already in another collection")

    return _listed_collection_row(item, user)


@api.post(
    "/collections/{collection_id}/recordings/bulk-rename",
    response=BulkRenameRecordingsOut,
)
def bulk_rename_recordings(request, collection_id: int, payload: BulkRenameRecordingsIn):
    """Assign sequential display names to recordings in this collection.

    Iterates the collection's recordings in ``added_at`` order and sets each
    writable recording's ``display_name`` to ``"{prefix} {n}"`` (n starts at
    1).  Recordings the caller cannot write are skipped without renumbering
    — the n counter only advances for renamed rows so the resulting display
    names form a contiguous 1..N sequence.

    Requires read access to the collection (the caller must be able to see
    its contents) and write access to each affected recording.  Other
    content-type items in the collection are ignored.

    Returns the count of renamed and skipped recording items, and a warning
    when the prefix itself looks like an identifier, since every renamed
    recording now carries it.
    """
    from epicurrents.permissions import can_write_object
    from recordings.models import Recording

    user = _require_auth(request)
    collection = _get_active_collection(collection_id)
    if not (getattr(user, "is_superuser", False) or collection.author_id == user.pk):
        ensure_can_read_collection(user=user, collection=collection)

    prefix = (payload.prefix or "").strip() or "Recording"

    # Bound the prefix so {prefix} {counter} cannot exceed Recording.display
    # _name's max_length (255).  Reserve 10 chars for the " <counter>" suffix
    # — covers counters up to 999_999_999.
    _DISPLAY_NAME_MAX = 255
    _COUNTER_SUFFIX_BUDGET = 10
    if len(prefix) > _DISPLAY_NAME_MAX - _COUNTER_SUFFIX_BUDGET:
        raise HttpError(
            400,
            f"Prefix too long; must fit within {_DISPLAY_NAME_MAX - _COUNTER_SUFFIX_BUDGET} characters.",
        )

    recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
    items = list(CollectionItem.objects.filter(collection=collection, content_type=recording_ct).order_by("added_at"))
    prefix_warnings = name_warnings(prefix=prefix)
    if not items:
        return {"renamed": 0, "skipped": 0, "warnings": prefix_warnings}

    object_ids = [item.object_id for item in items]
    recordings = {
        str(rec.pk): rec
        for rec in Recording.objects.filter(pk__in=object_ids, deleted_at__isnull=True).exclude(
            status=Recording.Status.FAILED
        )
    }

    renamed = 0
    skipped = 0
    counter = 1
    renamed_pks: list[int] = []
    with transaction.atomic():
        for item in items:
            rec = recordings.get(item.object_id)
            # Soft-deleted / FAILED / missing rows are invisible to the
            # caller through every listing surface.  Excluding them from
            # the ``skipped`` counter avoids disclosing how many hidden
            # rows the collection contains.
            if rec is None:
                continue
            if not can_write_object(user=user, obj=rec):
                skipped += 1
                continue
            rec.display_name = f"{prefix} {counter}"
            rec.save(update_fields=["display_name", "modified_at"])
            counter += 1
            renamed += 1
            renamed_pks.append(rec.pk)

    # The prefix is user-typed text and stays out of the permanent metadata;
    # the renamed rows' own change records carry the resulting names.
    log_activity(
        verb="library.collection.recordings.bulk_rename",
        target=collection,
        metadata={
            "renamed_count": renamed,
            "skipped_count": skipped,
            "renamed_recording_pks": renamed_pks,
        },
    )

    return {"renamed": renamed, "skipped": skipped, "warnings": prefix_warnings}


class CollectionExportIn(Schema):
    """Payload for exporting a collection subtree into a new dataset."""

    name: str | None = None
    description: str | None = None
    materialise_hierarchy: bool = True


class CollectionExportOut(Schema):
    """Result of a collection export: the created dataset plus copy counts.

    ``warnings`` flags a dataset name or description, or a materialised folder name, that looks
    like an identifier: each becomes grantee-visible once the dataset is shared.
    """

    dataset: CollectionOut
    exported_count: int
    skipped_count: int
    folder_count: int
    warnings: list[NameWarningOut] = []


@api.post("/collections/{collection_id}/export/", response={201: CollectionExportOut})
def export_collection_to_dataset(request, collection_id: int, payload: CollectionExportIn):
    """Export a collection's subtree into a new dataset owned by the caller.

    Copies every readable active item in the collection and its active sub-collections into a
    freshly created dataset, optionally materialising the sub-collection hierarchy as dataset
    folders (root-collection items land at the dataset root). Membership is copied, never moved
    — the source collection is left untouched. Items the caller cannot read, soft-deleted
    objects, and FAILED recordings are skipped and counted in ``skipped_count``, so no export
    can surface more than the caller already holds. A dataset shares its members, so an item
    the caller may read but not share is skipped too. Requires read access to the collection.
    """
    from epicurrents.granting import standing_delegations
    from recordings.models import Recording

    user = _require_auth(request)
    collection = _get_active_collection(collection_id)
    if not (collection.author_id == user.pk or getattr(user, "is_superuser", False)):
        ensure_can_read_collection(user=user, collection=collection)

    active_collections = {
        c.pk: c
        for c in Collection.objects.filter(pk__in=_subtree_collection_ids(collection.pk), deleted_at__isnull=True)
    }
    items = list(
        CollectionItem.objects.filter(
            collection_id__in=active_collections.keys(), deleted_at__isnull=True
        ).select_related("content_type")
    )

    exported = 0
    skipped = 0
    with transaction.atomic():
        dataset = Dataset.objects.create(
            author=user,
            name=(payload.name or "").strip() or collection.name,
            description=payload.description if payload.description is not None else collection.description,
        )
        AccessRight.objects.create(
            content_type=_dataset_ct(),
            object_id=str(dataset.pk),
            access_giver=user,
            access_target=user,
            can_read=True,
            can_write=True,
            can_share=True,
            can_annotate=True,
        )

        # Materialise the sub-collection hierarchy breadth-first so every
        # folder's parent exists before its children. The root collection maps
        # to the dataset root, not a folder. A sub-collection whose parent is
        # trashed attaches to the root rather than being dropped.
        folder_by_collection: dict[int, DatasetFolder] = {}
        if payload.materialise_hierarchy:
            children_of: dict[int, list[Collection]] = {}
            for sub in active_collections.values():
                if sub.pk == collection.pk:
                    continue
                parent_pk = sub.parent_id if sub.parent_id in active_collections else collection.pk
                children_of.setdefault(parent_pk, []).append(sub)
            frontier = [collection.pk]
            while frontier:
                next_frontier = []
                for parent_pk in frontier:
                    siblings = sorted(children_of.get(parent_pk, []), key=lambda c: c.name.lower())
                    for position, sub in enumerate(siblings):
                        folder_by_collection[sub.pk] = DatasetFolder.objects.create(
                            dataset=dataset,
                            parent=folder_by_collection.get(parent_pk),
                            name=sub.name,
                            position=position,
                        )
                        next_frontier.append(sub.pk)
                frontier = next_frontier

        # Decide every item up front, a few queries per content type rather than per item: the live object, whether
        # the caller may share it onward and whether a workflow holds it.
        live: dict[tuple[int, str], Any] = {}
        shareable: set[tuple[int, str]] = set()
        by_ct: dict[int, tuple[Any, set[str]]] = {}
        for item in items:
            by_ct.setdefault(item.content_type_id, (item.content_type, set()))[1].add(str(item.object_id))
        for ct_id, (content_type, object_ids) in by_ct.items():
            model_class = content_type.model_class()
            if model_class is None:
                continue
            keys = object_ids
            if model_class._meta.pk.get_internal_type() in (
                "AutoField",
                "BigAutoField",
                "IntegerField",
                "BigIntegerField",
            ):
                keys = {key for key in keys if is_integer_key(key)}
            qs = model_class.objects.filter(pk__in=keys)
            if hasattr(model_class, "deleted_at"):
                qs = qs.filter(deleted_at__isnull=True)
            for obj in qs:
                live[(ct_id, str(obj.pk))] = obj
            delegations = standing_delegations(content_type, [key for (c, key) in live if c == ct_id], [user.pk])
            shareable |= {(ct_id, key) for (key, _grantor) in delegations}

        for item in items:
            key = (item.content_type_id, str(item.object_id))
            obj = live.get(key)
            if obj is None or (isinstance(obj, Recording) and obj.status == Recording.Status.FAILED):
                skipped += 1
                continue
            if key not in shareable or share_refusal(obj):
                # Adding a member shares it, so what the caller may only read is left behind as an unreadable object
                # is, and so is an object a workflow holds.
                skipped += 1
                continue
            DatasetItem.objects.create(
                dataset=dataset,
                content_type=item.content_type,
                object_id=item.object_id,
                folder=folder_by_collection.get(item.collection_id),
                added_by=user,
            )
            exported += 1

        log_activity(
            verb="library.collection.export",
            target=dataset,
            metadata={
                "collection_id": collection.pk,
                "materialise_hierarchy": payload.materialise_hierarchy,
                "exported_count": exported,
                "skipped_count": skipped,
                "folder_count": len(folder_by_collection),
            },
        )

    warnings = name_warnings(name=dataset.name, description=dataset.description)
    for folder in folder_by_collection.values():
        warnings += name_warnings(folder_name=folder.name)
    return 201, {
        "dataset": _dataset_out(dataset),
        "exported_count": exported,
        "skipped_count": skipped,
        "folder_count": len(folder_by_collection),
        "warnings": warnings,
    }


def _filter_readable(user, qs, order_by: str | tuple, offset: int, limit: int) -> list:
    """Iterate *qs* and return up to *limit* items the user can read.

    Handles pagination correctly even when items are filtered out: skips
    *offset* readable items before collecting up to *limit* readable items.
    The rows are decided a chunk at a time through ``readable_item_refs``,
    so a page costs a fixed number of queries for each content type on it.
    ``select_related("content_type")`` is applied automatically to avoid
    an extra query per item for the CT FK.
    """
    ordering = (order_by,) if isinstance(order_by, str) else order_by

    def readable(chunk):
        refs = readable_item_refs(user, {(item.content_type_id, item.object_id) for item in chunk})
        return {item.pk for item in chunk if (item.content_type_id, item.object_id) in refs}

    rows = qs.select_related("content_type").order_by(*ordering).iterator()
    return read_page(rows, readable, offset=offset, limit=limit)


def _check_item_writable(user, ct: ContentType, object_id: str):
    """Raise 403/404 if the caller cannot write the referenced object."""
    from epicurrents.permissions import can_write_object

    model_class = ct.model_class()
    if model_class is None:
        raise HttpError(400, f"Cannot resolve model for content type {ct.pk}")

    qs = model_class.objects.filter(pk=object_id)
    if hasattr(model_class, "deleted_at"):
        qs = qs.filter(deleted_at__isnull=True)
    obj = qs.first()

    if obj is None:
        raise HttpError(404, f"{ct.model.capitalize()} {object_id} not found")

    if not can_write_object(user=user, obj=obj):
        raise HttpError(403, f"You do not have permission to modify this {ct.model}")


def _check_item_readable(user, ct: ContentType, object_id: str):
    """Raise 404 unless the caller can read the referenced object, and 422 for a FAILED recording of the caller's own.

    A missing object, one the caller cannot read and a recording hidden from the caller
    (``recordings.lookup.recording_hidden_from``) answer the same 404, so an add answers nothing about an object the
    caller could not already see: a 403 beside a 404, and a 422 for any FAILED recording, told a stranger which keys
    and hashes were live and which uploads had failed (6a-01). A FAILED recording its author or a superuser adds is
    refused with 422, since the member would serve nothing.
    """
    from epicurrents.permissions import can_read_object
    from recordings.lookup import recording_hidden_from
    from recordings.models import Recording

    model_class = ct.model_class()
    if model_class is None:
        raise HttpError(400, f"Cannot resolve model for content type {ct.pk}")

    # Fetch the object — apply soft-delete filter where supported
    try:
        qs = model_class.objects.filter(pk=object_id)
        if hasattr(model_class, "deleted_at"):
            qs = qs.filter(deleted_at__isnull=True)
        obj = qs.first()
    except (ValueError, TypeError, ValidationError):
        obj = None
    not_found = HttpError(404, f"{ct.model.capitalize()} not found")
    if obj is None:
        raise not_found
    if isinstance(obj, Recording) and recording_hidden_from(obj, user):
        raise not_found

    author_id = getattr(obj, "author_id", None)
    if not (getattr(user, "is_superuser", False) or author_id == user.pk) and not can_read_object(user=user, obj=obj):
        raise not_found

    if isinstance(obj, Recording) and obj.status == Recording.Status.FAILED:
        raise HttpError(422, "Cannot add a recording that failed to process to a collection or dataset.")


def _check_item_shareable(user, ct: ContentType, object_id: str):
    """Return the referenced object when the caller may add it to a dataset, or raise 403/404/422.

    A dataset conveys read on its members to whoever the dataset is granted to, so adding an object shares it: the
    caller must be its author or a superuser, or hold active ``can_share`` and ``can_read`` rows on it
    (:func:`epicurrents.granting.may_share_onward`), the rule the resolvers apply to the membership at every read.
    Read alone is enough for a collection, which grants nothing. The 404 and 422 are ``_check_item_readable``'s.
    """
    from epicurrents.granting import may_share_onward

    _check_item_readable(user=user, ct=ct, object_id=object_id)
    model_class = ct.model_class()
    obj = model_class._default_manager.filter(pk=object_id).first()
    if obj is None:
        raise HttpError(404, f"{ct.model.capitalize()} {object_id} not found")
    if not may_share_onward(user, obj):
        raise HttpError(403, f"You do not have permission to share this {ct.model}")
    return obj


# ---------------------------------------------------------------------------
# Dataset CRUD
# ---------------------------------------------------------------------------


def _dataset_ct():
    return ContentType.objects.get_for_model(Dataset, for_concrete_model=False)


def _get_active_dataset(dataset_id: int | str, user, *, share_token: str | None = None) -> Dataset:
    """Return the active (non-deleted) dataset *dataset_id* names or raise 404.

    Accepts the 32-character ``object_hash`` (the public identifier the frontend addresses
    datasets by) or the integer PK, which stays accepted for a signed-in *user* who can reach
    the dataset. Keys are sequential, so for anyone else a key answers as a missing one: the
    route's own 403 beside a 404 would count the deployment's datasets (the owner's ruling of
    2026-12-24). Every malformed identifier collapses into the same 404. A request carrying
    *share_token* resolves the hash only: with the key, a token alone found its dataset by
    counting (2d-03).
    """
    qs = Dataset.objects.filter(deleted_at__isnull=True)
    identifier = str(dataset_id).strip()
    dataset = None
    # Length decides the form: a 32-character value is always the hash, even
    # when it happens to be all digits (token_hex can produce one), and a PK
    # is never 32 digits long in practice.
    if len(identifier) == 32 and identifier.isalnum():
        dataset = qs.filter(object_hash=identifier.upper()).first()
    elif is_integer_key(identifier) and not (share_token or "").strip():
        dataset = qs.filter(pk=int(identifier)).first()
        if dataset is not None and not reaches_dataset(user, dataset):
            dataset = None
    if dataset is None:
        raise HttpError(404, "Dataset not found")
    return dataset


def reaches_dataset(user, dataset: Dataset) -> bool:
    """Whether *user* is *dataset*'s author, a superuser, a holder of a standing right on it, or reads it otherwise."""
    from epicurrents.permissions import can_read_object

    rights = conferrable_rights(user, dataset)
    return rights.can_read or rights.can_write or rights.can_share or can_read_object(user=user, obj=dataset)


@api.post("/datasets/", response={201: CollectionWriteOut})
def create_dataset(request, payload: DatasetIn):
    """Create a new Dataset.

    The creator automatically receives full read/write/share access.
    If ``recording_hashes`` is provided, all recordings are added atomically —
    the dataset is not persisted at all if any hash is invalid, or names a
    recording the creator may not share (403), since the dataset shares it.
    ``warnings`` flags a name or description that looks like an identifier.
    """
    from recordings.models import Recording

    user = _require_auth(request)
    recording_ct = (
        ContentType.objects.get_for_model(Recording, for_concrete_model=False) if payload.recording_hashes else None
    )

    with transaction.atomic():
        dataset = Dataset.objects.create(
            author=user,
            name=payload.name,
            description=payload.description,
        )

        dataset_ct = _dataset_ct()
        AccessRight.objects.create(
            content_type=dataset_ct,
            object_id=str(dataset.pk),
            access_giver=user,
            access_target=user,
            can_read=True,
            can_write=True,
            can_share=True,
            can_annotate=True,
        )

        for hash_ in payload.recording_hashes:
            object_id = _resolve_recording_object_id(hash_)
            refusal = share_refusal(_check_item_shareable(user=user, ct=recording_ct, object_id=object_id))
            if refusal:
                raise HttpError(409, refusal)
            DatasetItem.objects.get_or_create(
                dataset=dataset,
                content_type=recording_ct,
                object_id=object_id,
                defaults={"added_by": user},
            )

        log_activity(
            verb="library.dataset.create",
            target=dataset,
            metadata={"initial_item_count": len(payload.recording_hashes)},
        )
    return 201, {
        **_dataset_out(dataset),
        "warnings": name_warnings(name=payload.name, description=payload.description),
    }


def _readable_datasets(user, qs):
    """The datasets of *qs* that *user* reads, in its order, decided a chunk at a time.

    *qs* is first narrowed to the datasets the caller authored or might read through a grant, so the walk grows with
    what they hold rather than with the deployment. A generator: a listing that stops at its page pays for the chunks
    it reached.
    """
    return iter_readable(narrow_to_candidates(user, qs).iterator(), lambda chunk: readable_keys(user, chunk))


@api.get("/datasets/", response=list[CollectionOut])
def list_datasets(
    request,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    trash: bool = Query(False, description="List soft-deleted datasets instead of active ones"),
):
    """List datasets accessible to the caller (authored or shared)."""
    user = _require_auth(request)

    if trash:
        qs = (
            Dataset.objects.filter(deleted_at__isnull=False, author=user)
            .select_related("meta")
            .order_by("-deleted_at", "pk")
        )
        visible = [_dataset_out(d) for d in qs[offset : offset + limit]]
    elif getattr(user, "is_superuser", False):
        qs = Dataset.objects.filter(deleted_at__isnull=True).select_related("meta").order_by("name", "pk")
        visible = [_dataset_out(d) for d in qs[offset : offset + limit]]
    else:
        qs = Dataset.objects.filter(deleted_at__isnull=True).select_related("meta").order_by("name", "pk")
        visible = [_dataset_out(d) for d in islice(_readable_datasets(user, qs), offset, offset + limit)]

    log_activity(
        verb="library.dataset.list",
        metadata={
            "limit": limit,
            "offset": offset,
            "trash": trash,
            "returned_count": len(visible),
        },
    )
    return visible


class CatalogueEntryOut(Schema):
    """One dataset of the catalogue: a release-gated dataset the caller can read with released recordings.

    ``recording_count`` counts the released recordings the caller can see, ``modalities`` names theirs, and
    ``latest_release`` is the month of the latest run that released a member. ``subject_fields`` are the labels of the
    fields the browser shows the caller. No sequential id and no author.
    """

    object_hash: str
    name: str
    description: str
    license_spdx: str | None
    license_url: str | None
    recording_count: int
    modalities: list[str]
    latest_release: datetime
    subject_fields: list[str]


@api.get("/catalogue/", response=list[CatalogueEntryOut])
def list_catalogue(request, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    """The release-gated datasets the caller can read that have released a member, by name.

    Members are the browser's, through ``_visible_members``, released ones only, so a manager sees the same count as
    any reader. A dataset whose released members have all been withdrawn is left out.
    """
    from django.db.models import Max

    from library.browse import member_recording_ids, recording_count
    from library.subjects import shown_schema
    from recordings.models import Recording

    user = _require_auth(request)
    superuser = getattr(user, "is_superuser", False)
    candidates = (
        Dataset.objects.filter(deleted_at__isnull=True, release_gated=True, releases__member_count__gt=0)
        .annotate(latest_release=Max("releases__release_month"))
        .select_related("meta")
        .order_by("name", "pk")
    )
    entries = []
    skipped = 0
    for dataset in candidates.iterator() if superuser else _readable_datasets(user, candidates):
        members, manager = _visible_members(dataset, user, None)
        released = member_recording_ids(members.filter(release__isnull=False))
        count = recording_count(released)
        if not count:
            continue
        if skipped < offset:
            skipped += 1
            continue
        try:
            meta = dataset.meta
        except DatasetMeta.DoesNotExist:
            meta = None
        modalities = (
            Recording.objects.filter(pk__in=released, deleted_at__isnull=True)
            .exclude(status=Recording.Status.FAILED)
            .exclude(modality="")
            .values_list("modality", flat=True)
            .distinct()
        )
        entries.append(
            {
                "object_hash": dataset.object_hash,
                "name": dataset.name,
                "description": dataset.description,
                "license_spdx": (meta.license_spdx or None) if meta else None,
                "license_url": (meta.license_url or None) if meta else None,
                "recording_count": count,
                "modalities": sorted({modality.lower() for modality in modalities}),
                "latest_release": dataset.latest_release,
                "subject_fields": [item["label"] for item in shown_schema(dataset, user)],
            }
        )
        if len(entries) >= limit:
            break
    log_activity(
        verb="library.catalogue.list",
        metadata={"limit": limit, "offset": offset, "returned_count": len(entries)},
    )
    return entries


class PublicDatasetOut(Schema):
    """One dataset of the public listing, with the share token it is listed through.

    ``recording_count`` and ``modalities`` describe the recordings the token reads, and ``public_sources`` are the
    distinct published datasets those recordings name. No sequential id and no author.
    """

    object_hash: str
    name: str
    description: str
    license_spdx: str | None
    license_url: str | None
    recording_count: int
    modalities: list[str]
    public_sources: list[str]
    subject_fields: list[str]
    share_token: str


@api.get("/public-datasets/", response=list[PublicDatasetOut])
def list_public_datasets(request):
    """The public dataset listing: every dataset its author lists through a share token and that qualifies, by name.

    Needs no account. 404 when the deployment does not serve the listing. What qualifies is decided by
    ``library.public_listing.listing_problems`` on every read, and each entry describes what the listed token reads,
    through the same membership rule as the browser.
    """
    from library.browse import member_recording_ids, recording_count
    from library.public_listing import listed_datasets
    from library.subjects import shown_schema
    from recordings.models import Recording

    if not settings.LIBRARY_PUBLIC_DATASET_LISTING:
        raise HttpError(404, "Not found")
    entries = []
    for dataset in listed_datasets():
        token = dataset.public_listing.public_share_token
        members, _manager = _visible_members(dataset, None, token)
        recording_ids = member_recording_ids(members)
        readable = Recording.objects.filter(pk__in=recording_ids, deleted_at__isnull=True).exclude(
            status=Recording.Status.FAILED
        )
        try:
            meta = dataset.meta
        except DatasetMeta.DoesNotExist:
            meta = None
        entries.append(
            {
                "object_hash": dataset.object_hash,
                "name": dataset.name,
                "description": dataset.description,
                "license_spdx": (meta.license_spdx or None) if meta else None,
                "license_url": (meta.license_url or None) if meta else None,
                "recording_count": recording_count(recording_ids),
                "modalities": sorted(
                    {m.lower() for m in readable.exclude(modality="").values_list("modality", flat=True).distinct()}
                ),
                "public_sources": sorted(set(readable.values_list("public_source", flat=True).distinct())),
                "subject_fields": [item["label"] for item in shown_schema(dataset, None)],
                "share_token": token,
            }
        )
    log_activity(verb="library.dataset.public.list", metadata={"returned_count": len(entries)})
    return entries


class PublicListingIn(Schema):
    """Payload for listing a dataset publicly: the id of the dataset's share-token access right to list it through."""

    access_right_id: int


class ListingProblemOut(Schema):
    """One reason a dataset cannot be listed: its code, a sentence, and the members it concerns where it is one."""

    code: str
    detail: str
    count: int | None = None


class PublicListingOut(Schema):
    """A dataset's public listing as its author sees it.

    ``access_right_id`` is the token it is listed through, null when it is not. ``listed`` is whether the public
    listing names it today, and ``problems`` why it cannot, for the listed token or, when none is, for the dataset.
    ``enabled`` is whether the deployment serves the listing at all.
    """

    enabled: bool
    access_right_id: int | None
    listed: bool
    problems: list[ListingProblemOut]


def _public_listing_out(dataset: Dataset) -> dict:
    from library.public_listing import PROBLEMS, listing_problems

    right = dataset.public_listing
    problems = listing_problems(dataset, right)
    if right is None:
        # With no token chosen yet, the dataset's own problems are what the author can act on.
        problems = [problem for problem in problems if problem["code"] != "not_share_token"]
    return {
        "enabled": settings.LIBRARY_PUBLIC_DATASET_LISTING,
        "access_right_id": right.pk if right is not None else None,
        "listed": right is not None and not problems,
        "problems": [{**problem, "detail": PROBLEMS[problem["code"]]} for problem in problems],
    }


def _require_listing_author(request, dataset_id: str) -> tuple:
    """The caller and the dataset, when the caller is its author or a superuser; 403 otherwise.

    Listing a dataset publishes its link to anyone, so it is the author's decision, as release gating is, and not a
    write or share grantee's.
    """
    from epicurrents.permissions import can_modify_object

    user = _require_auth(request)
    dataset = _get_active_dataset(dataset_id, user)
    if not can_modify_object(user=user, obj=dataset):
        raise HttpError(403, "Only the dataset's author or a superuser may list it publicly")
    return user, dataset


@api.get("/datasets/{dataset_id}/public-listing/", response=PublicListingOut)
def get_public_listing(request, dataset_id: str):
    """The dataset's public listing: the token it is listed through, whether it is listed today, and why not."""
    _user, dataset = _require_listing_author(request, dataset_id)
    out = _public_listing_out(dataset)
    log_activity(
        verb="library.dataset.listing.read",
        target=dataset,
        metadata={"listed": out["listed"], "problem_codes": [problem["code"] for problem in out["problems"]]},
    )
    return out


@api.put("/datasets/{dataset_id}/public-listing/", response=PublicListingOut)
def set_public_listing(request, dataset_id: str, payload: PublicListingIn):
    """List the dataset publicly through one of its share tokens, replacing any token it was listed through.

    409 with every reason when the dataset or the token does not qualify (``library.public_listing``), and nothing is
    written. 404 for an access right that is not this dataset's.
    """
    from library.public_listing import PROBLEMS, listing_problems

    _user, dataset = _require_listing_author(request, dataset_id)
    right = AccessRight.objects.filter(
        pk=payload.access_right_id, content_type=_dataset_ct(), object_id=str(dataset.pk)
    ).first()
    if right is None:
        raise HttpError(404, "Access right not found")
    problems = listing_problems(dataset, right)
    if problems:
        raise HttpError(409, " ".join(PROBLEMS[problem["code"]] for problem in problems))
    with transaction.atomic():
        dataset.public_listing = right
        dataset.save(update_fields=["public_listing", "modified_at"])
        log_activity(verb="library.dataset.listing.set", target=dataset)
    return _public_listing_out(dataset)


@api.delete("/datasets/{dataset_id}/public-listing/", response=PublicListingOut)
def clear_public_listing(request, dataset_id: str):
    """Take the dataset off the public listing. The token stays; revoking it is a separate act."""
    _user, dataset = _require_listing_author(request, dataset_id)
    was_listed = dataset.public_listing_id is not None
    with transaction.atomic():
        if was_listed:
            dataset.public_listing = None
            dataset.save(update_fields=["public_listing", "modified_at"])
        log_activity(verb="library.dataset.listing.clear", target=dataset, metadata={"was_listed": was_listed})
    return _public_listing_out(dataset)


def _collection_write_out(collection: Collection, warnings: list[dict]) -> dict:
    """Serialise a collection for a create or update response, with the free-text warnings beside it."""
    return {
        "id": collection.pk,
        "name": collection.name,
        "description": collection.description,
        "parent_id": collection.parent_id,
        "author_id": collection.author_id,
        "created_at": collection.created_at,
        "modified_at": collection.modified_at,
        "deleted_at": collection.deleted_at,
        "warnings": warnings,
    }


def _to_month(moment: datetime | None) -> datetime | None:
    """*moment* truncated to the first of its month in UTC, as a recording's upload time is served to a reader."""
    if moment is None:
        return None
    return month_start(moment.astimezone(UTC))


def _dataset_out(dataset: Dataset, *, account: bool = True) -> dict:
    """Serialise *dataset*. A caller without an account, reading through a share token alone, is not told who
    wrote the dataset or its key, and gets its two times to the month: a token may be on the public listing, where
    its reader is anyone.
    """
    try:
        meta = dataset.meta
    except DatasetMeta.DoesNotExist:
        meta = None
    return {
        "id": dataset.pk if account else None,
        "name": dataset.name,
        "description": dataset.description,
        "parent_id": None,
        "author_id": dataset.author_id if account else None,
        "created_at": dataset.created_at if account else _to_month(dataset.created_at),
        "modified_at": dataset.modified_at if account else _to_month(dataset.modified_at),
        "deleted_at": dataset.deleted_at,
        "viewer_config": dataset.viewer_config,
        "object_hash": dataset.object_hash,
        "license_spdx": meta.license_spdx if meta else None,
        "license_url": meta.license_url if meta else None,
        "release_gated": dataset.release_gated,
        "preload_members": dataset.preload_members,
    }


@api.get("/datasets/{dataset_id}/", response=CollectionOut)
def get_dataset(request, dataset_id: str, share_token: str | None = None):
    """Retrieve a single dataset by ID.

    Unauthenticated access is allowed when a valid *share_token* is provided.
    """
    from epicurrents.permissions import can_read_object

    user = getattr(request, "user", None)
    if not (user and getattr(user, "is_authenticated", False)):
        if not (share_token or "").strip():
            raise HttpError(401, "Authentication credentials were not provided")
        user = None
    dataset = _get_active_dataset(dataset_id, user, share_token=share_token)
    if not (
        (user and getattr(user, "is_superuser", False))
        or (user and dataset.author_id == user.pk)
        or can_read_object(user=user, obj=dataset, share_token=share_token)
    ):
        raise HttpError(403, "You do not have permission to view this dataset")
    log_activity(
        verb="library.dataset.read",
        target=dataset,
        metadata={"share_token_used": bool((share_token or "").strip())},
    )
    return _dataset_out(dataset, account=user is not None)


@api.patch("/datasets/{dataset_id}/", response=CollectionWriteOut)
def update_dataset(request, dataset_id: str, payload: CollectionPatchIn):
    """Update dataset name or description.

    Requires write access (author, superuser, or can_write AccessRight).
    ``parent_id`` in the payload is ignored. ``warnings`` flags a new name or
    description that looks like an identifier.
    """
    from epicurrents.permissions import can_write_object

    user = _require_auth(request)
    dataset = _get_active_dataset(dataset_id, user)
    if not can_write_object(user=user, obj=dataset):
        raise HttpError(403, "You do not have permission to modify this dataset")

    with transaction.atomic():
        # Re-read under the row lock the pool writes take, and save only the
        # fields this request sets: a whole-row save from an unlocked read would
        # put back pool state a concurrent pool write had just changed.
        dataset = Dataset.objects.select_for_update().get(pk=dataset.pk)
        fields_updated: list[str] = []
        if payload.name is not None:
            dataset.name = payload.name
            fields_updated.append("name")
        if payload.description is not None:
            dataset.description = payload.description
            fields_updated.append("description")
        if payload.viewer_config is not None:
            # The CollectionPatchIn schema types this as a dict, and JSON object keys
            # are always strings, so the flat-map shape is already guaranteed here.
            dataset.viewer_config = payload.viewer_config
            fields_updated.append("viewer_config")
        if payload.release_gated is not None and payload.release_gated != dataset.release_gated:
            # Turning the gate off publishes every unreleased member at once, and
            # turning it on hides what readers could see: the author's decision, not
            # a write grantee's.
            from epicurrents.permissions import can_modify_object
            from library.release import gate_refusal

            if not can_modify_object(user=user, obj=dataset):
                raise HttpError(403, "Only the dataset's author or a superuser may change release gating")
            _pool_rule(pools.ensure_gate_unchanged, dataset, payload.release_gated)
            if payload.release_gated:
                from library.subjects import gating_refusal

                refusal = gate_refusal(dataset) or gating_refusal(dataset)
                if refusal:
                    raise HttpError(409, refusal)
            dataset.release_gated = payload.release_gated
            fields_updated.append("release_gated")
        if payload.preload_members is not None and payload.preload_members != dataset.preload_members:
            limit = settings.LIBRARY_DATASET_PRELOAD_LIMIT
            if payload.preload_members and dataset.items.count() > limit:
                raise HttpError(409, f"A dataset of more than {limit} members cannot preload them.")
            dataset.preload_members = payload.preload_members
            fields_updated.append("preload_members")

        meta_updates: dict[str, str] = {}
        if payload.license_spdx is not None:
            meta_updates["license_spdx"] = payload.license_spdx
            fields_updated.append("license_spdx")
        if payload.license_url is not None:
            meta_updates["license_url"] = payload.license_url
            fields_updated.append("license_url")

        dataset_fields = [
            f
            for f in fields_updated
            if f in ("name", "description", "viewer_config", "release_gated", "preload_members")
        ]
        dataset.save(update_fields=[*dataset_fields, "modified_at"])
        if meta_updates:
            DatasetMeta.objects.update_or_create(dataset=dataset, defaults=meta_updates)
        log_activity(
            verb="library.dataset.update",
            target=dataset,
            metadata={"fields_updated": fields_updated},
        )
    return {
        **_dataset_out(dataset),
        "warnings": name_warnings(name=payload.name, description=payload.description),
    }


@api.delete("/datasets/{dataset_id}/")
def delete_dataset(request, dataset_id: str):
    """Soft-delete a dataset.

    Sets ``deleted_at`` to now. Items are not deleted; they remain in the
    dataset but lose their inherited access (since the dataset is inactive).
    Restore via ``POST /api/v1/activity/rollback/{change_id}``.

    A release-gated dataset is trashed by its author or a superuser only: trashing it ends the gate for every
    unreleased member, which the PATCH reserves for the author, and starts the purge of its release record (2d-06).
    """
    from epicurrents.permissions import can_modify_object, can_write_object

    user = _require_auth(request)
    dataset = _get_active_dataset(dataset_id, user)
    if not can_write_object(user=user, obj=dataset):
        raise HttpError(403, "You do not have permission to delete this dataset")
    if dataset.release_gated and not can_modify_object(user=user, obj=dataset):
        raise HttpError(403, "Only the dataset's author or a superuser may delete a release-gated dataset")

    with transaction.atomic():
        # The row lock a submission takes: none can commit between the check and the trash.
        dataset = Dataset.objects.select_for_update().get(pk=dataset.pk)
        if dataset.deleted_at is not None:
            raise HttpError(404, "Dataset not found")
        _pool_rule(pools.ensure_deletable, dataset)
        dataset.deleted_at = timezone.now()
        dataset.save(update_fields=["deleted_at", "modified_at"])
        log_activity(verb="library.dataset.trash", target=dataset)
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Submission pools
# ---------------------------------------------------------------------------
#
# The rules are in library/pools.py; these endpoints are the dataset page's
# client for them. Every operation, reading included, is the author's or a
# superuser's: the totals describe what contributors sent, and a write grantee
# manages the dataset's contents, not who may feed it.


def _pool_rule(rule, *args) -> None:
    """Run a pool rule, answering its refusal with the status it names."""
    try:
        rule(*args)
    except pools.PoolError as exc:
        raise HttpError(exc.status, exc.message) from exc


class PoolOut(Schema):
    """A dataset's submission-pool state, as the dataset page shows it to the author."""

    # The registered ingest profile's key; null when the dataset is not a pool.
    profile: str | None
    group_id: int | None
    group_name: str | None
    open: bool
    # A file has been accepted into a ledger: the profile, group and gate are fixed.
    filling: bool
    # Not a pool and empty, so it can become one.
    configurable: bool
    # Totals over every contributor together, never per contributor.
    pending_count: int
    failed_count: int
    ingested_count: int
    # Active members of the contributor group, and the profile's m that intake needs before it opens (null: none).
    contributor_count: int
    contributors_required: int | None


class PoolIn(Schema):
    """Configure a dataset as a pool checked against a registered ingest profile."""

    profile: str


class PoolPatchIn(Schema):
    """Open or close intake, or change the profile of a pool that has not filled."""

    open: bool | None = None
    profile: str | None = None


def _get_managed_pool_dataset(user, dataset_id: str):
    dataset = _get_active_dataset(dataset_id, user)
    if not can_modify_object(user=user, obj=dataset):
        raise HttpError(403, "Only the dataset's author or a superuser may manage its submission pool")
    return dataset


def _pool_out(dataset: Dataset) -> dict:
    if not pools.is_pool(dataset):
        return {
            "profile": None,
            "group_id": None,
            "group_name": None,
            "open": False,
            "filling": False,
            "configurable": not pools.has_members(dataset) and not pools.is_filling(dataset),
            "pending_count": 0,
            "failed_count": 0,
            "ingested_count": 0,
            "contributor_count": 0,
            "contributors_required": None,
        }
    totals = pools.pool_totals(dataset)
    group = dataset.submission_group
    return {
        "profile": dataset.submission_profile,
        "group_id": group.pk if group else None,
        "group_name": group.name if group else None,
        "open": dataset.submissions_open,
        "filling": pools.is_filling(dataset),
        "configurable": False,
        "pending_count": totals["pending"],
        "failed_count": totals["failed"],
        "ingested_count": totals["ingested"],
        "contributor_count": pools.contributor_count(dataset),
        "contributors_required": pools.required_contributors(dataset),
    }


@api.get("/datasets/{dataset_id}/pool/", response=PoolOut)
def get_dataset_pool(request, dataset_id: str):
    """The dataset's submission-pool state, for the author or a superuser."""
    user = _require_auth(request)
    dataset = _get_managed_pool_dataset(user, dataset_id)
    log_activity(verb="library.dataset.pool.read", target=dataset)
    return _pool_out(dataset)


@api.post("/datasets/{dataset_id}/pool/", response={201: PoolOut})
def configure_dataset_pool(request, dataset_id: str, payload: PoolIn):
    """Make an empty dataset a submission pool: the profile, a new dedicated group, the gate on and intake closed."""
    user = _require_auth(request)
    dataset = _get_managed_pool_dataset(user, dataset_id)
    with transaction.atomic():
        _pool_rule(pools.configure_pool, dataset, payload.profile)
        log_activity(verb="library.dataset.pool.create", target=dataset)
    return 201, _pool_out(dataset)


@api.patch("/datasets/{dataset_id}/pool/", response=PoolOut)
def update_dataset_pool(request, dataset_id: str, payload: PoolPatchIn):
    """Open or close intake, which a pool allows in every state, or change the profile before the pool fills."""
    user = _require_auth(request)
    dataset = _get_managed_pool_dataset(user, dataset_id)
    fields_updated: list[str] = []
    with transaction.atomic():
        if payload.profile is not None:
            _pool_rule(pools.change_profile, dataset, payload.profile)
            fields_updated.append("submission_profile")
        if payload.open is not None:
            _pool_rule(pools.set_intake, dataset, payload.open)
            fields_updated.append("submissions_open")
        log_activity(
            verb="library.dataset.pool.update",
            target=dataset,
            metadata={"fields_updated": fields_updated},
        )
    return _pool_out(dataset)


@api.delete("/datasets/{dataset_id}/pool/", response=PoolOut)
def dissolve_dataset_pool(request, dataset_id: str):
    """Dissolve a pool that has not filled: its configuration and its group go, and the gate turns off."""
    user = _require_auth(request)
    dataset = _get_managed_pool_dataset(user, dataset_id)
    with transaction.atomic():
        try:
            member_count = pools.dissolve_pool(dataset)
        except pools.PoolError as exc:
            raise HttpError(exc.status, exc.message) from exc
        log_activity(
            verb="library.dataset.pool.delete",
            target=dataset,
            metadata={"member_count": member_count},
        )
    return _pool_out(dataset)


# ---------------------------------------------------------------------------
# Curator review of a release-gated dataset's members
# ---------------------------------------------------------------------------


class MemberReviewOut(Schema):
    """One recording member's review state, as a curator sees it."""

    # The recording's 32-hex hash, as the item listing names it.
    hash: str
    released: bool
    approvals: int
    approved_by_me: bool


class DatasetReviewOut(Schema):
    """The review state of a release-gated dataset's recording members, for its managers."""

    # Approvals from distinct curators the pool's profile asks for; null for a dataset that is not a pool, whose
    # project selector decides.
    approvals_required: int | None
    members: list[MemberReviewOut]


class VetoIn(Schema):
    """Veto a member: one reason from the closed list, never free text."""

    reason: str


def _get_reviewed_dataset(user, dataset_id: str) -> Dataset:
    from library.release import is_dataset_manager

    dataset = _get_active_dataset(dataset_id, user)
    # Managers first, answered as a missing dataset: which datasets are gated,
    # and so which are pools, is not something a non-manager learns here.
    if not is_dataset_manager(user, dataset):
        raise HttpError(404, "Dataset not found")
    if not dataset.release_gated:
        raise HttpError(409, "Only a release-gated dataset's members are reviewed")
    return dataset


def _reviewable_recordings(user):
    """The recordings a curator may see in a review: active, and not FAILED unless the curator is its author or a superuser.

    The FAILED-hidden rule applies to curators as to any grantee; a pooled member that failed processing is the
    operator's to deal with, and its existence is not a curator's to learn.
    """
    from django.db.models import Q

    from recordings.models import Recording

    recordings = Recording.objects.filter(deleted_at__isnull=True)
    if not getattr(user, "is_superuser", False):
        recordings = recordings.exclude(Q(status=Recording.Status.FAILED) & ~Q(author_id=user.pk))
    return recordings


def _recording_member(dataset: Dataset, recording_hash: str, user) -> tuple[DatasetItem, str]:
    """The dataset's membership of the recording *recording_hash* names, and the normalised hash; 404 otherwise.

    A lapsed member the review listing leaves out still answers here: the caller already holds its hash, and a veto
    for identifying content is not one to refuse.
    """
    from recordings.lookup import find_recording
    from recordings.models import Recording

    normalized = (recording_hash or "").strip().upper()
    if len(normalized) != 32 or not normalized.isalnum():
        raise HttpError(400, "Invalid recording hash. Use 32 alphanumeric characters.")
    recording = find_recording(normalized, queryset=_reviewable_recordings(user).only("id", "created_at"))
    item = None
    if recording is not None:
        item = DatasetItem.objects.filter(
            dataset=dataset,
            content_type=ContentType.objects.get_for_model(Recording, for_concrete_model=False),
            object_id=str(recording.pk),
        ).first()
    if item is None:
        raise HttpError(404, "No such member")
    return item, normalized


def _approvals_required(dataset: Dataset) -> int | None:
    from recordings.submissions import get_ingest_profile

    profile = get_ingest_profile(dataset.submission_profile) if pools.is_pool(dataset) else None
    return profile.required_approvals if profile is not None else None


def _member_review_out(item: DatasetItem, recording_hash: str, user) -> dict:
    from library.models import MemberApproval

    approvals = MemberApproval.objects.filter(item=item)
    return {
        "hash": recording_hash,
        "released": item.release_id is not None,
        "approvals": approvals.count(),
        "approved_by_me": approvals.filter(reviewer=user).exists(),
    }


@api.get("/datasets/{dataset_id}/reviews/", response=DatasetReviewOut)
def list_dataset_reviews(request, dataset_id: str):
    """Every recording member's approvals and whether the caller gave one, for the dataset's managers.

    Counts only: which curators approved a member is the run's sign-off record, not something one
    curator reads about another. A member the item listing leaves out is left out here, and so is a
    lapsed one the caller does not read, which the listing names by its item id alone and a review by hash.
    """
    from library.models import MemberApproval
    from recordings.models import Recording

    user = _require_auth(request)
    dataset = _get_reviewed_dataset(user, dataset_id)
    recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
    items = list(_listed_dataset_items(dataset, user).filter(content_type=recording_ct))
    unshared = _unshared_member_ids(dataset, recording_ct, {item.object_id for item in items}, user)
    items = [item for item in items if is_integer_key(item.object_id) and item.object_id not in unshared]
    names = dict(
        _reviewable_recordings(user)
        .filter(pk__in=[int(item.object_id) for item in items])
        .values_list("pk", "stored_name")
    )
    counts: dict[int, int] = {}
    mine: set[int] = set()
    for item_id, reviewer_id in MemberApproval.objects.filter(item__in=items).values_list("item_id", "reviewer_id"):
        counts[item_id] = counts.get(item_id, 0) + 1
        if reviewer_id == user.pk:
            mine.add(item_id)
    members = [
        {
            "hash": names[int(item.object_id)].split(".", 1)[0],
            "released": item.release_id is not None,
            "approvals": counts.get(item.pk, 0),
            "approved_by_me": item.pk in mine,
        }
        for item in items
        if int(item.object_id) in names
    ]
    members.sort(key=lambda member: member["hash"])
    log_activity(verb="library.dataset.review.read", target=dataset, metadata={"member_count": len(members)})
    return {"approvals_required": _approvals_required(dataset), "members": members}


@api.post("/datasets/{dataset_id}/reviews/{recording_hash}/approval", response={201: MemberReviewOut})
def approve_dataset_member(request, dataset_id: str, recording_hash: str):
    """Approve an unreleased member for release. Idempotent for the same curator; a released member answers 409."""
    from library.models import MemberApproval

    user = _require_auth(request)
    dataset = _get_reviewed_dataset(user, dataset_id)
    item, normalized = _recording_member(dataset, recording_hash, user)
    if item.release_id is not None:
        raise HttpError(409, "The member has already been released")
    try:
        with transaction.atomic():
            MemberApproval.objects.get_or_create(item=item, reviewer=user)
            log_activity(verb="library.dataset.member.approval.create", target=item)
    except IntegrityError:
        # A concurrent approval by the same curator landed first and the member is approved either way; the
        # annotation rolled back with the block, so it is written again.
        log_activity(verb="library.dataset.member.approval.create", target=item)
    return 201, _member_review_out(item, normalized, user)


@api.delete("/datasets/{dataset_id}/reviews/{recording_hash}/approval", response=MemberReviewOut)
def withdraw_dataset_member_approval(request, dataset_id: str, recording_hash: str):
    """Withdraw the caller's approval of an unreleased member; a released member answers 409."""
    from library.models import MemberApproval

    user = _require_auth(request)
    dataset = _get_reviewed_dataset(user, dataset_id)
    item, normalized = _recording_member(dataset, recording_hash, user)
    if item.release_id is not None:
        raise HttpError(409, "The member has already been released")
    with transaction.atomic():
        for approval in MemberApproval.objects.filter(item=item, reviewer=user):
            approval.delete()
        log_activity(verb="library.dataset.member.approval.delete", target=item)
    return _member_review_out(item, normalized, user)


@api.post("/datasets/{dataset_id}/reviews/{recording_hash}/veto", response={204: None})
def veto_dataset_member(request, dataset_id: str, recording_hash: str, payload: VetoIn):
    """Veto a member for identifying content: removed at once, released or not.

    A pooled recording vetoed in its pool is deleted with its file; anything else leaves only this
    dataset (``library.release.veto_member``). One curator's veto is
    final and cannot be undone. The reason is a code from ``VetoReason`` and is the only thing
    recorded about why; free text would describe the patient.
    """
    from library.models import VetoReason
    from library.release import veto_member

    user = _require_auth(request)
    dataset = _get_reviewed_dataset(user, dataset_id)
    if payload.reason not in VetoReason.values:
        raise HttpError(400, "Unknown veto reason")
    item, _normalized = _recording_member(dataset, recording_hash, user)
    with transaction.atomic():
        # Before the deletion, so the membership's key is still there to target; what went is added after.
        log_activity(
            verb="library.dataset.member.veto",
            target=item,
            metadata={"reason": payload.reason, "released": item.release_id is not None},
        )
        try:
            removed = veto_member(item)
        except OSError as exc:
            raise HttpError(500, "The recording's file could not be removed; nothing was changed") from exc
        log_activity(verb="library.dataset.member.veto", metadata={"removed": removed})
    return 204, None


# ---------------------------------------------------------------------------
# Dataset item membership
# ---------------------------------------------------------------------------


@api.get("/datasets/{dataset_id}/items/", response=list[DatasetItemOut])
def list_dataset_items(
    request,
    dataset_id: str,
    content_type_id: int | None = Query(None, description="Filter by content type"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    share_token: str | None = None,
):
    """List items in the dataset.

    Requires read access to the dataset.  Unauthenticated access is allowed
    when a valid *share_token* is provided.
    """
    from epicurrents.permissions import can_read_object
    from library.release import order_dataset_members

    user = getattr(request, "user", None)
    if not (user and getattr(user, "is_authenticated", False)):
        if not (share_token or "").strip():
            raise HttpError(401, "Authentication credentials were not provided")
        user = None
    dataset = _get_active_dataset(dataset_id, user, share_token=share_token)
    if not (
        (user and getattr(user, "is_superuser", False))
        or (user and dataset.author_id == user.pk)
        or can_read_object(user=user, obj=dataset, share_token=share_token)
    ):
        raise HttpError(403, "You do not have permission to view this dataset")
    from library.release import is_dataset_manager

    manages = is_dataset_manager(user, dataset)
    qs = _listed_dataset_items(dataset, user, share_token)
    # Folder by folder, the members a manager arranged first and the rest by name, ties by the member's hash, gated
    # or not: added_at is an arrival order, which a gated dataset's release month hides and no other listing has a
    # reason to show, and a position is written by a manager's order action alone. The order is total, so offset
    # paging neither repeats nor skips a member, and it is applied to the whole member set before the page is sliced.
    qs = order_dataset_members(qs, dataset, user)
    if dataset.release_gated:
        qs = qs.select_related("release")
    if content_type_id is not None:
        qs = qs.filter(content_type_id=content_type_id)
    items = list(qs[offset : offset + limit])
    log_activity(
        verb="library.dataset.item.list",
        target=dataset,
        metadata={
            "content_type_id": content_type_id,
            "limit": limit,
            "offset": offset,
            "returned_count": len(items),
            "share_token_used": bool((share_token or "").strip()),
        },
    )
    rows = _enrich_collection_items(items, user)
    if dataset.release_gated:
        month_by_item = {item.pk: (item.release.release_month if item.release_id else None) for item in items}
        for row in rows:
            row["release_month"] = month_by_item.get(row["id"])
            if not manages:
                # The time a member was added is its ingest time; a reader gets
                # the release month here as everywhere else.
                row["added_at"] = row["release_month"]
    elif user is None:
        # A member is often added as it is uploaded, so the exact time would undo the month a recording's upload
        # time is served to. A token's reader may be anyone, where a grantee is someone the sharer chose.
        for row in rows:
            row["added_at"] = _to_month(row["added_at"])
    # The item id addresses a row for removal and placement, which take write access, so it goes to the dataset's
    # managers alone, gated or not: to any other reader it would count the deployment's memberships in add order.
    if manages:
        _withhold_unshared_members(rows, dataset, user)
    _null_sequential_ids(rows, user, all_rows=not manages)
    return rows


def _withhold_unshared_members(rows: list[dict], dataset: Dataset, user) -> None:
    """Null what names a member on a manager's rows whose membership lapsed and whose member they do not read.

    A manager is listed every member so they can remove one, and the item id is enough for that: once the adder may
    no longer share a member, its name and hash would tell the manager about an object nobody shares with them. The
    page's rows only, so it costs what the page holds.
    """
    by_type: dict[int, set[str]] = {}
    for row in rows:
        by_type.setdefault(row["content_type_id"], set()).add(str(row[MEMBER_PK]))
    unshared = {
        (content_type_id, key)
        for content_type_id, object_ids in by_type.items()
        for key in _unshared_member_ids(dataset, ContentType.objects.get_for_id(content_type_id), object_ids, user)
    }
    for row in rows:
        if (row["content_type_id"], str(row[MEMBER_PK])) in unshared:
            for field in (
                "object_name",
                "object_hash",
                "media_type",
                "file_extension",
                "is_supported",
                "platform_pass",
            ):
                row[field] = None


def _unshared_member_ids(dataset: Dataset, member_ct, object_ids, user) -> set[str]:
    """The members of *dataset* among *object_ids*, of *member_ct*, that no route may name to *user*, a manager: the
    membership lapsed and they do not read the member some other way. Superusers read everything, so none for them."""
    from epicurrents.permissions import get_read_access_results
    from library.permissions import lapsed_member_ids

    if getattr(user, "is_superuser", False):
        return set()
    model = member_ct.model_class()
    lapsed = lapsed_member_ids(dataset, member_ct, object_ids)
    if not lapsed or model is None:
        return set()
    objects = list(model._base_manager.filter(pk__in=[key for key in lapsed if is_integer_key(key)]))
    readable = set(get_read_access_results(user, objects))
    readable |= {str(obj.pk) for obj in objects if getattr(obj, "author_id", None) == user.pk}
    return lapsed - readable


#: The most tags a browser row carries; the rest are listed by ``GET /recording-tags/``.
BROWSE_ROW_TAGS = 3


def _browse_facts(request, dataset: Dataset, user, share_token: str | None) -> tuple:
    """The subject schema the caller is shown, the browser filters of *request*'s query, and the facts and tag rows
    of the members the caller can read, as ``library.browse.member_facts`` gives them. A filter not allowed is 400.
    """
    from library.browse import member_facts, member_recording_ids, parse_filters
    from library.subjects import shown_schema

    members, _manager = _visible_members(dataset, user, share_token)
    schema = shown_schema(dataset, user)
    try:
        filters = parse_filters(request.GET, schema, tags_allowed=user is not None)
    except ValueError as exc:
        raise HttpError(400, f"Unknown filter: {exc}") from exc
    from library.release import is_dataset_manager

    # A non-manager's members are already the ones they read; a manager's listing holds every member.
    facts, tag_rows = member_facts(
        member_recording_ids(members),
        dataset=dataset,
        schema=schema,
        user=user,
        share_token=share_token,
        decided=not is_dataset_manager(user, dataset),
    )
    return schema, filters, facts, tag_rows


@api.get("/datasets/{dataset_id}/browse/", response=DatasetBrowseOut)
def browse_dataset(
    request,
    dataset_id: str,
    sort: str = Query("order", description="A sort key, prefixed with '-' for descending"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    share_token: str | None = None,
):
    """One page of the dataset's recordings with their ingest metadata, for the dataset browser.

    The same access and the same members as the item listing, recordings only. Sort keys are an
    allowlist (``library.browse.SORT_KEYS``, and ``subject.<key>`` for each subject field shown), and
    none of them orders by arrival; the default, ``order``, is the item listing's own, the members a manager
    arranged first. ``modality``, ``subject.<key>`` and ``tag`` (a tag id) filter the rows and may
    repeat: any of a dimension's values, every one of the tags. A number field filters by ``subject.<key>.min`` and
    ``subject.<key>.max`` instead. The facets count each value under the other filters, and give a number field's
    lowest and highest value (``library.browse.facet_counts``). A member the caller cannot read is in neither the
    rows nor the counts.
    """
    from epicurrents.permissions import can_read_object
    from library.browse import browse_rows, facet_counts, matching_ids, parse_sort
    from library.release import release_months_by_id
    from library.subjects import values_by_object_id
    from recordings.api.v1.ninja import _resolve_display_name, _visible_created_at
    from recordings.models import Recording

    user = getattr(request, "user", None)
    if not (user and getattr(user, "is_authenticated", False)):
        if not (share_token or "").strip():
            raise HttpError(401, "Authentication credentials were not provided")
        user = None
    dataset = _get_active_dataset(dataset_id, user, share_token=share_token)
    if not (
        (user and getattr(user, "is_superuser", False))
        or (user and dataset.author_id == user.pk)
        or can_read_object(user=user, obj=dataset, share_token=share_token)
    ):
        raise HttpError(403, "You do not have permission to view this dataset")
    schema, filters, facts, tag_rows = _browse_facts(request, dataset, user, share_token)
    try:
        sort_key, descending = parse_sort(sort, [field["key"] for field in schema])
    except ValueError as exc:
        raise HttpError(400, "Unknown sort key") from exc
    member_ids = matching_ids(facts, filters)
    count = len(member_ids)
    facets = facet_counts(facts, filters, schema, tag_rows=tag_rows)
    rows = browse_rows(member_ids, sort=sort_key, descending=descending, dataset=dataset, schema=schema, user=user)
    recordings = list(rows[offset : offset + limit])
    log_activity(
        verb="library.dataset.recording.list",
        target=dataset,
        metadata={
            "sort": sort_key,
            "descending": descending,
            "limit": limit,
            "offset": offset,
            "filters": filters.fields,
            "returned_count": len(recordings),
            "share_token_used": bool((share_token or "").strip()),
        },
    )
    superuser = user is not None and getattr(user, "is_superuser", False)
    user_pk = user.pk if user is not None else None
    exact_pks = {rec.pk for rec in recordings if superuser or rec.author_id == user_pk}
    recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
    months = release_months_by_id(recording_ct, [rec.pk for rec in recordings if rec.pk not in exact_pks])
    subject_values = values_by_object_id(dataset, recording_ct, [rec.pk for rec in recordings], schema)
    # Every row is a member the caller was found able to read, so the tags need no second check.
    page_ids = [rec.pk for rec in recordings]
    tags = (
        tags_on_objects(user, recording_ct, page_ids, readable={str(pk) for pk in page_ids}) if user is not None else {}
    )
    items = [
        {
            "hash": rec.stored_name.split(".", 1)[0],
            "display_name": _resolve_display_name(rec),
            "modality": rec.modality,
            "file_extension": rec.file_extension,
            "public_source": rec.public_source,
            "created_at": _visible_created_at(rec, exact=rec.pk in exact_pks, release_month=months.get(str(rec.pk))),
            "duration": rec.duration,
            "channel_count": rec.channel_count,
            "sampling_rate_max": rec.sampling_rate_max,
            "sampling_rate_min": rec.sampling_rate_min,
            "channel_layout": rec.channel_layout,
            "deidentification_version": rec.deidentification_version,
            "subject": subject_values.get(str(rec.pk), {}),
            "tags": tags.get(str(rec.pk), [])[:BROWSE_ROW_TAGS],
            "tag_count": len(tags.get(str(rec.pk), [])),
        }
        for rec in recordings
    ]
    return {"count": count, "subject_fields": schema, "facets": facets, "items": items}


def _subject_rule(rule, *args):
    """Run a ``library.subjects`` rule, answering its refusal with the status it names."""
    from library.subjects import SubjectError

    try:
        return rule(*args)
    except SubjectError as exc:
        raise HttpError(exc.status, exc.message) from exc


@api.get("/datasets/{dataset_id}/subject-schema/", response=SubjectSchemaOut)
def get_dataset_subject_schema(request, dataset_id: str, share_token: str | None = None):
    """The dataset's subject schema as the caller is shown it: its displayed fields to a reader who does not manage a
    dataset that is release-gated or has had a release."""
    from epicurrents.permissions import can_read_object
    from library.subjects import shown_schema

    user = getattr(request, "user", None)
    if not (user and getattr(user, "is_authenticated", False)):
        if not (share_token or "").strip():
            raise HttpError(401, "Authentication credentials were not provided")
        user = None
    dataset = _get_active_dataset(dataset_id, user, share_token=share_token)
    if not (
        (user and getattr(user, "is_superuser", False))
        or (user and dataset.author_id == user.pk)
        or can_read_object(user=user, obj=dataset, share_token=share_token)
    ):
        raise HttpError(403, "You do not have permission to view this dataset")
    log_activity(
        verb="library.dataset.subject_schema.read",
        target=dataset,
        metadata={"share_token_used": bool((share_token or "").strip())},
    )
    return {"fields": shown_schema(dataset, user)}


@api.put("/datasets/{dataset_id}/subject-schema/", response=SubjectSchemaWriteOut)
def update_dataset_subject_schema(request, dataset_id: str, payload: SubjectSchemaIn):
    """Replace the dataset's subject schema; dataset managers only.

    Refused once the dataset's pool is filling, when the new schema drops a field or a choice a member
    still carries, and when it changes which fields a dataset with a release displays.
    ``warnings`` flags a label or a choice that looks like an identifier.
    """
    from library import subjects
    from library.release import is_dataset_manager

    user = _require_auth(request)
    dataset = _get_active_dataset(dataset_id, user)
    if not is_dataset_manager(user, dataset):
        raise HttpError(403, "Only the dataset's managers may change its subject schema")
    schema = _subject_rule(subjects.validate_schema, payload.fields)
    with transaction.atomic():
        # The pool writes and the submission path take the same lock, so the pool cannot fill in between.
        dataset = Dataset.objects.select_for_update().get(pk=dataset.pk)
        _subject_rule(subjects.ensure_schema_change_allowed, dataset, schema)
        DatasetMeta.objects.update_or_create(dataset=dataset, defaults={"subject_schema": schema})
        log_activity(
            verb="library.dataset.subject_schema.update",
            target=dataset,
            metadata={
                "field_count": len(schema),
                "choice_count": sum(len(field.get("choices", ())) for field in schema),
            },
        )
    return {"fields": schema, "warnings": subjects.schema_warnings(schema)}


@api.patch("/datasets/{dataset_id}/recordings/{recording_hash}/subject/", response=MemberSubjectOut)
def update_dataset_member_subject(request, dataset_id: str, recording_hash: str, payload: MemberSubjectIn):
    """Set or clear a member's subject values; dataset managers only.

    Each value must be one of its field's choices. A released member of a release-gated dataset keeps
    its values. The audit trail records that the values changed and how many, never what they are.
    """
    from library import subjects
    from library.models import DatasetItemSubject
    from library.release import is_dataset_manager

    user = _require_auth(request)
    dataset = _get_active_dataset(dataset_id, user)
    if not is_dataset_manager(user, dataset):
        raise HttpError(403, "Only the dataset's managers may set subject values")
    item, _normalized = _recording_member(dataset, recording_hash, user)
    with transaction.atomic():
        # Under the schema write's lock, so the values are checked against the schema they are stored under.
        dataset = Dataset.objects.select_for_update().get(pk=dataset.pk)
        # Read again under the lock a release run takes, so a member released since it was resolved is seen as one.
        item = DatasetItem.objects.filter(pk=item.pk).first()
        if item is None:
            raise HttpError(404, "No such member")
        _subject_rule(subjects.ensure_values_editable, dataset, item)
        row = DatasetItemSubject.objects.filter(item=item).first()
        current = row.values if row is not None else {}
        values = _subject_rule(subjects.apply_values, subjects.schema_of(dataset), current, payload.values)
        if values != current:
            if not values:
                row.delete()
            elif row is None:
                DatasetItemSubject.objects.create(item=item, values=values)
            else:
                row.values = values
                row.save(update_fields=["values", "modified_at"])
        log_activity(
            verb="library.dataset.member.subject.update",
            target=item,
            metadata={
                "set_count": sum(1 for value in payload.values.values() if value is not None),
                "cleared_count": sum(1 for value in payload.values.values() if value is None),
            },
        )
    return {"values": values}


def _visible_members(dataset: Dataset, user, share_token: str | None, *, item_id: int | None = None) -> tuple:
    """The unordered ``DatasetItem`` queryset of *dataset* this caller may see, and whether they manage it.

    The single membership rule behind every listing of a dataset's members. A gated dataset lists
    unreleased members to its managers only. A member gated elsewhere is listed only to whom the
    gate would let read it: nothing gated to a share-token request, nothing unreleased to a
    non-manager, whichever dataset the listing is of. Ordering is the caller's, and a listing of a
    gated dataset to a reader who does not manage it must not order by arrival.

    A reader who does not manage the dataset is listed only the members it conveys to them, and those they read
    some other way (:func:`_members_conveyed_to`): a member whose adder may no longer share it, or every member of a
    dataset the caller reads only through another dataset, would otherwise be named to someone it is not shared with.
    Managers are listed every member, since a member that is not listed cannot be removed.

    *item_id* narrows the answer to that member, and the gate is then asked about it alone.
    """
    from library.release import is_dataset_manager

    qs = DatasetItem.objects.filter(dataset=dataset)
    if item_id is not None:
        qs = qs.filter(pk=item_id)
    manages = is_dataset_manager(user, dataset)
    manager = True
    if dataset.release_gated:
        manager = manages
        if not manager:
            qs = qs.filter(release__isnull=False)
    for member_ct, hidden in _gate_hidden_members(qs, user, share_token).items():
        qs = qs.exclude(content_type=member_ct, object_id__in=hidden)
    if not manages:
        qs = qs.filter(pk__in=_members_conveyed_to(dataset, user, share_token))
    return qs, manager


def _members_conveyed_to(dataset: Dataset, user, share_token: str | None):
    """The ids of *dataset*'s items a non-manager is listed: those it conveys to them, and those they read otherwise.

    The dataset conveys a member when its own grants reach the caller (``dataset_conveys_read``) and the membership
    still conveys (``conveying_memberships``), which the database decides inside the listing's own query, so a page
    costs no more for a larger dataset than the query does. A member it does not convey is listed when the caller
    reads it some other way: authored it, or reads it through a grant. Those are narrowed in the database to the
    caller's read candidates (``read_candidate_filter``, and a presented token's own rows) before the resolver decides
    them a chunk at a time, so a dataset whose members have all lapsed costs what the caller holds on them, not what
    it holds. A member type whose candidates cannot be named is decided member by member, as before.
    """
    from itertools import batched

    from django.db.models import CharField, Exists, OuterRef, Q
    from django.db.models.functions import Cast

    from epicurrents.listings import READ_PAGE_CHUNK
    from epicurrents.models import AccessRight
    from epicurrents.permissions import get_read_access_results, read_candidate_filter
    from library.permissions import conveying_memberships, dataset_conveys_read

    items = DatasetItem.objects.filter(dataset=dataset)
    conveys = dataset_conveys_read(user, dataset, share_token)
    if conveys:
        # The lapsed memberships are named once, here, so the listing's own query excludes a list of keys rather than
        # deciding every membership of the dataset again inside its sort.
        lapsed = items.exclude(pk__in=conveying_memberships(items).values("pk"))
        lapsed_pks: dict[int, list[int]] = {}
        for pk, content_type_id in lapsed.values_list("pk", "content_type_id"):
            lapsed_pks.setdefault(content_type_id, []).append(pk)
        if not lapsed_pks:
            return items.values("pk")
        rest = {content_type_id: lapsed.filter(content_type_id=content_type_id) for content_type_id in lapsed_pks}
    else:
        rest = {
            content_type_id: items.filter(content_type_id=content_type_id)
            for content_type_id in items.values_list("content_type_id", flat=True).distinct().order_by()
        }
    user_pk = getattr(user, "pk", None) if user is not None and getattr(user, "is_authenticated", False) else None
    token_value = (share_token or "").strip()
    readable_items: set[int] = set()
    for content_type_id, of_type in rest.items():
        member_ct = ContentType.objects.get_for_id(content_type_id)
        model = member_ct.model_class()
        if model is None:
            continue
        candidates = read_candidate_filter(user, member_ct, "object_id")
        if candidates is not None:
            narrowed = candidates
            if token_value:
                narrowed |= Q(
                    object_id__in=AccessRight.objects.active()
                    .filter(content_type=member_ct, public_share_token=token_value, can_read=True)
                    .values("object_id")
                )
            if user_pk is not None and any(field.attname == "author_id" for field in model._meta.concrete_fields):
                written = (
                    model._base_manager.filter(author_id=user_pk)
                    .alias(member_key=Cast("pk", CharField()))
                    .filter(member_key=OuterRef("object_id"))
                )
                narrowed |= Exists(written)
            of_type = of_type.filter(narrowed)
        pairs = list(of_type.values_list("pk", "object_id"))
        keys = {object_id for _, object_id in pairs}
        if model._meta.pk.get_internal_type() in ("AutoField", "BigAutoField", "IntegerField", "BigIntegerField"):
            keys = {key for key in keys if is_integer_key(key)}
        readable: set[str] = set()
        for chunk in batched(sorted(keys), READ_PAGE_CHUNK):
            objects = list(model._base_manager.filter(pk__in=chunk))
            if user_pk is not None:
                readable |= {str(obj.pk) for obj in objects if getattr(obj, "author_id", None) == user_pk}
            readable |= set(get_read_access_results(user, objects, share_token=share_token))
        readable_items |= {pk for pk, object_id in pairs if object_id in readable}
    if conveys:
        hidden = [pk for pks in lapsed_pks.values() for pk in pks if pk not in readable_items]
        if len(hidden) + len(readable_items) < items.count():
            return items.exclude(pk__in=hidden).values("pk")
    return items.filter(pk__in=readable_items).values("pk")


def _gate_hidden_members(items, user, share_token: str | None) -> dict:
    """Per gated member type, the ids among the ``DatasetItem`` queryset *items* the gate hides from this caller."""
    from django.apps import apps

    from library.release import hidden_member_ids
    from recordings.models import Recording

    models = [Recording]
    if apps.is_installed("media"):
        models.append(apps.get_model("media", "MediaFile"))
    hidden = {}
    for model in models:
        member_ct = ContentType.objects.get_for_model(model, for_concrete_model=False)
        ids = items.filter(content_type=member_ct).values_list("object_id", flat=True)
        found = hidden_member_ids(user, member_ct, list(ids), share_token)
        if found:
            hidden[member_ct] = found
    return hidden


def _null_sequential_ids(rows: list[dict], user, *, all_rows: bool, authored_only: bool = False) -> None:
    """Null ``id`` where the caller cannot act on the row with it, and a dataset row's ``position`` with it.

    The item id is sequential, in add order, so a caller who holds it can count the deployment's memberships. It
    addresses a row for removal and placement and is served for nothing else. A position is of use only to a
    caller who can arrange the row, which takes the id, and to anyone else would count the members arranged ahead
    of it, hidden ones included. Every row when *all_rows*: a reader
    of a dataset who does not manage it. Otherwise the rows of pooled recordings, unless the caller is a superuser
    or manages a pool holding them; and with *authored_only*, which the tag surfaces pass since a tag has no
    manager of its members, every row whose object the caller did not write as well.

    The member's own primary key is on no row to null: the rows carry it under ``MEMBER_PK`` for the decisions
    here, and no response schema serves it to anyone, a superuser included.
    """
    from library.release import pooled_ids
    from recordings.models import Recording

    def withhold(row: dict) -> None:
        row["id"] = None
        if "position" in row:
            row["position"] = None

    if all_rows or user is None or not getattr(user, "is_authenticated", False):
        for row in rows:
            withhold(row)
        return
    if getattr(user, "is_superuser", False):
        return
    recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
    recording_ids = [row[MEMBER_PK] for row in rows if row["content_type_id"] == recording_ct.pk and row[MEMBER_PK]]
    pooled = pooled_ids(recording_ct, recording_ids)
    managed = _managed_pool_member_ids(user, recording_ct, pooled) if pooled else set()
    authored = _authored_keys(rows, user) if authored_only else None
    for row in rows:
        key = (row["content_type_id"], row[MEMBER_PK])
        is_recording = row["content_type_id"] == recording_ct.pk
        if is_recording and row[MEMBER_PK] in managed:
            continue
        if (is_recording and row[MEMBER_PK] in pooled) or (authored is not None and key not in authored):
            withhold(row)


def _authored_keys(rows: list[dict], user) -> set[tuple[int, str]]:
    """The content type id and primary key of the rows whose object *user* wrote, one query per content type.

    An object whose model carries no ``author_id`` has no author to be, so its row is never among them.
    """
    by_type: dict[int, set[str]] = {}
    for row in rows:
        if row[MEMBER_PK] and is_integer_key(row[MEMBER_PK]):
            by_type.setdefault(row["content_type_id"], set()).add(row[MEMBER_PK])
    authored: set[tuple[int, str]] = set()
    for content_type_id, object_ids in by_type.items():
        model = ContentType.objects.get_for_id(content_type_id).model_class()
        if model is None or not any(field.attname == "author_id" for field in model._meta.concrete_fields):
            continue
        mine = model._default_manager.filter(pk__in=object_ids, author_id=user.pk).values_list("pk", flat=True)
        authored.update((content_type_id, str(pk)) for pk in mine)
    return authored


def _managed_pool_member_ids(user, recording_ct, object_ids: set[str]) -> set[str]:
    """The ids among *object_ids* that are members of a live pool *user* manages."""
    from library.release import is_dataset_manager

    if user is None or not getattr(user, "is_authenticated", False):
        return set()
    rows = DatasetItem.objects.filter(
        content_type=recording_ct, object_id__in=object_ids, dataset__deleted_at__isnull=True
    ).exclude(dataset__submission_profile="")
    by_dataset: dict[int, set[str]] = {}
    for object_id, dataset_id in rows.values_list("object_id", "dataset_id"):
        by_dataset.setdefault(dataset_id, set()).add(str(object_id))
    managed: set[str] = set()
    for dataset in Dataset.objects.filter(pk__in=by_dataset):
        if is_dataset_manager(user, dataset):
            managed |= by_dataset[dataset.pk]
    return managed


@api.post("/datasets/{dataset_id}/items/", response={201: DatasetItemOut})
def add_dataset_item(request, dataset_id: str, payload: CollectionItemIn):
    """Add an object to the dataset.

    Requires write access to the dataset. The caller must also be able to
    share the referenced object (403 otherwise), since the dataset shares it with
    its readers for as long as the caller may. A release-gated dataset takes only its author's
    own objects, whoever adds them (409 otherwise). The new member is unsorted:
    it takes no place in the manual order until a manager gives it one.
    ``object_id`` is read as on ``add_item``.
    """
    from epicurrents.permissions import can_write_object

    user = _require_auth(request)
    dataset = _get_active_dataset(dataset_id, user)
    if not can_write_object(user=user, obj=dataset):
        raise HttpError(403, "You do not have permission to modify this dataset")
    _pool_rule(pools.ensure_membership_editable, dataset)

    ct = ContentType.objects.filter(pk=payload.content_type_id).first()
    if ct is None:
        raise HttpError(404, f"ContentType {payload.content_type_id} not found")

    object_id = _resolve_item_object_id(ct, payload.object_id)

    # A dataset conveys read access to its members, so adding an object shares it: the caller must be able to share
    # it, and an object a workflow holds is refused.
    member = _check_item_shareable(user=user, ct=ct, object_id=object_id)
    refusal = share_refusal(member)
    if refusal:
        raise HttpError(409, refusal)
    if dataset.release_gated:
        from library.release import membership_refusal

        refusal = membership_refusal(dataset, member)
        if refusal:
            raise HttpError(409, refusal)

    with transaction.atomic():
        item, created = DatasetItem.objects.get_or_create(
            dataset=dataset,
            content_type=ct,
            object_id=object_id,
            defaults={"added_by": user},
        )
        if not created:
            raise HttpError(409, "This object is already in the dataset")
        log_activity(verb="library.dataset.item.add", target=item)

    row = _enrich_collection_items([item], user)[0]
    _null_sequential_ids([row], user, all_rows=False)
    return 201, row


@api.delete("/datasets/{dataset_id}/items/{item_id}/")
def remove_dataset_item(request, dataset_id: str, item_id: int):
    """Remove an item from the dataset.

    Requires write access to the dataset. An item the caller's listing leaves out answers 404. An unreleased member
    of a release-gated dataset is removed by the author or a superuser only, since removing it ends the gate for that member (2d-06).
    """
    from epicurrents.permissions import can_modify_object, can_write_object

    user = _require_auth(request)
    dataset = _get_active_dataset(dataset_id, user)
    if not can_write_object(user=user, obj=dataset):
        raise HttpError(403, "You do not have permission to modify this dataset")

    item = DatasetItem.objects.filter(pk=item_id, dataset=dataset).first()
    if item is None:
        raise HttpError(404, "Item not found in this dataset")
    _listed_dataset_row(item, dataset, user)
    _pool_rule(pools.ensure_membership_editable, dataset)
    if dataset.release_gated and item.release_id is None and not can_modify_object(user=user, obj=dataset):
        raise HttpError(403, "Only the dataset's author or a superuser may remove an unreleased member")

    with transaction.atomic():
        log_activity(verb="library.dataset.item.remove", target=item)
        item.delete()
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Dataset folders and item placement
# ---------------------------------------------------------------------------


class DatasetFolderIn(Schema):
    """Payload for creating a dataset folder."""

    name: str
    parent_id: int | None = None
    position: int = 0


class DatasetFolderPatchIn(Schema):
    """Payload for partial update of a dataset folder.

    ``parent_id`` distinguishes absent (leave in place) from explicit null (move to the dataset
    root) via ``exclude_unset``, like the other patch schemas.
    """

    name: str | None = None
    parent_id: int | None = None
    position: int | None = None


class DatasetFolderOut(Schema):
    """Dataset folder response."""

    id: int
    # Null for a reader without an account, who holds the dataset by its hash and share token only.
    dataset_id: int | None
    parent_id: int | None
    name: str
    position: int
    created_at: datetime
    modified_at: datetime


class DatasetFolderWriteOut(DatasetFolderOut):
    """A folder create or update response plus free-text warnings for ``name``."""

    warnings: list[NameWarningOut] = []


class MoveDatasetItemIn(Schema):
    """Payload for placing a dataset item in a folder; null means the dataset root."""

    folder_id: int | None = None


def _get_dataset_folder(dataset: Dataset, folder_id: int) -> DatasetFolder:
    """Return the folder scoped to *dataset* or raise 404."""
    folder = DatasetFolder.objects.filter(pk=folder_id, dataset=dataset).first()
    if folder is None:
        raise HttpError(404, "Folder not found in this dataset")
    return folder


def _folder_write_out(folder: DatasetFolder, warnings: list[dict]) -> dict:
    """Serialise a folder for a create or update response, with the free-text warnings beside it."""
    return {
        "id": folder.pk,
        "dataset_id": folder.dataset_id,
        "parent_id": folder.parent_id,
        "name": folder.name,
        "position": folder.position,
        "created_at": folder.created_at,
        "modified_at": folder.modified_at,
        "warnings": warnings,
    }


def _subtree_folder_ids(root_id: int) -> set[int]:
    """Return the ids of *root_id* and every folder beneath it in the tree."""
    ids = {root_id}
    frontier = [root_id]
    while frontier:
        children = list(DatasetFolder.objects.filter(parent_id__in=frontier).values_list("pk", flat=True))
        frontier = [pk for pk in children if pk not in ids]
        ids.update(frontier)
    return ids


@api.get("/datasets/{dataset_id}/folders/", response=list[DatasetFolderOut])
def list_dataset_folders(request, dataset_id: str, share_token: str | None = None):
    """List the dataset's folder tree as a flat list.

    Ordered by (parent, position, name) so siblings arrive in display order; the frontend
    assembles the tree from ``parent_id``. Read access mirrors the dataset's, share tokens
    included.
    """
    from epicurrents.permissions import can_read_object

    user = getattr(request, "user", None)
    if not (user and getattr(user, "is_authenticated", False)):
        if not (share_token or "").strip():
            raise HttpError(401, "Authentication credentials were not provided")
        user = None
    dataset = _get_active_dataset(dataset_id, user, share_token=share_token)
    if not (
        (user and getattr(user, "is_superuser", False))
        or (user and dataset.author_id == user.pk)
        or can_read_object(user=user, obj=dataset, share_token=share_token)
    ):
        raise HttpError(403, "You do not have permission to view this dataset")
    # The key last, so siblings sharing a position and a name are walked in the order the item listing ranks them
    # by (library.release.folder_ranks).
    folders = list(DatasetFolder.objects.filter(dataset=dataset).order_by("parent_id", "position", "name", "pk"))
    log_activity(
        verb="library.dataset.folder.list",
        target=dataset,
        metadata={
            "returned_count": len(folders),
            "share_token_used": bool((share_token or "").strip()),
        },
    )
    if user is None:
        # Without an account the times go to the month, as the dataset's own do, and the dataset key stays out: the
        # reader holds the dataset by its hash.
        return [
            {
                "id": folder.pk,
                "dataset_id": None,
                "parent_id": folder.parent_id,
                "name": folder.name,
                "position": folder.position,
                "created_at": _to_month(folder.created_at),
                "modified_at": _to_month(folder.modified_at),
            }
            for folder in folders
        ]
    return folders


@api.post("/datasets/{dataset_id}/folders/", response={201: DatasetFolderWriteOut})
def create_dataset_folder(request, dataset_id: str, payload: DatasetFolderIn):
    """Create a folder in the dataset's tree. Requires write access to the dataset.

    ``warnings`` flags a name that looks like an identifier.
    """
    from epicurrents.permissions import can_write_object

    user = _require_auth(request)
    dataset = _get_active_dataset(dataset_id, user)
    if not can_write_object(user=user, obj=dataset):
        raise HttpError(403, "You do not have permission to modify this dataset")

    name = (payload.name or "").strip()
    if not name:
        raise HttpError(422, "Folder name cannot be empty")
    parent = _get_dataset_folder(dataset, payload.parent_id) if payload.parent_id is not None else None

    with transaction.atomic():
        folder = DatasetFolder.objects.create(
            dataset=dataset,
            parent=parent,
            name=name,
            position=payload.position,
        )
        log_activity(verb="library.dataset.folder.create", target=folder)
    return 201, _folder_write_out(folder, name_warnings(name=name))


@api.patch("/datasets/{dataset_id}/folders/{folder_id}/", response=DatasetFolderWriteOut)
def update_dataset_folder(request, dataset_id: str, folder_id: int, payload: DatasetFolderPatchIn):
    """Rename, move, or reposition a folder. Requires write access to the dataset.

    ``warnings`` flags a new name that looks like an identifier.
    """
    from epicurrents.permissions import can_write_object

    user = _require_auth(request)
    dataset = _get_active_dataset(dataset_id, user)
    if not can_write_object(user=user, obj=dataset):
        raise HttpError(403, "You do not have permission to modify this dataset")
    folder = _get_dataset_folder(dataset, folder_id)

    patch = payload.model_dump(exclude_unset=True)
    warnings: list[dict] = []
    if "name" in patch:
        name = (patch["name"] or "").strip()
        if not name:
            raise HttpError(422, "Folder name cannot be empty")
        folder.name = name
        warnings = name_warnings(name=name)
    if "parent_id" in patch:
        if patch["parent_id"] is None:
            folder.parent = None
        else:
            new_parent = _get_dataset_folder(dataset, patch["parent_id"])
            if new_parent.pk in _subtree_folder_ids(folder.pk):
                raise HttpError(400, "Cannot move a folder inside itself or its descendants")
            folder.parent = new_parent
    if "position" in patch:
        # position is non-nullable — an explicit null would otherwise be
        # silently ignored, which reads as success to the caller.
        if patch["position"] is None:
            raise HttpError(422, "position cannot be null")
        folder.position = patch["position"]

    with transaction.atomic():
        folder.save()
        log_activity(
            verb="library.dataset.folder.update",
            target=folder,
            metadata={"fields_updated": sorted(patch.keys())},
        )
    return _folder_write_out(folder, warnings)


@api.delete("/datasets/{dataset_id}/folders/{folder_id}/")
def delete_dataset_folder(request, dataset_id: str, folder_id: int):
    """Delete a folder and its sub-folders; the items inside fall back to the dataset root.

    Membership is never touched — only the presentation tree. The item updates run per row
    rather than through the cascade's bulk SET_NULL, so each placement change lands in the
    audit trail.
    """
    from epicurrents.permissions import can_write_object

    user = _require_auth(request)
    dataset = _get_active_dataset(dataset_id, user)
    if not can_write_object(user=user, obj=dataset):
        raise HttpError(403, "You do not have permission to modify this dataset")
    folder = _get_dataset_folder(dataset, folder_id)

    subtree = _subtree_folder_ids(folder.pk)
    with transaction.atomic():
        moved = 0
        for item in DatasetItem.objects.filter(folder_id__in=subtree):
            item.folder = None
            # Its place was among the folder's members; at the root it starts unsorted, as after any move.
            item.position = None
            item.save(update_fields=["folder", "position"])
            moved += 1
        log_activity(
            verb="library.dataset.folder.delete",
            target=folder,
            metadata={"folder_count": len(subtree), "items_moved_to_root": moved},
        )
        folder.delete()
    return {"status": "ok"}


@api.post("/datasets/{dataset_id}/items/{item_id}/move", response=DatasetItemOut)
def move_dataset_item(request, dataset_id: str, item_id: int, payload: MoveDatasetItemIn):
    """Place an item in one of the dataset's folders, or back at the root.

    Presentation only — membership and access are untouched. Requires write access to the
    dataset. Idempotent: re-placing an item where it already is returns the row unchanged.
    An item that changes folder leaves the manual order of the one it was in and arrives
    unsorted, since its position was a place among that folder's members.
    """
    from epicurrents.permissions import can_write_object

    user = _require_auth(request)
    dataset = _get_active_dataset(dataset_id, user)
    if not can_write_object(user=user, obj=dataset):
        raise HttpError(403, "You do not have permission to modify this dataset")

    item = DatasetItem.objects.filter(pk=item_id, dataset=dataset).first()
    if item is None:
        raise HttpError(404, "Item not found in this dataset")

    _listed_dataset_row(item, dataset, user)
    folder = _get_dataset_folder(dataset, payload.folder_id) if payload.folder_id is not None else None
    target_folder_id = folder.pk if folder is not None else None
    changed = item.folder_id != target_folder_id
    if changed:
        with transaction.atomic():
            item.folder = folder
            item.position = None
            item.save(update_fields=["folder", "position"])
    # Annotated either way, so a repeated request does not leave a row with the default verb and no target.
    log_activity(verb="library.dataset.item.move", target=item, metadata={"changed": changed})
    return _listed_dataset_row(item, dataset, user)


class DatasetItemOrderIn(Schema):
    """Payload of an order action on a dataset item."""

    action: Literal["up", "down", "top", "bottom", "clear"]


class DatasetItemOrderRowOut(Schema):
    """One member of a folder after an order action, named by the item id the dataset's managers hold."""

    id: int | None
    position: int | None


class DatasetItemOrderOut(Schema):
    """The folder an order action arranged: how many rows it wrote, and the folder's members in listing order."""

    changed: int
    folder_id: int | None
    items: list[DatasetItemOrderRowOut]


@api.post("/datasets/{dataset_id}/items/{item_id}/order", response=DatasetItemOrderOut)
def order_dataset_item(request, dataset_id: str, item_id: int, payload: DatasetItemOrderIn):
    """Move an item within the manual order of its folder, bring it into that order, or take it out.

    Presentation only, like the placement in a folder, and under the same rule: write access to the dataset, a
    submission pool included. The order is the folder's (the dataset root being one). ``up`` and ``down`` swap an
    arranged item with its neighbour and change nothing at the edge; ``top`` and ``bottom`` put the item first or
    last among the arranged ones; on an unsorted item ``up`` arranges it last and ``down`` changes nothing;
    ``clear`` returns it to the unsorted ones (``library.item_order.arrange``). The positions of the folder are
    renumbered from 1 with no gaps under a lock, each changed row saved on its own so the audit trail records it.
    Answers the folder's members as the caller's listing orders them.
    """
    from epicurrents.permissions import can_write_object
    from library.item_order import arrange
    from library.release import order_dataset_members

    user = _require_auth(request)
    dataset = _get_active_dataset(dataset_id, user)
    if not can_write_object(user=user, obj=dataset):
        raise HttpError(403, "You do not have permission to modify this dataset")

    with transaction.atomic():
        # One order action at a time per dataset, and the rows it renumbers locked with it, so two managers
        # arranging at once cannot leave a folder with a position held twice.
        Dataset.objects.select_for_update().get(pk=dataset.pk)
        item = DatasetItem.objects.select_for_update().filter(pk=item_id, dataset=dataset).first()
        if item is None:
            raise HttpError(404, "Item not found in this dataset")
        # The members the caller's own listing shows. A trashed or failed recording among the others keeps its place
        # and is stepped over, so a move passes the neighbour the caller sees; named itself, it answers as missing.
        listed = _listed_dataset_items(dataset, user).filter(folder_id=item.folder_id)
        shown = set(listed.values_list("pk", flat=True))
        if item.pk not in shown:
            raise HttpError(404, "Item not found in this dataset")
        folder_members = DatasetItem.objects.filter(dataset=dataset, folder_id=item.folder_id)
        arranged = {row.pk: row for row in folder_members.select_for_update().filter(position__isnull=False)}
        arranged.setdefault(item.pk, item)
        sequence = list(
            order_dataset_members(folder_members.filter(position__isnull=False), dataset, user).values_list(
                "pk", flat=True
            )
        )
        placed = arrange(sequence, item.pk, payload.action, shown)
        changed = 0
        for position, pk in enumerate(placed, start=1):
            row = arranged[pk]
            if row.position != position:
                row.position = position
                row.save(update_fields=["position"])
                changed += 1
        if item.pk not in placed and arranged[item.pk].position is not None:
            row = arranged[item.pk]
            row.position = None
            row.save(update_fields=["position"])
            changed += 1
        log_activity(
            verb="library.dataset.item.order",
            target=item,
            metadata={"action": payload.action, "changed": changed},
        )
        rows = [
            {"id": pk, "position": position, "content_type_id": content_type_id, MEMBER_PK: object_id}
            for pk, position, content_type_id, object_id in order_dataset_members(listed, dataset, user).values_list(
                "pk", "position", "content_type_id", "object_id"
            )
        ]
    # As on the listing: the caller manages the dataset, so the ids stay, a pooled recording of another pool excepted.
    _null_sequential_ids(rows, user, all_rows=False)
    return {
        "changed": changed,
        "folder_id": item.folder_id,
        "items": [{"id": row["id"], "position": row["position"]} for row in rows],
    }


# ---------------------------------------------------------------------------
# Dataset snapshots
# ---------------------------------------------------------------------------


class DatasetSnapshotIn(Schema):
    """Payload for creating a snapshot."""

    label: str = ""


class DatasetSnapshotOut(Schema):
    """Snapshot response. ``manifest`` is included on the detail endpoint only."""

    object_hash: str
    # Null for a reader without an account, as the folder listing's is.
    dataset_id: int | None
    dataset_object_hash: str
    # Null for a snapshot read through a share token without an account, as a dataset's author is.
    author_id: int | None
    label: str
    manifest_hash: str
    member_count: int
    created_at: datetime
    manifest: list[dict] | None = None


def _canonical_manifest(dataset: Dataset) -> list[dict]:
    """Build the canonically-ordered member manifest for *dataset*.

    Identity per member: ``content_hash`` for recordings and media, ``object_hash`` for the
    annotation types, and ``pk:<id>`` as the documented last resort for models with no hash
    identity. Soft-deleted and FAILED recordings are excluded — the manifest pins the set every
    serving surface actually offers, and a member nobody can read would make the snapshot
    unsatisfiable from birth. So is a member whose membership no longer conveys read, its adder
    no longer able to share it: the dataset serves it to none of its readers, and the manifest
    is served to every one of them. Ordering is (content_type label, identity), so equal
    membership always serialises to equal bytes.
    """
    from library.permissions import conveying_memberships
    from recordings.models import Recording

    entries: list[dict] = []
    # Per-item content_object resolution is one query per member — the same
    # accepted N+1 as the per-item access checks (see README → Gotchas).
    # Snapshot creation is a rare governance act, not a hot path; the batched
    # rewrite rides the ROADMAP's batched-permission-helper entry if it comes.
    items = conveying_memberships(DatasetItem.objects.filter(dataset=dataset)).select_related("content_type")
    for item in items:
        # An unreleased member of a gated dataset is on no serving surface yet,
        # and a manifest naming it would tell a reader what is coming.
        if dataset.release_gated and item.release_id is None:
            continue
        obj = item.content_object
        if obj is None:
            continue
        # Generic soft-delete check: a trashed member of any type is off every
        # serving surface, so sealing it would make the snapshot unsatisfiable
        # from birth.
        if getattr(obj, "deleted_at", None) is not None:
            continue
        if isinstance(obj, Recording):
            if obj.status == Recording.Status.FAILED:
                continue
            identity = obj.content_hash
        else:
            # ``object_hash`` first: an annotation's ``content_hash`` digests its text, which a snapshot reader
            # under a de-identifying grant is not given (6b NV-3). Media and DICOM have no ``object_hash``.
            identity = getattr(obj, "object_hash", "") or getattr(obj, "content_hash", "") or f"pk:{obj.pk}"
        entries.append(
            {
                "content_type": f"{item.content_type.app_label}.{item.content_type.model}",
                "identity": str(identity),
            }
        )
    entries.sort(key=lambda entry: (entry["content_type"], entry["identity"]))
    return entries


def _manifest_hash(manifest: list[dict]) -> str:
    """SHA-256 hex over the canonical JSON serialisation of *manifest*."""
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


#: Annotation types, whose identity in a snapshot sealed before keyed digests was the unkeyed ``content_hash`` of
#: their text.
_ANNOTATION_MEMBER_TYPES = frozenset(
    {"annotations.annotation", "annotations.event", "annotations.interruption", "annotations.label"}
)
LEGACY_DIGEST_IDENTITY = "withheld"


def served_manifest(manifest: list[dict]) -> list[dict]:
    """*manifest* as a reader is served it: a legacy text digest of an annotation member is replaced (S-H3).

    Snapshots sealed before keyed digests named an annotation member by the unkeyed SHA-256 of its text, which a
    reader under a de-identifying grant could test guesses against. The stored manifest stays as sealed, so
    ``manifest_hash`` keeps pinning what was sealed; only the served copy changes, and a served manifest holding
    ``withheld`` no longer reproduces that hash. Newer snapshots name annotations by ``object_hash``, 32 characters.
    """
    served = []
    for entry in manifest:
        if entry.get("content_type") in _ANNOTATION_MEMBER_TYPES and len(str(entry.get("identity", ""))) == 64:
            entry = {**entry, "identity": LEGACY_DIGEST_IDENTITY}
        served.append(entry)
    return served


def _snapshot_out(snapshot: DatasetSnapshot, *, include_manifest: bool = False, account: bool = True) -> dict:
    """Serialise *snapshot*; a caller without an account is served it as ``_dataset_out`` serves the dataset."""
    return {
        "object_hash": snapshot.object_hash,
        "dataset_id": snapshot.dataset_id if account else None,
        "dataset_object_hash": snapshot.dataset.object_hash,
        "author_id": snapshot.author_id if account else None,
        "label": snapshot.label,
        "manifest_hash": snapshot.manifest_hash,
        "member_count": len(snapshot.manifest),
        "created_at": snapshot.created_at if account else _to_month(snapshot.created_at),
        "manifest": served_manifest(snapshot.manifest) if include_manifest else None,
    }


@api.post("/datasets/{dataset_id}/snapshots/", response={201: DatasetSnapshotOut})
def create_dataset_snapshot(request, dataset_id: str, payload: DatasetSnapshotIn):
    """Seal the dataset's current membership as a create-only snapshot.

    Requires write access to the dataset. There is no update or delete counterpart by design —
    a snapshot is a claim about what the set was, and rows are only ever added.
    """
    from epicurrents.permissions import can_write_object

    user = _require_auth(request)
    dataset = _get_active_dataset(dataset_id, user)
    if not can_write_object(user=user, obj=dataset):
        raise HttpError(403, "You do not have permission to snapshot this dataset")

    manifest = _canonical_manifest(dataset)
    with transaction.atomic():
        snapshot = DatasetSnapshot.objects.create(
            dataset=dataset,
            author=user,
            label=(payload.label or "").strip(),
            manifest=manifest,
            manifest_hash=_manifest_hash(manifest),
        )
        log_activity(
            verb="library.dataset.snapshot.create",
            target=snapshot,
            metadata={"dataset_id": dataset.pk, "member_count": len(manifest)},
        )
    return 201, _snapshot_out(snapshot, include_manifest=True)


@api.get("/datasets/{dataset_id}/snapshots/", response=list[DatasetSnapshotOut])
def list_dataset_snapshots(request, dataset_id: str, share_token: str | None = None):
    """List the dataset's snapshots, newest first. Read access mirrors the dataset's."""
    from epicurrents.permissions import can_read_object

    user = getattr(request, "user", None)
    if not (user and getattr(user, "is_authenticated", False)):
        if not (share_token or "").strip():
            raise HttpError(401, "Authentication credentials were not provided")
        user = None
    dataset = _get_active_dataset(dataset_id, user, share_token=share_token)
    if not (
        (user and getattr(user, "is_superuser", False))
        or (user and dataset.author_id == user.pk)
        or can_read_object(user=user, obj=dataset, share_token=share_token)
    ):
        raise HttpError(403, "You do not have permission to view this dataset")
    snapshots = DatasetSnapshot.objects.filter(dataset=dataset).select_related("dataset").order_by("-created_at")
    log_activity(
        verb="library.dataset.snapshot.list",
        target=dataset,
        metadata={
            "returned_count": snapshots.count(),
            "share_token_used": bool((share_token or "").strip()),
        },
    )
    return [_snapshot_out(snapshot, account=user is not None) for snapshot in snapshots]


@api.get("/datasets/snapshots/{snapshot_hash}/", response=DatasetSnapshotOut)
def get_dataset_snapshot(request, snapshot_hash: str, share_token: str | None = None):
    """Retrieve one snapshot, manifest included. Read access mirrors its dataset's."""
    from epicurrents.permissions import can_read_object

    user = getattr(request, "user", None)
    if not (user and getattr(user, "is_authenticated", False)):
        if not (share_token or "").strip():
            raise HttpError(401, "Authentication credentials were not provided")
        user = None
    normalized = (snapshot_hash or "").strip().upper()
    snapshot = DatasetSnapshot.objects.filter(object_hash=normalized).select_related("dataset").first()
    if snapshot is None or snapshot.dataset.deleted_at is not None:
        raise HttpError(404, "Snapshot not found")
    dataset = snapshot.dataset
    if not (
        (user and getattr(user, "is_superuser", False))
        or (user and dataset.author_id == user.pk)
        or can_read_object(user=user, obj=dataset, share_token=share_token)
    ):
        raise HttpError(404, "Snapshot not found")
    log_activity(
        verb="library.dataset.snapshot.read",
        target=snapshot,
        metadata={"share_token_used": bool((share_token or "").strip())},
    )
    return _snapshot_out(snapshot, include_manifest=True, account=user is not None)


# ---------------------------------------------------------------------------
# Dataset access rights
# ---------------------------------------------------------------------------


@api.get("/datasets/{dataset_id}/access/", response=list[AccessRightOut])
def list_dataset_access_rights(request, dataset_id: str):
    """List access rights for the dataset. Requires write access or the right to share.

    A sharer lists the rows they may revoke, as on a recording; a write grantee lists them as a curator. A share
    token's value is served only to a caller who could have conferred its row (``epicurrents.share_tokens``): a write
    grantee who may not share sees that a link exists and what it grants, not the link (2d-02).
    """
    from epicurrents.permissions import can_write_object

    user = _require_auth(request)
    dataset = _get_active_dataset(dataset_id, user)
    caller_rights = conferrable_rights(user, dataset)
    if not (caller_rights.unrestricted or caller_rights.can_share or can_write_object(user=user, obj=dataset)):
        raise HttpError(403, "You do not have permission to manage this dataset")

    rights = list(
        AccessRight.objects.filter(content_type=_dataset_ct(), object_id=str(dataset.pk))
        .exclude(access_target_id=dataset.author_id)
        .select_related("access_target", "access_target_group")
        .order_by("id")
    )
    log_activity(
        verb="library.dataset.access.list",
        target=dataset,
        metadata={"returned_count": len(rights)},
    )
    return [
        access_right_out(r, rights=caller_rights, assessment_visible=assessment_visible(r, user, dataset))
        for r in rights
    ]


@api.post("/datasets/{dataset_id}/access/", response={201: AccessRightOut})
def grant_dataset_access(request, dataset_id: str, payload: GrantAccessIn):
    """Grant an access right on the dataset.

    Exactly one of ``access_target_id``, ``access_target_group_id`` or
    ``share_link: true`` must be provided; a share link's token is generated
    here and a client-chosen ``public_share_token`` is refused. An unknown
    target is refused without naming it. Requires the author, a
    superuser, or an active ``can_share`` grant — and a delegated grant may
    confer only rights the grantor holds (see ``epicurrents.granting``).

    Granting ``can_read`` on a Dataset implicitly grants read access to all
    items currently and future in the dataset (via the permission extension).
    ``can_annotate`` implies ``can_read`` and reaches the items whose adder may
    confer it on them.
    """
    user = _require_auth(request)
    dataset = _get_active_dataset(dataset_id, user)

    dataset_ct = _dataset_ct()
    rights = ensure_can_manage_access(user, dataset, object_label="dataset", action="share")

    if payload.public_share_token is not None:
        raise HttpError(400, CLIENT_TOKEN_REFUSED)
    targets = [
        payload.access_target_id is not None,
        payload.access_target_group_id is not None,
        payload.share_link,
    ]
    if sum(targets) != 1:
        raise HttpError(
            400,
            "Provide exactly one of: access_target_id, access_target_group_id, share_link",
        )
    if not (payload.can_read or payload.can_write or payload.can_share or payload.can_annotate):
        raise HttpError(400, "At least one permission flag must be true")
    # Write implies read: a write grantee reads the object through the answers to its writes anyway. Annotating takes
    # reading, so the right without it would convey nothing.
    can_read = payload.can_read or payload.can_write or payload.can_annotate
    expires_at = expiry_or_400(payload.expires_at)

    ensure_can_confer(
        request,
        user,
        dataset,
        rights,
        can_read=can_read,
        can_write=payload.can_write,
        can_share=payload.can_share,
        can_annotate=payload.can_annotate,
        apply_middleware=payload.apply_middleware,
        expires_at=expires_at,
        share_token=payload.share_link,
    )

    UserModel = get_user_model()
    assessment_reference, assessment_date = assessment_values(payload.assessment_reference, payload.assessment_date)
    kwargs: dict = {
        "content_type": dataset_ct,
        "object_id": str(dataset.pk),
        "access_giver": user,
        "can_read": can_read,
        "can_write": payload.can_write,
        "can_share": payload.can_share,
        "can_annotate": payload.can_annotate,
        "apply_middleware": payload.apply_middleware,
        "expires_at": expires_at,
        "assessment_reference": assessment_reference,
        "assessment_date": assessment_date,
    }

    if payload.access_target_id is not None:
        # The answer does not name the id: it is the same for every unknown target (2d-07).
        if not UserModel.objects.filter(pk=payload.access_target_id).exists():
            raise HttpError(400, "Unknown access target")
        kwargs["access_target_id"] = payload.access_target_id

    elif payload.access_target_group_id is not None:
        if not Group.objects.filter(pk=payload.access_target_group_id).exists():
            raise HttpError(400, "Unknown access target")
        if dedicated_group(payload.access_target_group_id) is not None:
            raise HttpError(400, "This group exists for one purpose and grants nothing")
        kwargs["access_target_group_id"] = payload.access_target_group_id

    else:
        if dataset.release_gated:
            # The gate refuses every member to a share-token request, so the row would convey nothing and would
            # still be a forwardable link to a pool. Refused rather than written inert.
            raise HttpError(409, "A release-gated dataset cannot be shared by link")
        # Unique by construction, so nothing is asked of the table: a lookup answered whether a value was in use.
        kwargs["public_share_token"] = new_share_token()

    try:
        with transaction.atomic():
            target_lookup = {
                key: kwargs[key] for key in ("access_target_id", "access_target_group_id") if key in kwargs
            }
            if target_lookup and (
                AccessRight.objects.filter(content_type=dataset_ct, object_id=str(dataset.pk), **target_lookup).exists()
            ):
                raise HttpError(409, "This target already has an access right on the dataset. Revoke it first.")
            right = AccessRight.objects.create(**kwargs)
            log_activity(verb="library.dataset.access.grant", target=right)
    except IntegrityError as exc:
        # Race backstop: two concurrent grants for the same target pass the
        # pre-check together; the per-target uniqueness constraint rejects the
        # loser, which is the same conflict the pre-check reports.
        raise HttpError(409, "This target already has an access right on the dataset. Revoke it first.") from exc
    right = AccessRight.objects.select_related("access_target", "access_target_group").get(pk=right.pk)
    return 201, access_right_out(right, rights=rights, assessment_visible=True)


@api.patch("/datasets/{dataset_id}/access/{right_id}/", response=AccessRightOut)
def assess_dataset_access(request, dataset_id: str, right_id: int, payload: AssessmentIn):
    """Record, update or clear the sharer's contextual assessment on a grant.

    The one editable part of a local grant. Requires the same authority as
    managing access, and then the row's giver, the dataset's author or a
    superuser: the assessment is the sharer's record, and a delegated sharer
    edits their own grants only. Both fields or neither; an empty pair clears.
    """
    user = _require_auth(request)
    dataset = _get_active_dataset(dataset_id, user)
    caller_rights = ensure_can_manage_access(user, dataset, object_label="dataset", action="manage access for")

    right = (
        AccessRight.objects.filter(pk=right_id, content_type=_dataset_ct(), object_id=str(dataset.pk))
        .select_related("access_target", "access_target_group")
        .first()
    )
    if right is None:
        raise HttpError(404, "Access right not found")
    ensure_can_assess(request, user, dataset, right, object_label="dataset")

    apply_assessment(right, payload)
    with transaction.atomic():
        right.save(update_fields=["assessment_reference", "assessment_date", "modified_at"])
        log_activity(
            verb="library.dataset.access.assess",
            target=right,
            metadata={"assessed": bool(right.assessment_reference)},
        )
    return access_right_out(right, rights=caller_rights, assessment_visible=True)


@api.delete("/datasets/{dataset_id}/access/{right_id}/")
def revoke_dataset_access(request, dataset_id: str, right_id: int):
    """Revoke an access right from the dataset.

    Requires the author, a superuser, or an active ``can_share`` grant; the
    author's own row is revocable only by the author or a superuser.
    """
    user = _require_auth(request)
    dataset = _get_active_dataset(dataset_id, user)

    dataset_ct = _dataset_ct()
    rights = ensure_can_manage_access(user, dataset, object_label="dataset", action="manage access for")

    right = AccessRight.objects.filter(
        pk=right_id,
        content_type=dataset_ct,
        object_id=str(dataset.pk),
    ).first()
    if right is None:
        raise HttpError(404, "Access right not found")

    with transaction.atomic():
        # The dataset before its rows, the order a public listing write takes them in.
        dataset = Dataset.objects.select_for_update().filter(pk=dataset.pk).first()
        if dataset is None:
            raise HttpError(404, "Dataset not found")
        ensure_can_revoke(request, user, dataset, right, rights)
        log_activity(verb="library.dataset.access.revoke", target=right)
        if dataset.public_listing_id == right.pk:
            # The FK's SET_NULL would unlist the dataset by a bulk update the audit signals never see, so the field is
            # cleared here first and the dataset's change record carries the unlisting.
            dataset.public_listing = None
            dataset.save(update_fields=["public_listing", "modified_at"])
        right.delete()
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Tags
# ---------------------------------------------------------------------------


def _get_tag(tag_id: int, user=None) -> Tag:
    """Return the tag or raise 404; with *user*, a tag outside the caller's reach is 404 as well.

    The same answer for "no such tag" and "not yours to see", so the id space
    cannot be walked to read tag names.
    """
    tag = Tag.objects.filter(pk=tag_id).first()
    if tag is None or (user is not None and not tag_reachable(user, tag.pk)):
        raise HttpError(404, "Tag not found")
    return tag


def _tag_write_out(tag: Tag, warnings: list[dict]) -> dict:
    """Serialise a tag for a create or update response, with the free-text warnings beside it."""
    return {
        "id": tag.pk,
        "name": tag.name,
        "description": tag.description,
        "parent_id": tag.parent_id,
        "author_id": tag.author_id,
        "curated": tag.curated,
        "created_at": tag.created_at,
        "modified_at": tag.modified_at,
        "warnings": warnings,
    }


def _get_tag_subtree_ids(root_id: int) -> list[int]:
    """Return IDs of root tag and all descendants.

    Loads the full tag table once (a single query) and traverses in memory
    with BFS, so depth has no effect on the number of queries.
    """
    all_tags = list(Tag.objects.values("id", "parent_id"))
    children_map: dict[int | None, list[int]] = {}
    for t in all_tags:
        pid = t["parent_id"]
        if pid not in children_map:
            children_map[pid] = []
        children_map[pid].append(t["id"])
    result = []
    queue = [root_id]
    while queue:
        current = queue.pop()
        result.append(current)
        queue.extend(children_map.get(current, []))
    return result


def _check_no_tag_cycle(tag: Tag, new_parent_id: int):
    """Raise 400 if setting new_parent_id would create a cycle."""
    visited = {tag.pk}
    cursor_id = new_parent_id
    while cursor_id is not None:
        if cursor_id in visited:
            raise HttpError(400, "Cannot move a tag into one of its own descendants")
        visited.add(cursor_id)
        row = Tag.objects.filter(pk=cursor_id).values("parent_id").first()
        if row is None:
            break
        cursor_id = row["parent_id"]


@api.get("/tags/", response=list[TagOut])
def list_tags(
    request,
    parent_id: int | None = Query(None, description="List children of this tag. Omit for root tags."),
    q: str = Query("", max_length=100, description="List the tags whose name contains this, at every level."),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """List the tags within the caller's reach.

    - Omit ``parent_id`` to list root-level tags (no parent).
    - Pass ``parent_id`` to list direct children of a tag.
    - Pass ``q`` to list the tags whose name contains it, case-insensitively, at every level of the tree, or under
      ``parent_id`` when one is given; the search a tag picker types into.

    Reach is ``library.tag_scope``: curated tags, the caller's own, the tags on
    objects the caller can read, and their ancestors. Superusers see every tag.
    """
    user = _require_auth(request)
    reachable = visible_tag_ids(user)
    search = q.strip()
    if parent_id is not None:
        if not Tag.objects.filter(pk=parent_id).exists() or (reachable is not None and parent_id not in reachable):
            raise HttpError(404, "Tag not found")
        qs = Tag.objects.filter(parent_id=parent_id).order_by("name")
    elif search:
        qs = Tag.objects.order_by("name")
    else:
        qs = Tag.objects.filter(parent__isnull=True).order_by("name")
    if search:
        qs = qs.filter(name__icontains=search)
    if reachable is not None:
        qs = qs.filter(pk__in=reachable)
    tags = list(qs[offset : offset + limit])
    log_activity(
        verb="library.tag.list",
        metadata={
            "parent_id": parent_id,
            "searched": bool(search),
            "limit": limit,
            "offset": offset,
            "returned_count": len(tags),
        },
    )
    return tags


@api.post("/tags/", response={201: TagWriteOut})
def create_tag(request, payload: TagIn):
    """Create a new tag.

    Reserved for staff while ``LIBRARY_TAG_CREATION_REQUIRES_STAFF`` is on
    (the default). A tag created by staff is curated and listed to everyone;
    any other tag is listed by reach. Optionally nest under an existing tag
    within the caller's reach by providing ``parent_id``. ``warnings`` flags
    a name or description that looks like an identifier.
    """
    user = _require_auth(request)
    if not can_create_tag(user):
        log_security_event("permission.denied", permission="library.tag.create", actor_id=user.pk)
        raise HttpError(403, "Creating tags is reserved for staff on this deployment.")
    parent = None
    if payload.parent_id is not None:
        parent = _get_tag(payload.parent_id, user=user)
    tag = Tag.objects.create(
        author=user,
        name=payload.name,
        description=payload.description,
        parent=parent,
        curated=bool(user.is_staff or user.is_superuser),
    )
    log_activity(verb="library.tag.create", target=tag)
    return 201, _tag_write_out(tag, name_warnings(name=payload.name, description=payload.description))


@api.get("/tags/{tag_id}/", response=TagOut)
def get_tag_detail(request, tag_id: int):
    """Retrieve a single tag by ID; a tag outside the caller's reach is 404."""
    user = _require_auth(request)
    tag = _get_tag(tag_id, user=user)
    log_activity(verb="library.tag.read", target=tag)
    return tag


@api.patch("/tags/{tag_id}/", response=TagWriteOut)
def update_tag(request, tag_id: int, payload: TagPatchIn):
    """Update a tag's name, description, or parent.

    Requires the caller to be the tag author or a superuser. Moving a tag to
    a new parent triggers cycle detection to prevent loops, and the new parent
    must be within the caller's reach. Pass ``parent_id: null`` explicitly to
    promote a tag to root level. ``warnings`` flags a new name or description
    that looks like an identifier.
    """
    user = _require_auth(request)
    tag = _get_tag(tag_id)
    if not can_modify_object(user=user, obj=tag):
        raise HttpError(403, "You do not have permission to modify this tag")

    fields_updated: list[str] = []
    if payload.name is not None:
        tag.name = payload.name
        fields_updated.append("name")
    if payload.description is not None:
        tag.description = payload.description
        fields_updated.append("description")
    if "parent_id" in payload.model_fields_set:
        if payload.parent_id is not None:
            parent = _get_tag(payload.parent_id, user=user)
            _check_no_tag_cycle(tag, payload.parent_id)
            tag.parent = parent
        else:
            tag.parent = None
        fields_updated.append("parent_id")

    with transaction.atomic():
        tag.save()
        log_activity(
            verb="library.tag.update",
            target=tag,
            metadata={"fields_updated": fields_updated},
        )
    return _tag_write_out(tag, name_warnings(name=payload.name, description=payload.description))


@api.delete("/tags/{tag_id}/")
def delete_tag(request, tag_id: int):
    """Delete a tag and all its tagged-item associations.

    Requires the caller to be the tag author or a superuser.
    Child tags are not deleted — they become root-level (``parent`` SET_NULL).
    """
    user = _require_auth(request)
    tag = _get_tag(tag_id)
    if not can_modify_object(user=user, obj=tag):
        raise HttpError(403, "You do not have permission to delete this tag")

    with transaction.atomic():
        log_activity(verb="library.tag.delete", target=tag)
        tag.delete()
    return {"status": "ok"}


@api.get("/tags/{tag_id}/items/", response=list[TaggedItemOut])
def list_tagged_items(
    request,
    tag_id: int,
    include_children: bool = Query(True, description="Include items tagged with descendant tags"),
    content_type_id: int | None = Query(None, description="Filter by content type"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """List items tagged with this tag.

    By default (``include_children=true``) results include items tagged with
    any descendant tag, enabling hierarchical browsing of the taxonomy.
    Set ``include_children=false`` to retrieve items with this exact tag only.
    A tag outside the caller's reach is 404.
    """
    user = _require_auth(request)
    tag = _get_tag(tag_id, user=user)

    if include_children:
        tag_ids = _get_tag_subtree_ids(tag_id)
        qs = TaggedItem.objects.filter(tag_id__in=tag_ids)
    else:
        qs = TaggedItem.objects.filter(tag_id=tag_id)

    if content_type_id is not None:
        qs = qs.filter(content_type_id=content_type_id)

    # The rows a collection or dataset listing would leave out are left out here too, in the query: a trashed or gone
    # member, and a FAILED recording that is neither the caller's nor a superuser's. The per-item read check below is
    # skipped for a superuser, so without this a trashed member's hash was listed to one (rm-04).
    qs = _listable_items(qs, user)

    # By the tagged object's name, ties by its hash, as a dataset's members are listed: tagged_at is an order of
    # tagging no reader needs. Superusers see everything without per-item checks.
    from library.release import member_name_ordering

    annotations, ordering = member_name_ordering(user)
    # With descendants included one object can carry several of the listed tags, so the tag makes the order total.
    ordering = (*ordering, "tag_id")
    if getattr(user, "is_superuser", False):
        items = list(qs.annotate(**annotations).order_by(*ordering)[offset : offset + limit])
    else:
        qs = narrow_to_read_candidates(user, qs).annotate(**annotations)
        items = _filter_readable(user, qs, order_by=ordering, offset=offset, limit=limit)
    log_activity(
        verb="library.tag.item.list",
        target=tag,
        metadata={
            "include_children": include_children,
            "content_type_id": content_type_id,
            "limit": limit,
            "offset": offset,
            "returned_count": len(items),
        },
    )
    return _tagged_item_rows(items, user)


@api.post("/tags/{tag_id}/items/", response={201: TaggedItemOut})
def tag_item(request, tag_id: int, payload: CollectionItemIn):
    """Apply a tag to an object.

    The caller must have write access to the referenced object, and the tag
    must be within the caller's reach (404 otherwise, as everywhere else). An
    object the caller cannot read is 404 like one that does not exist; one
    they read but may not write is 403.
    ``content_type_id`` is a Django ``ContentType`` PK; ``object_id`` is read
    as on ``add_item``.
    """
    user = _require_auth(request)
    tag = _get_tag(tag_id, user=user)

    ct = ContentType.objects.filter(pk=payload.content_type_id).first()
    if ct is None:
        raise HttpError(404, f"ContentType {payload.content_type_id} not found")

    object_id = _tag_target(user, ct, payload.object_id)
    _check_item_writable(user=user, ct=ct, object_id=object_id)

    with transaction.atomic():
        item, created = TaggedItem.objects.get_or_create(
            tag=tag,
            content_type=ct,
            object_id=object_id,
        )
        if not created:
            raise HttpError(409, "This object already has this tag")
        log_activity(verb="library.tag.item.add", target=item)

    return 201, _tagged_item_rows([item], user)[0]


@api.delete("/tags/{tag_id}/items/")
def untag_object(
    request,
    tag_id: int,
    content_type_id: int = Query(..., description="The tagged object's content type"),
    object_id: str = Query(..., description="The object's hash where its type has one, else its primary key"),
):
    """Remove a tag from the object named by its content type and identifier, the form a client holding only
    hashes can address.

    The same rule as untagging by item id: write access to the object, or authorship of the tag, checked before
    whether the object carries the tag. A tag outside the caller's reach is 404, and so are an object the caller
    cannot read and one without the tag.
    """
    user = _require_auth(request)
    tag = _get_tag(tag_id, user=user)
    ct = ContentType.objects.filter(pk=content_type_id).first()
    if ct is None:
        raise HttpError(404, f"ContentType {content_type_id} not found")
    resolved = _tag_target(user, ct, object_id)
    # Permission before the lookup, so whether an object carries the tag is answered only to whom may remove it.
    if not can_modify_object(user=user, obj=tag):
        _check_item_writable(user=user, ct=ct, object_id=resolved)
    item = TaggedItem.objects.filter(tag=tag, content_type=ct, object_id=resolved).first()
    if item is None:
        raise HttpError(404, "Tagged item not found")

    with transaction.atomic():
        log_activity(verb="library.tag.item.remove", target=item)
        item.delete()
    return {"status": "ok"}


@api.delete("/tags/{tag_id}/items/{item_id}/")
def untag_item(request, tag_id: int, item_id: int):
    """Remove a tag from an object.

    The caller must either have write access to the tagged object or be the
    tag's author (or a superuser).
    """
    user = _require_auth(request)
    tag = _get_tag(tag_id, user=user)

    item = TaggedItem.objects.filter(pk=item_id, tag=tag).first()
    if item is None:
        raise HttpError(404, "Tagged item not found")

    # Tag author (or superuser) may always untag; otherwise check object write access
    if not can_modify_object(user=user, obj=tag):
        _check_item_writable(user=user, ct=item.content_type, object_id=item.object_id)

    with transaction.atomic():
        log_activity(verb="library.tag.item.remove", target=item)
        item.delete()
    return {"status": "ok"}


#: The most members one batch tag or untag writes; a larger match is refused, to be narrowed by the filters.
MAX_BATCH_TAGGED = 5000


def _batch_tag(request, user, dataset_id: str, tag_id: int, *, remove: bool) -> dict:
    """Tag or untag, by *remove*, the recordings of a dataset that the browser query of *request* matches, as *user*.

    The members are the browser's: those the caller can read, narrowed by the same filters, so what was listed is
    what is written. Each is tagged under the rule ``POST /tags/{id}/items/`` applies, write access to the
    recording; untagged under the rule of ``DELETE /tags/{id}/items/``, that or authorship of the tag. A member
    the rule refuses is skipped and counted, not refused, so one query can cover a dataset of mixed ownership.
    Every row is written one by one inside one transaction, so each lands in the audit trail.
    """
    from epicurrents.permissions import can_read_object, can_write_object
    from library.browse import SUBJECT_SORT_PREFIX, matching_ids
    from recordings.models import Recording

    dataset = _get_active_dataset(dataset_id, user)
    if not (user.is_superuser or dataset.author_id == user.pk or can_read_object(user=user, obj=dataset)):
        raise HttpError(403, "You do not have permission to view this dataset")
    tag = _get_tag(tag_id, user=user)
    # A browser read ignores a parameter that is not a filter; here a misspelt one would widen a write to every
    # member, so it is refused.
    for name in request.GET:
        if name not in ("modality", "tag") and not name.startswith(SUBJECT_SORT_PREFIX):
            raise HttpError(400, f"Unknown filter: {name}")
    _schema, filters, facts, _tag_rows = _browse_facts(request, dataset, user, None)
    member_ids = matching_ids(facts, filters)
    if len(member_ids) > MAX_BATCH_TAGGED:
        raise HttpError(400, f"The filters match more than {MAX_BATCH_TAGGED} recordings; narrow them")

    recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
    if remove and can_modify_object(user=user, obj=tag):
        allowed = set(member_ids)
    else:
        allowed = {
            recording.pk
            for recording in Recording.objects.filter(pk__in=member_ids)
            if can_write_object(user=user, obj=recording)
        }
    existing = {
        item.object_id: item
        for item in TaggedItem.objects.filter(
            tag=tag, content_type=recording_ct, object_id__in=[str(pk) for pk in allowed]
        )
    }
    changed = 0
    with transaction.atomic():
        for pk in sorted(allowed):
            item = existing.get(str(pk))
            if remove and item is not None:
                item.delete()
                changed += 1
            elif not remove and item is None:
                # A tagging that landed since the read above is left as it is and counted unchanged.
                _item, created = TaggedItem.objects.get_or_create(tag=tag, content_type=recording_ct, object_id=str(pk))
                changed += int(created)
        counts = {
            "matched": len(member_ids),
            "changed": changed,
            "unchanged": len(allowed) - changed,
            "skipped": len(member_ids) - len(allowed),
        }
        log_activity(
            verb="library.dataset.tag.remove" if remove else "library.dataset.tag.add",
            target=dataset,
            metadata={"tag_id": tag.pk, "filters": filters.fields, **counts},
        )
    return counts


@api.post("/datasets/{dataset_id}/tags/{tag_id}/", response=DatasetTagBatchOut)
def tag_dataset_members(request, dataset_id: str, tag_id: int):
    """Tag every recording of the dataset that the browser filters in the query string match.

    The query takes the filters of ``GET /datasets/{id}/browse/``; none tags every member the caller can read.
    Requires read access to the dataset and a tag within reach; a member the caller may not write is skipped.
    """
    user = _require_auth(request)
    return _batch_tag(request, user, dataset_id, tag_id, remove=False)


@api.delete("/datasets/{dataset_id}/tags/{tag_id}/", response=DatasetTagBatchOut)
def untag_dataset_members(request, dataset_id: str, tag_id: int):
    """Remove the tag from every recording of the dataset that the browser filters in the query string match.

    The filters and access are those of the batch tag; a member is untagged where the caller may write it or
    authored the tag, and skipped otherwise.
    """
    user = _require_auth(request)
    return _batch_tag(request, user, dataset_id, tag_id, remove=True)


#: The most recordings one ``GET /recording-tags/`` names.
MAX_TAGGED_RECORDINGS = 200


@api.get("/recording-tags/", response=list[RecordingTagsOut])
def list_recording_tags(request, hash: list[str] = Query(..., description="Recording hashes, repeated")):
    """The tags on each recording named in ``hash`` that the caller can read, in display order.

    The batch form of the browser row's tags, for the drawer that lists them all. A recording the caller cannot
    read is left out, as is one without tags and a hash naming no recording, so the answer says nothing about a
    recording the caller could not already see. Readability is the per-item check the tag scope uses
    (``library.tag_scope.tags_on_objects``), which applies the FAILED-hidden rule and the release gate.
    """
    from recordings.lookup import find_recordings
    from recordings.models import Recording

    user = _require_auth(request)
    if len(hash) > MAX_TAGGED_RECORDINGS:
        raise HttpError(400, f"At most {MAX_TAGGED_RECORDINGS} recordings per request")
    by_pk = {str(recording.pk): stem for stem, recording in find_recordings(hash).items()}
    recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
    tags = tags_on_objects(user, recording_ct, list(by_pk))
    log_activity(
        verb="library.tag.recording.list",
        metadata={"requested_count": len(hash), "returned_count": len(tags)},
    )
    return sorted(
        ({"hash": by_pk[object_id], "tags": object_tags} for object_id, object_tags in tags.items()),
        key=lambda row: row["hash"],
    )
