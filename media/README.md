# media

Non-signal media files for the epicurrents platform. Sister app to
[recordings](../recordings/README.md): where `Recording` carries biosignal
files with a format-specific processing pipeline, `MediaFile` carries
opaque media that the viewer dispatches to per-format readers.

Supported media types are `document` (markdown, HTML, PDF — rendered by the viewer's [doc-module](../frontend/viewer/epicurrents/doc-module/)) and the three the browser renders itself: `video`, `audio` and `image`. Those are served inline with HTTP Range support and open in the viewer's native media module, which hands the file's URL to a `<video>`, `<audio>` or `<img>` element; a video attached to a recording also plays in the recording's video window, synced to the cursor.

## Models

### `MediaFile`

| Field | Type | Notes |
|---|---|---|
| `media_type` | `CharField(choices=MediaType)` | `document`, `video`, `audio` or `image`. Declared by the uploader, so it decides how a file opens but never alone whether it is served inline; see [Serving and Range requests](#serving-and-range-requests) |
| `author` | FK → User | Owner; AccessRight grants `can_read`/`can_write` to anyone else |
| `original_name` | `CharField` | Author-private; never returned to grantees, share-token holders, or federated peers |
| `display_name` | `CharField`, nullable | Grantee-visible label; falls back to the stored-name hash prefix |
| `stored_name` | `CharField`, unique | `<hex hash><.ext>` — the on-disk filename |
| `file_extension` | `CharField` | Lower-cased, dot-prefixed |
| `file_size`, `file_path`, `file_hash` | — | Standard file identity |
| `content_hash` | `CharField` | De-identified identifier used in URLs (the public `hash` parameter) |
| `attachment_content_type` + `attachment_object_id` | GenericForeignKey | Optional parent object (video-EEG, audio per polysomnogram, supplementary doc per case). See [Attachments](#attachments) |
| `time_offset` | `FloatField`, nullable | Position in seconds of the media on the attached parent's timeline — a video/audio start offset, an image pin point. Null for non-time-aligned media. See [Attachments](#attachments) |
| `created_at`, `modified_at`, `deleted_at` | — | Soft-delete via `deleted_at` |

Reverse `GenericRelation`s match `Recording` so the same library / access /
audit-trail plumbing applies: `access_rights`, `collection_memberships`,
`dataset_memberships`, `tagged_items`, `annotations`, `events`,
`interruptions`, `labels`.

## Storage

Uploads stream into `MEDIA_STAGING_PATH` and are moved to
`MEDIA_UPLOAD_PATH` at the end of the request, before the `MediaFile` row
is created — a row never points at a staging path. There is no processing
step between the tiers (unlike recordings, where a Celery task validates
and moves), so the move is synchronous.

In the compose stack both paths are subdirectories of the single
`media-data` volume (`/data/media/uploads`, `/data/media/staging`), which
makes the move an atomic same-filesystem rename and gives the files a home
that survives container rebuilds. Borg backs up the uploads subtree
and the DICOM plugin's `dicom` directory beside it;
staging holds in-flight uploads that are moved or deleted within a single
request.

**Migrating pre-existing deployments.** Rows created before the move step
existed carry a `file_path` inside the staging directory, and in
production those bytes live in the container's writable layer — copy them
into the `media-data` volume's `uploads/` subdirectory and update each
row's `file_path` before recreating the containers, or the files are lost
on the next deploy.

## Purge

`DELETE /{content_hash}` sets `deleted_at`; the row and file stay on disk but
drop out of every listing and read path. After `MEDIA_TRASH_RETENTION_DAYS`
(default 30) the `purge_deleted_media` Celery task hard-deletes the row and
unlinks the file — the GDPR Art. 17 erasure half of the soft-delete contract,
the non-signal analog of `recordings.tasks.purge_deleted_recordings`. It is
scheduled every 3 hours in `CELERY_BEAT_SCHEDULE`, alongside the recordings
purge.

The task is ⚠️ load-bearing. Its single filter
(`deleted_at__isnull=False, deleted_at__lt=cutoff`) is the line between erasing
PHI past the window and reaping live data. It unlinks the file before removing
the row; an unlink failure leaves the row in place for the next run rather than
orphaning the file. There is no orphan-reaper branch — media has no processing
step, so an active row (`deleted_at` null) survives any age. Per-row
`media.delete()` fires `pre_delete` inside the audited scope, so each erasure
lands in `ObjectChangeLog` under one `media.purge` activity. See AGENTS.md →
*Load-bearing files* and `TestPurgeDeletedMediaContract` before modifying.

## Allowed-extensions setting

`MEDIA_ALLOWED_UPLOAD_EXTENSIONS` is the list of file extensions consulted at both upload and download. The platform default is empty, so media uploads are disabled until the deployment or its project opts in. A deployment sets it in `.env`, comma-separated, which is how one running without a project accepts media:

```
MEDIA_ALLOWED_UPLOAD_EXTENSIONS=.md,.pdf,.mp4
```

A project declares the list in its settings.py instead, and that list replaces the `.env` value:

```python
# projects/<name>/settings.py
MEDIA_ALLOWED_UPLOAD_EXTENSIONS = [".md", ".pdf", ".mp4"]
```

Entries are normalised on read, so `mp4`, `MP4` and `.mp4` are the same entry. A deployment that accepts video also raises `MEDIA_MAX_UPLOAD_SIZE` above the 256 MB default (2 GB, say), since clips dwarf the documents the default was sized for, and keeps it within the proxy's `PROXY_MAX_BODY_SIZE`.

### Upload-side

Uploads with an extension outside the list return `400`. An empty
allowlist returns `403` ("media uploads are disabled for this project")
to make the disabled state distinguishable from a one-off rejection.

### Download-side

The same list is checked again when the file is requested. An
already-uploaded row whose extension has since fallen out of the live
allowlist (typically because the operator switched to a project with a
narrower list) returns `410 Gone`. The detail and list endpoints still
surface the row with `"is_supported": false` so the frontend can grey it
out and explain why.

This dual check means a project switch retroactively gates files without
mutating the database — the rows stay, the bytes stay on disk, only the
read path closes off.

## Attachments

`MediaFile.attachment_content_type` + `attachment_object_id` form a
generic foreign key to an optional parent object. The most common use is
attaching a video clip to its companion EEG recording, but the GFK keeps
the door open for future targets (collections, sessions, …) without
touching the schema.

The wire shape mirrors the pattern across the rest of the platform:

```json
"attached_to": { "type": "recording", "id": "<content_hash>" }
```

`type` is the lowercased model name; `id` is the public identifier
appropriate for that type — `content_hash` for recordings. New types
slot into `_ATTACHMENT_TARGETS` in [api/v1/ninja.py](api/v1/ninja.py) with
a `resolve_for_attach(user, public_id)` callback and a
`public_id(target)` reader.

Attached media is listed with every other attachment of a recording by the recordings app's attachments listing: [apps.py](apps.py) registers the `mediafile` type with [epicurrents/attachments.py](../epicurrents/README.md#attachments), described by [attachments.py](attachments.py), with `platform_pass` `none` since the platform applies nothing to media content.

Attaching a file is sharing it, so `PATCH` with an `attached_to` that names a new parent asks for write on both and, on the file, what a raw grant without an expiry would ask of the caller: authorship, superuser, or a share right with raw, unexpiring read ([epicurrents/granting.py](../epicurrents/granting.py)). Anyone else gets 403, and a file held by a share guard 409. Detaching, and naming the parent the file already has, ask for write only. An activity rollback attaches nothing, for anyone: it asks for write alone, so it could undo the owner's detach ([rollback_guards.py](rollback_guards.py)). An attachment stands until somebody detaches it: unlike a grant or a dataset membership it does not record who made it, so it does not lapse when that account loses its share right, and an owner who revokes a delegate should check where the file is attached.

An attached file is read by whoever reads its parent, on the parent's terms: [permissions.py](permissions.py) grants it with the `apply_middleware` the caller reads the parent with, so annotation text on the file is withheld from a de-identified reader of the parent as it is on the parent itself. The file's bytes are served as stored under either terms: media content is outside the platform's de-identification and is its uploader's responsibility. A trashed file is readable by no grant: `media_hidden_from_reader` is a read-visibility gate, so a direct row, a dataset grant and the parent all stop at the trash, superusers excepted. Its annotations are out of reach on every annotation route until it is restored.

### Timeline position

`time_offset` (seconds, nullable) is where the media sits on the attached
parent's timeline — the offset that aligns a video or audio clip to the
recording's `t=0`, or the moment an image pins to. It is settable on upload
and via PATCH, and surfaces in every read response. Because `null` is a
meaningful value (clear the alignment), the PATCH handler decides presence via
`model_fields_set` rather than treating `null` as "leave unchanged": omitting
the field keeps the current value, sending `"time_offset": null` clears it.

### Orphan policy

The parent target deliberately does **not** declare a reverse
`GenericRelation` to `MediaFile`. The asymmetry is intentional: when a
parent is hard-deleted (purged), the media row outlives it as an orphan
rather than cascade-deleting alongside. This is the GFK equivalent of
`SET_NULL` on a real FK.

Stale `(attachment_content_type, attachment_object_id)` pairs are handled
at serialise time: if the target row no longer exists, the response
returns `"attached_to": null` and the row reads as detached. Operators
can re-attach via PATCH.

A parent that is trashed, or a recording hidden from the caller
(FAILED and not theirs, or an unreleased gated member they do not
manage; [recordings/lookup.py](../recordings/lookup.py)), is served as
`"attached_to": null` as well, so a reader of the media file is not
handed the hash of a recording every recordings route answers 404 for
(2c-11). Attaching to such a recording answers 400 as for a missing one,
where the write check's 403 confirmed it existed (2c-10).

## API

Mounted at `/media/api/v1/`.

| Method | Path | Auth | Description |
|---|---|---|---|
| `POST` | `/upload` | Authenticated | Upload a media file. Validates extension against `MEDIA_ALLOWED_UPLOAD_EXTENSIONS`; optional `attached_to_type` + `attached_to_id` attach to a parent object atomically; optional `time_offset` sets the timeline position. Returns `warnings` for a `display_name` that looks like an identifier |
| `GET` | `/` | Authenticated | List media files visible to the caller: their own, those granted directly or to their groups, those in a dataset shared with them, and those attached to a parent they can read. A file is listed when a grant reads it: authorship alone lists nothing, and an upload writes its author a row. Optional filters: `media_type`, `attached_to_type` + `attached_to_id` |
| `GET` | `/{content_hash}` | Authenticated | Detail. `original_name` is null for non-author / non-superuser callers (PHI policy mirrors `Recording`) |
| `GET` | `/{content_hash}/file` | Authenticated | Stream the file bytes with HTTP Range support. Video, audio and raster images are served inline so the browser can render and seek them; other types download as an attachment. `410` when the extension is no longer in the live allowlist; `404` for missing on disk. See [Serving and Range requests](#serving-and-range-requests) |
| `PATCH` | `/{content_hash}` | Author / superuser / write grantee | Update `display_name`, `media_type`, `attached_to`, or `time_offset`. Pass `attached_to: {"type": "", "id": ""}` to detach; `time_offset: null` to clear the timeline position. Whoever may write the parent recording may send the detach too, on its own, so an owner can take off a file somebody else attached. Returns `warnings` for a new `display_name` that looks like an identifier; the activity row's metadata names the fields changed, never the new label |
| `DELETE` | `/{content_hash}` | Author / superuser | Soft-delete (sets `deleted_at`) |

## Serving and Range requests

`GET /{content_hash}/file` serves bytes with HTTP Range support (RFC 7233),
ported from the recordings download path. `Accept-Ranges: bytes` is always
advertised; a `Range: bytes=` request gets a `206 Partial Content` stream, an
unsatisfiable range gets `416`, and a request without a range gets the full
`200`. Range support is what lets a `<video>` element seek.

Video, audio and images are served **inline** with their real MIME type (`Content-Type: video/mp4`) so the browser renders them in place, provided the type guessed from the file's extension belongs to the major type its `media_type` declares. `media_type` is the uploader's word: without the check, an HTML file uploaded as `video` would be served inline as `text/html` and run as a page on the platform's origin wherever the allowlist admits HTML. SVG is never inline, since an SVG image can carry script. Everything else downloads as an attachment with a generic type. The rule is in `_serve_disposition`.

**Download logging is deduplicated.** A seeking video client issues one range
request per seek; logging each would flood the audit trail. The endpoint logs
`media.download` only on the first request of a playback session — a full
download or a `bytes=0-` range (both report a start offset of 0). Mid-file
seeks (`206` with start > 0) and unsatisfiable ranges (`416`) are not logged.

### Federated video playback is not supported

A federated peer authenticates with a `FederatedBearer` JWT in a request
header, but a browser `<video src>` cannot attach custom headers, so a peer
cannot stream video the way it fetches an EDF. Federated video would need
signed URLs; until then, video playback is session- and `?share_token=`-only.
The Range-serving path itself is auth-agnostic, so a programmatic federated
fetch with an explicit `Range` header still works — only `<video>` playback is
constrained.

### PHI in video content is not removable

EDF headers are de-identified on the wire by the federation middleware
pipeline. There is no equivalent for video: a patient's face cannot be
stripped from MP4 bytes by a header rewrite. `original_name` is author-private
and `AccessRight` still gates who may read, but the *content* is PHI. Whether
to upload, share, or federate face-bearing video is a deployment policy
decision the platform does not — and cannot — enforce at the serving layer.

## Permissions

`MediaFile` participates in the same `AccessRight` / library-extension
machinery as `Recording`:

- The author always has full access (granted at upload time).
- Other users gain access via explicit `AccessRight` rows or via the
  library extensions (collection / dataset memberships).
- `can_read_object` / `can_write_object` / `can_annotate_object` all work
  unchanged — the extensions look up GenericFK memberships, so they pick
  up `MediaFile` automatically.
- Whoever may annotate the parent may annotate media attached to it, through `can_annotate_via_attachment` in [permissions.py](permissions.py).
- Media attached to a parent is read by whoever reads the parent, through `can_read_via_attachment` in [permissions.py](permissions.py), registered from [apps.py](apps.py) with its listing answer `attachment_read_candidate_ids` and its batch form `read_via_attachment_batch` ([epicurrents/README.md → Permission extensions](../epicurrents/README.md#permission-extensions)). The listing answer keeps every file attached to a parent type it cannot narrow, another attachment for one, and narrows the rest by their parent's candidates. The batch form decides a page of media through their parents and has to grant what the extension grants each file; [tests/test_batch_read_parity.py](tests/test_batch_read_parity.py) holds the two together.

## De-identification

Same rules as `Recording`:

- `original_name` is author-private. The `_can_see_original_name` helper
  in [api/v1/ninja.py](api/v1/ninja.py) is the single check; grantees see
  `null`.
- URLs use `content_hash` rather than the integer PK.
- The `Content-Disposition` filename on download is built from
  `display_name + file_extension`, never from `original_name`.
- `display_name` is free text shown to every reader as typed, so the upload
  and PATCH responses carry the `warnings` of `name_warnings` in
  [epicurrents/text_hygiene.py](../epicurrents/text_hygiene.py) when it
  looks like a personal name, an identifier or a date.

## Audit trail

Every mutating endpoint calls `log_activity` with a verb from the
`media.*` namespace: `media.upload`, `media.download`, `media.update`,
`media.trash`. The `ApiActivityLoggingMiddleware` opens the audit-trail
scope so the standard `ObjectChangeLog` signals fire for every model
write. The `purge_deleted_media` Celery task adds `media.purge` under an
`interface=celery` scope (see [Purge](#purge)).

## Library integration

`CollectionItem` and `DatasetItem` are already GenericFK over any model,
so a media file goes into a collection or dataset through the same
generic library endpoint as a recording:

```
POST /api/v1/library/collections/{id}/items/
POST /api/v1/library/datasets/{id}/items/
{ "content_type_id": <media.mediafile CT id>, "object_id": "<content_hash>" }
```

The endpoint resolves a media `content_hash` to its internal PK the same
way it does for recording hashes — the frontend never deals with
integer PKs.

The list endpoints (`GET /collections/{id}/items/`,
`GET /datasets/{id}/items/`) return both recording and media rows in one
mixed-type response. Each row carries:

| Field | Recording | MediaFile |
|---|---|---|
| `object_type` | `"recording"` | `"mediafile"` |
| `object_hash` | content hash | content hash |
| `object_name` | display name | display name |
| `media_type` | null | `"document"` (today) |
| `file_extension` | null | `".pdf"`, `".md"`, … |
| `is_supported` | null | true / false (live allowlist check) |

The frontend's [DatasetView](../frontend/src/views/DatasetView.vue) and
[CollectionView](../frontend/src/views/CollectionView.vue) dispatch on
`object_type` to pick the right row component — `RecordingListRow` or
[MediaListRow](../frontend/src/components/MediaListRow.vue) — so the
recording flow is left untouched while media rows render with a
file-type icon and greyed + lock styling for `is_supported: false`.

Soft-deleted media files and soft-deleted recordings are both dropped
from listings; unsupported media stay visible (greyed) so the operator
sees what's there.

## Viewer integration

The platform's [ViewerView](../frontend/src/views/ViewerView.vue) loads
media items alongside recordings in three URL modes:

- `?dataset=<id>` and `?session=<token>` — load every item in the
  dataset(s) the URL points at; the dispatch reads `object_type` on
  each item and picks the right loader.
- `?media=<hash>` — open one or more media items standalone (same
  shape as `?files=<hash>` for recordings).
- `?files=<hash>` and `?media=<hash>` can be combined on the same URL
  to load a mixed bundle in declared order.
- A recording's attached media other than video is listed after the recording, from the attachments listing; attached video keeps playing on the recording's timeline.

The viewer edition registers the importers the dispatcher names, and the platform does not re-register them: PdfImporter mutates a static worker URL on construction. ViewerView loads every media item by URL. A `video`, `audio` or `image` item goes to `media/<type>-url`, the native media module's loader, which reads nothing and hands the URL to the browser's element; a document goes by extension, `.md` to `doc/htm-url` and `.pdf` to `doc/pdf-url`. An item the dispatcher has no importer for is skipped with a console warning, and one whose extension has left the allowlist arrives as `is_supported: false` and is never loaded.

## Read auth — three modes

`GET /media/api/v1/{hash}` (detail) and `GET /media/api/v1/{hash}/file`
(download) accept three auth modes in the same precedence order as the
recordings API:

1. **Django session** — the caller is the platform user; cookies travel
   with the worker fetch whenever the project's own join flow has set the
   session cookie.
2. **FederatedBearer JWT** — the caller is a trusted federated peer.
   The access check uses `get_federated_read_access_result` over
   `AccessRight` rows where `federated_peer` matches the peer and
   `remote_user_id` either matches the caller's `sub` or is blank
   (wildcard for any authenticated user from that peer), counting only
   rows with `include_media`: `MediaConfig.ready()` registers
   `media.mediafile` with `register_federated_media_model`, so a file
   reaches a peer, directly or through a dataset, only where the grant's
   giver acknowledged that it goes unchanged. A `media_detail` /
   `media_download` audit row is emitted on every federated branch via
   `log_federation_access`, and for a download on every request that
   serves bytes, mid-file ranges included.
3. **`?share_token=<token>`** query param — anonymous; the
   `AccessRight` row carrying that public token grants read. The
   library extension (`can_read_via_dataset`) propagates parent grants
   to attached media automatically, so a dataset share token reads any
   media row that sits inside the dataset.

A request that supplies none of the three returns 401 — not 404 — so
the caller can distinguish "missing credentials" from "no such
resource". A `share_token` that exists but doesn't grant this media
returns 404 (same shape as the recordings endpoints).

Write endpoints (upload, patch, soft delete) and the list endpoint
remain session-only.

## Upload UI

The platform's [MediaPickerDialog](../frontend/src/components/MediaPickerDialog.vue)
component embeds the upload flow inside the "Add media" picker used by
[DatasetView](../frontend/src/views/DatasetView.vue) and
[CollectionView](../frontend/src/views/CollectionView.vue). One picker
serves both consumers; the parent provides the list of hashes already
in its container so the picker excludes them.

Clicking **Upload new file** opens a hidden file input accepting documents, audio, images and video; the server's allowlist has the last word. The upload declares a `media_type` from the file's extension through `mediaTypeForFilename` in [media.ts](../frontend/src/api/media.ts), since an undeclared upload is a document and a video stored as one downloads instead of playing. On change
the file streams to `POST /media/api/v1/upload` via
[uploadMedia](../frontend/src/api/media.ts) with an Axios upload
progress hook; the button label reports `Uploading… N%` while the
request is in flight. On success the new row appears at the top of the
picker list and is auto-checked so confirming the selection is a single
extra click; the existing rows stay where they were so the user doesn't
lose track of what they had picked before uploading.

Errors come back as toasts and as a callout at the top of the dialog:
the server's `detail` message is surfaced verbatim when present (e.g.
extension outside the allowlist, file too big), with a generic fallback
otherwise.

The dialog never sets `attached_to_*` on upload — phase 5 covers
stand-alone media. Attachment is settable later via the patch endpoint;
a future iteration will surface it in a dedicated media library view.

## What's not in phase 5

- **HTML documents.** The doc-module renders markdown and PDF today;
  HTML (`.htm` / `.html`) needs a separate importer wiring in the viewer.
  Once `doc/html-file` is registered there, the allowlist can grow
  without touching ViewerView's dispatcher.
- **Standalone media library page.** No `/media` route yet for
  rename / delete / attach across the user's whole library. The picker
  covers the immediate add-to-container case; a dedicated page lands
  when the workflow demands it.
- **Attach-on-upload UI.** The endpoint accepts `attached_to_type` +
  `attached_to_id`; the dialog doesn't expose them. Attaching to a
  parent recording is a PATCH from the future library page.
