# dicom

DICOM file management and OHIF viewer integration for the Epicurrents platform. Lets users upload DICOM studies (CT, MRI, PET, ultrasound, etc.), parses and indexes them synchronously at upload, and opens them in the [OHIF Viewer](https://ohif.org) — a full-featured, open-source medical image viewer — both standalone and framed inside the signed-in viewer's radiology view, beside the recordings they belong with ([Embedded view](#embedded-view)).

This plugin is the successor to the PHP `OhifController` that ran inside Nextcloud. The architecture is similar — parse tags, generate DICOMweb JSON, serve the stored files — but the implementation is native to the Epicurrents platform (Django, pydicom, the platform's permission system).

## Quick start

```bash
# 1. Enable the plugin (fetches the OHIF submodule, migrates and updates
#    EPICURRENTS_PLUGINS; the frontend loads it at startup)
scripts/enable_plugin.sh dicom

# 2. Build the OHIF viewer dist (requires Node ≥ 24; pnpm comes from corepack)
./scripts/build_ohif.sh

# 3. Start the stack
docker compose up
```

Manual equivalent of step 1, if you prefer to wire it by hand:

```bash
git submodule update --init --checkout plugins/dicom/ohif-viewer
docker compose run --rm --no-deps -e EPICURRENTS_PLUGINS=dicom web python manage.py migrate
echo "EPICURRENTS_PLUGINS=dicom" >> .env          # comma-append if others are enabled
```

The study list is at `/dicom/studies` in the main Vue SPA. Opening a study launches OHIF at `/plugin/dicom/ohif/` — see [Viewer URL pattern](#viewer-url-pattern).

## OHIF viewer submodule

The OHIF Viewers source lives at `plugins/dicom/ohif-viewer/` as a git submodule pointing to `https://github.com/OHIF/Viewers.git`, pinned to the `v3.13.15` release tag. It is registered with `update = none`, so a default `git submodule update --init --recursive` skips it — fetch it explicitly with `git submodule update --init --checkout plugins/dicom/ohif-viewer` ([enable_plugin.sh](../../scripts/enable_plugin.sh) does this for you).

The built output goes to `plugins/dicom/ohif-dist/` (git-ignored) and is served by [views.py](views.py). Rebuild whenever the submodule moves:

```bash
./scripts/build_ohif.sh
```

The script builds the upstream viewer unmodified with `PUBLIC_URL=/plugin/dicom/ohif/`, then puts [ohif-app-config.js](ohif-app-config.js) in place of the configuration the build ships. That file is the only place the platform configures OHIF: the router base, the `platform` and `dicomjson` data sources, and the [runtime changes](#runtime-changes-to-ohif) it makes to Cornerstone. OHIF 3.13 builds with pnpm (the version its [package.json](ohif-viewer/package.json) names, which the script takes from corepack when pnpm is not installed) and Node ≥ 24, and the build wants about 8 GB of memory. Source maps are deleted from the dist; the `ort/` directory, about 97 MB of the 126 MB, is the ONNX runtime for OHIF's AI segmentation tools and loads only when one is used.

The script also replaces OHIF's service worker with nothing. Its registration script begins by unregistering every service worker on the origin, which on this platform is the SPA's own worker — the one push notifications are delivered through — so opening a study would silently stop them. The worker it would register imports Workbox from a Google CDN, which the platform's CSP refuses anyway, and offline caching of the viewer is not something a deployment needs. OHIF skips the registration on `localhost` and `127.*`, so the problem never shows on a development machine.

To move to a new OHIF release, check out its tag in the submodule, rebuild, and open each kind of study the deployment serves, compressed ones included: a release that changes the `dicomjson` data source, the mode routes or the codec loader breaks the viewer without failing the build. Check the [runtime changes](#runtime-changes-to-ohif) as well: each rests on an internal that a release may move. Commit the moved submodule pointer with the README's pinned tag.

## Runtime changes to OHIF

OHIF's cornerstone extension publishes the Cornerstone core module as `window.cornerstone`, and [ohif-app-config.js](ohif-app-config.js) catches that assignment to change five things the OHIF configuration cannot reach. The global is not documented API, so on an OHIF upgrade each has to be confirmed by hand: the preset is listed and applies, and hiding a segment in a 3D viewport leaves one faint copy of its surface.

- **Extra volume rendering presets.** OHIF applies a preset by looking its name up in Cornerstone's `VIEWPORT_PRESETS`, so a preset added through the customization service is listed in the 3D menu and does nothing when chosen. The configuration adds its presets to that array instead, which is also the menu's default list. `MR-T1-GreyMatter` renders grey matter opaque and white matter faint on a skull-stripped T1; its intensity breakpoints were set on one 3 T T1 TFE protocol and move with the protocol, and a head that is not skull-stripped shows the scalp, whose intensity overlaps grey matter.
- **Duplicate segmentation surfaces.** OHIF 3.13 creates a new 3D viewport in place of the old one when a segmentation is hydrated into it, and segmentation rendering keeps calling the old instance, which shares the live viewport's renderer but no longer has its actor list. Each render it receives adds a full set of surfaces nothing tracks, so hiding a segment hides only the live copy and the others stay drawn. The configuration wraps `Viewport.prototype.addActor` so a segmentation actor, one carrying a `representationUID`, added by a viewport that is not the live one for its id is dropped. Every other actor is added as before.
- **Hidden surfaces kept as a shadow.** A segment hidden in a 3D viewport keeps its surface at 8 % opacity rather than vanishing, so the structures around a shown segment stay in view for orientation. Cornerstone hides a surface by calling the actor's `setVisibility`, and the actor is frozen, as every vtk.js object is, so the live viewport is handed a proxy that keeps the actor visible and sets its opacity instead; the proxy forwards everything else. It applies to surface actors in a `volume3d` viewport only, so 2D segmentation display is unchanged.
- **One WebGL context in the frame.** Framed, OHIF runs in the platform viewer's renderer process, and Chrome keeps about sixteen live WebGL contexts per process, dropping the oldest for every one over and never giving it back. Cornerstone's rendering pool holds seven, beside its probe contexts, segmentations and thumbnails, and the oldest context in the process is the signal plot of the recording beside the study, which then goes blank and dies when it is next drawn. The configuration sizes the pool to one context while framed, as Cornerstone does on a mobile device, by setting `rendering.webGlContextCount` when `ContextPoolRenderingEngine` first builds its pool, since Cornerstone's initialisation replaces the configuration after the module is published. Standalone, the pool keeps Cornerstone's seven. On an upgrade, confirm that the pool is still built by `ensureContextPool` from that setting; the viewer's plot also takes a new context when it loses one, so a regression shows as a warning in its log rather than a dead plot.
- **Shared surface conversions.** A 3D viewport converts a segmentation's labelmap to surfaces on every render that finds it without them, and Cornerstone waits for no conversion already running, so a segmentation loaded into a 3D view starts a round per render. Each round queues a full copy of the labelmap per segment for the one polySeg worker; 15 segments of a 256-cube labelmap held 2.6 GB within a minute of rotating the view, and in the frame, whose process the platform viewer shares, the copies fail to allocate and every failure starts another round. An empty segment does the same, because Cornerstone fails the whole segmentation on a surface without points. The configuration wraps the worker manager's `executeTask` so a `convertLabelmapToSurface` request for a segment whose labelmap has the digest of one in flight or done takes that result, and an empty segment is given one triangle of no area. On an upgrade, confirm that loading a segmentation with an empty segment into a 3D layout reports no surface errors and runs one conversion per segment.

The contact marks of [framed mode](#embedded-view) go through OHIF's segmentation service, which the same extension publishes as `window.services`, likewise undocumented: on an upgrade, confirm that a highlight message marks a segmentation and a clear restores it. A clear writes each segment's earlier effective style back as a style of that segment, so a global style changed afterwards does not reach a segment that has been marked. The [contact markers](#contact-positions) rest on the core module too: the `mesh:` geometry loader, `addActor` and `removeActors` on a 3D viewport, `worldToCanvas` and the camera on every viewport, and the image-rendered event the overlays redraw on. On an upgrade, confirm that a highlight of a placed contact draws a sphere and a ring in a 3D viewport and a disc in a 2D one whose plane cuts it, that a clear removes them, and that switching from the four-up layout to MPR and back draws them again; the last relies on Cornerstone's element-enabled, new-volume and new-image-set events and the tools' representation-added event.

## Models

### `DicomStudy`

One row per DICOM study **per author**. The same `StudyInstanceUID` uploaded by two different users produces two independent rows (and two file copies), exactly as two users uploading the same EDF produce two independent `Recording` rows — this is what keeps one user's upload from attaching to, or probing for, another user's study. With [de-identification](#de-identification) on, the two rows do not share a UID either: each carries the replacement made under its own author's key.

| Field | Notes |
|---|---|
| `author` | FK to user; cascades on delete (the `pre_delete` receiver unlinks files on the way). |
| `study_instance_uid` | DICOM (0020,000D); unique per author (`dicomstudy_unique_uid_per_author`). |
| `study_date`, `study_time` | DICOM (0008,0020) and (0008,0030). YYYYMMDD / HHMMSS strings. |
| `study_description` | DICOM (0008,1030). |
| `patient_name`, `patient_id`, `patient_birth_date`, `patient_sex`, `patient_age` | Patient demographics, as parsed from the stored file, so with [de-identification](#de-identification) on they hold its dummies. Withheld from audit payloads either way, as are `accession_number`, the study, series and instance UIDs, `frame_of_reference_uid`, the study and series dates, the study time and both descriptions (5d-05): with de-identification off they are the source's own, and the descriptions are kept even when it is on. A mask was an unsalted digest a guess recovers (0b-05). |
| `accession_number` | DICOM (0008,0050). |
| `num_instances` | Cached count of ready instances; refreshed by `ingest.refresh_study_aggregates`. |
| `modalities` | Comma-joined set of modality codes found across all series. |
| `deidentification_version` | The lowest de-identification version among the ready instances, or null as soon as one is stored as uploaded. Refreshed with the other aggregates. |
| `patient_characteristics_retained` | Whether any instance kept sex, age, size and weight under `DICOM_RETAIN_PATIENT_CHARACTERISTICS`. |
| `contact_positions` | The electrode contacts and sensors placed on the study's images, each a name, a position and the optional orientation, radius and type, in millimetres in the study's patient coordinates; empty when none are placed. See [Contact positions](#contact-positions). |
| `content_hash` | SHA-256 over `SECRET_KEY : author PK : study_instance_uid`. The public URL identifier; never expose the integer PK. |
| `attachment_content_type` + `attachment_object_id` | Optional GenericForeignKey to a parent object (today: a `Recording`). An attached study inherits the parent's read access — see [Access control](#access-control). |
| `deleted_at` | Soft delete; non-null rows are hidden from every read surface and hard-deleted by the purge task after the retention window. |
| `access_rights`, `collection_memberships`, `dataset_memberships`, `tagged_items`, `annotations`, `events`, `interruptions`, `labels` | Reverse `GenericRelation`s per the GenericFK target cascade pattern in AGENTS.md. |

### `DicomSeries`

One row per series within a study.

| Field | Notes |
|---|---|
| `study` | FK to `DicomStudy`; cascades on delete. |
| `series_instance_uid` | DICOM (0020,000E). Unique within a study (`dicomseries_unique_uid_per_study`). |
| `modality` | DICOM (0008,0060). E.g. `CT`, `MR`, `PT`, `NM`, `US`, `XA`. |
| `series_number`, `series_date`, `series_description`, `slice_thickness` | Standard series-level tags. |

### `DicomInstance`

One row per SOP instance (one DICOM file). Stores all pixel-geometry metadata needed to build the OHIF JSON without re-reading the file.

| Field | Notes |
|---|---|
| `series` | FK to `DicomSeries`; cascades on delete. |
| `sop_instance_uid` | DICOM (0008,0018); unique per series (`dicominstance_unique_sop_per_series`) — per-author study copies stored as uploaded repeat it. |
| `sop_class_uid` | DICOM (0008,0016). Identifies the storage class (CT Image Storage, MR Image Storage, etc.). |
| `stored_name` | Filename under `DICOM_UPLOAD_PATH`. UUID-derived, never from user input. |
| `file_size`, `file_hash` | Size and SHA-256 of the stored file, which with de-identification on is the rewritten one. |
| `source_hash` | SHA-256 of the file as uploaded, the `--resume` key for bulk import. Never serialised to anyone, the author included, and withheld from the audit trail: it is a bit-exact link to the original held by whoever acquired it. |
| `deidentification_version`, `patient_characteristics_retained` | The pass version that wrote the stored file (null when stored as uploaded) and whether the retain option was on. |
| `pixel_review` | `not_required` (the header describes an object on the acquisition allowlist, so nobody was asked), `attested` (the uploader confirmed the file shows no identifying text or features; nothing on the platform looked), or blank when the file is stored as uploaded. Neither value says anything looked at a pixel. See [Burned-in text](#burned-in-text). |
| `status` | `ready` means row **and** file are in final storage. `pending` exists only inside the upload request between the DB commit and the file move; a stranded `pending` row is reaped by the purge task's orphan branch. `failed` marks a post-commit move failure; re-uploading the instance replaces it in place. |
| `columns`, `rows`, `bits_allocated`, `bits_stored`, `high_bit`, `pixel_representation`, `samples_per_pixel`, `photometric_interpretation` | Pixel encoding attributes. Nullable for non-image objects (SR, RT plans, etc.). |
| `pixel_spacing`, `image_orientation_patient`, `image_position_patient`, `image_type` | Multi-value tags stored as JSON string arrays. |
| `frame_of_reference_uid` | DICOM (0020,0052). Required for MPR / cross-study registration. |
| `window_center`, `window_width` | First value of multi-value windowing tags; stored as strings (DICOM DS VR). |
| `rescale_slope`, `rescale_intercept` | Modality LUT, stored as strings (DICOM DS VR). Sent to OHIF so CT values display in HU. |
| `number_of_frames` | Non-null for multi-frame objects; each frame gets its own URL in the OHIF JSON. |

## Ingest

Upload and bulk import share the prepare/persist logic in [ingest.py](ingest.py). `prepare_file` parses each file's header, applies the [burned-in text](#burned-in-text) gate, and rewrites the file through the [de-identification](#de-identification) pass into a second file beside it; the study/series/instance rows are extracted from the rewritten file and created for the uploading author, and the rewritten file lands under `DICOM_UPLOAD_PATH` with a UUID-derived name. There is no per-file Celery task: the pass costs milliseconds per file once the upload has been received, and the synchronous flow means the study hashes in the upload response are immediately valid.

**Pixel data is never held in memory.** The upload runs in a web worker, and a file may be 2 GiB, so the pass copies pixel data from file to file ([reading.py](reading.py)) and only the rest of the file is read: at most `DICOM_MAX_HEADER_SIZE` bytes and 500,000 sequence items. A file past either limit is rejected with a message that says so. An encapsulated PDF, waveform or overlay counts as "the rest", and a deflated file counts with its pixels, at its unpacked size, because pydicom unpacks such a file whole.

**A file that mixes VR encodings is refused.** An attribute is written with its value type (explicit VR) or without it (implicit VR), and pydicom goes by the first one it meets. One written the other way is misread without an error and can take the attributes behind it into its value, a patient's name among them, where the [pass](#de-identification) does not see it. [encoding.py](encoding.py) walks the headers before anything is read and refuses the file with a message that says so. It also refuses an attribute, item or sequence longer than what holds it, except pixel data at the end of a cut-off file. A sequence item in implicit VR inside an explicit VR file is accepted, because pydicom follows that change. The check runs only with de-identification on.

The upload endpoint stages each file (hashing as it streams), prepares it, persists the whole batch's rows in one transaction, then for each accepted file copies the as-uploaded bytes to the originals volume when the preservation mode asks for it, deletes them, moves the stored file into place and flips its instance to `ready`. Unparseable files, files missing required UIDs or carrying one over 64 characters, files the pass cannot rewrite, oversized files, and duplicates of already-ready instances are rejected per file — reported in the response's `files` list, by `index` in the request, without aborting the rest of the batch. Any other header string longer than its column is cut to fit by the `extract_*_fields` helpers, so a 17-character DS cannot fail the batch's transaction.

**No staged file outlives its request.** The staging directory holds the bytes as uploaded, on the media volume, so every exit removes them: a per-file refusal removes that file, and a failure of the request as a whole, a refusal or an unexpected error in staging or in the transaction, removes every file the request staged, rewritten copies included. A request that dies outright is covered by the [purge](#purge) task's staging sweep.

## De-identification

A study is an attachment in the platform's sense: what it contains, header and pixels alike, is its submitter's responsibility, and it should arrive de-identified, preferably by the clinical software that produces the export, which knows the source system's fields. The pass below is defence in depth, not a promise of de-identification. It is recorded as what was done (`deidentification_version`, and `platform_pass` in the attachments listing) and is never presented as something a reader can rely on; the Upload and Share dialogs say so.

On by default (`DICOM_DEIDENTIFY_ON_INGEST`). The stored file is the rewritten one, so the study list, the study detail, the OHIF JSON, DICOMweb, WADO-URI, sharing and attachment inheritance serve it without knowing about the pass. Whatever the pass removes, the output is pseudonymised personal data, never anonymous: the pixels are untouched, and the deployment holds the key that ties each replaced UID to its source ([docs/anonymisation-compliance.md](../../docs/anonymisation-compliance.md)). Decisions and phases are in [dicom-deidentification-plan.md](../../docs/engineering-notes/dicom-deidentification-plan.md).

[deidentify.py](deidentify.py) applies the PS3.15 Annex E basic profile from the table dicom-anonymizer ships for the standard's 2026c edition, with actions of its own: the library applies its table to the top level only, writes `ANONYMIZED` as its dummy, and draws UIDs at random per process, which would split a study uploaded in several requests into several studies. The pass, wherever an attribute appears, nested sequences included:

- **D / Z / X / U** as the table says; composite codes resolve to the form that keeps a dataset valid without knowing its IOD (Z/D, X/D and X/Z/D to D, X/Z to Z, X/Z/U* to the sequence with its UIDs replaced). A U attribute the file declares under a VR other than UI has its string values replaced all the same, and a value that is not a string refuses the file.
- **Attributes the table does not list** are decided by VR rather than kept, since the table covers the attributes Annex E names and a dataset may carry others: `SOPInstanceUIDOfConcatenationSource`, `EvaluatorName` and `DocumentTitle` are among those it is silent on. The dictionary's VR decides where the file declares another. An attribute kept by its tag, here or as a description or patient characteristic, keeps its value only where the file declares it under its own VR, with LO and SH counting as one; it was reviewed as what that VR holds.

    | VR | Action |
    |---|---|
    | UI | Replaced as any other UID, unless the tag is in `KEPT_UID_TAGS` or the value is one the standard registers |
    | PN | Emptied |
    | DA, DT, TM | The date and time dummies |
    | LT, ST, UT, UC, UR | Emptied |
    | LO, SH | Emptied, unless the tag is in `KEPT_SHORT_TEXT` |
    | SQ | Kept, its items cleaned by the same rules; removed where the file declares it under another VR |
    | UN, or a tag the dictionary does not know | Removed, group lengths and overlay descriptors included |
    | Everything else: CS, numbers, pixel data | Kept, but emptied where the file declares it as bytes |

    `KEPT_UID_TAGS` is the SOP class, transfer syntax, coding scheme, context group and mapping resource attributes: UIDs that name a kind of thing, never an instance, a study, a series, a device or an event. The value rule keeps a well-known frame of reference or colour palette wherever it appears. `KEPT_SHORT_TEXT` is the 106 short and long strings reading an image needs, reviewed one by one: codes and their meanings, equipment and software, acquisition and reconstruction, frames and dimensions, the meaning of a stored value, and segment and surface labels. The rest of that class holds dates in an alternative calendar, contact names, staff notes and device and booking identifiers, so a new attribute is emptied until someone adds it. What is left as uploaded is a value somebody typed into a kept attribute, such as a segment's label or a local code's meaning, and coded strings (CS), whose terms the pass does not check. Coded values in UC and UR (`LongCodeValue`, `URNCodeValue`) are emptied with the free text they share a VR with.
- **Dummies** are `X` for text and the recording pass's `19850101` with a midnight time for every date and time, under Z as well as D. The study list and detail serve a dummied patient ID, date or time as an empty string, so a page shows no value rather than a false one; a study [stored as uploaded](#access-control) keeps its own. The OHIF and DICOMweb payloads carry the dummies, as the stored files do.
- **UIDs** become `2.25.` and 128 bits of HMAC-SHA256 over the source UID, under a key of the uploading author's own; see [UIDs](#uids).
- **Kept**: study and series descriptions, against the profile, with a [text-hygiene](../../epicurrents/text_hygiene.py) warning in the upload response's `warnings` for one that looks like an identifier; sex, age, size and weight under `DICOM_RETAIN_PATIENT_CHARACTERISTICS`.
- **Removed**: every private attribute, overlays, the preamble, and the file meta header's source AE titles (it is rebuilt).
- **Marked**: De-identification Method naming the pass version and the header attributes processed, best effort, the Annex E codes applied to the header (113100, plus 113108 with the retain option), Longitudinal Temporal Information Modified `REMOVED`, and Patient Identity Removed `NO`; see [The identity stamp](#the-identity-stamp).

`DICOM_DEIDENTIFICATION_VERSION` is stamped on each instance and aggregated onto its study. [tests/test_deidentify.py](tests/test_deidentify.py) pins a digest of the module's definitions, the table, the upload gate's rule and allowlist and the [encoding check](encoding.py) to the version, so a behaviour change fails the suite until the version moves with it; an existing version is never re-pinned. Version 3 writes what version 2 wrote, apart from its number, for every file it accepts, and version 4 does the same for version 3. Version 5 brought `KEPT_SHORT_TEXT`; a study stored by an earlier version keeps its other short strings until it is uploaded again. The as-uploaded file goes to the originals volume under `plugins/dicom/<stored prefix>/` with a manifest when `RECORDINGS_PRESERVE_MODE` is `all` (or `failed`, for a file the pass refused), under the volume's write-only rule; `validate_originals` passes over that directory.

While the setting is on and `DICOM_UID_KEY` is empty, upload answers 503 and `index_dicom` refuses to start; `manage.py check` warns (`dicom.W001`) rather than refusing the boot. Turning the setting off stores and serves files as uploaded: an operator's choice for data de-identified at the source, which the Share dialog then says plainly.

### UIDs

A replacement UID is `2.25.` followed by the decimal of the first 128 bits of `HMAC-SHA256(author key, source UID)` (PS3.5 B.2), where the author key is `HMAC-SHA256(DICOM_UID_KEY, "epicurrents.dicom.uid.author:" + <author's primary key in decimal>)`. `author_uid_key` in [deidentify.py](deidentify.py) derives it, and the upload endpoint and `index_dicom` both pass the user the rows are created for. Deriving a key per author, rather than hashing the author and the UID together, leaves no encoding in which one author's input reads as another's. The primary key is stable for the life of the account and is written nowhere by the pass.

- **One author converges.** The same source UID gives the same replacement across requests, workers, restarts and the two ingest paths, so a study uploaded in several batches is one study, a re-uploaded instance is detected as a duplicate, `index_dicom --resume` continues a study an earlier run began, and a reference from one file to another still names it.
- **Two authors share nothing.** A deployment-wide key made the replacement a function of the source UID alone, and the upload response, the study list and DICOMweb return it. Any signed-in account could then upload a stub file carrying a source UID it suspected and read back the replacement, which confirmed whether a study shared with it was a particular examination, and two authors' copies of one examination were linked by equal UIDs. Under an author key the stub's replacement is the prober's own and says nothing about anyone else's study.
- **What remains.** An author uploading a source UID again gets the same replacement, which convergence needs, so an author can link their own uploads to each other. That is their own data. The deployment, holding `DICOM_UID_KEY` and the author's primary key, can test a guessed source UID against a stored one, which is one of the reasons the output is pseudonymised. After `erase_user` the studies are gone with the account.

### The identity stamp

The pass is a best-effort failsafe that removes most identifiers when an author forgot to de-identify on export, and it does not promise full de-identification: it keeps every short or long string the Annex E table does not name, which holds patient dates in an alternative calendar, a contact's name, device identifiers and staff notes as well as manufacturer and model, and it reads no pixel. So from version 2 every file it writes carries Patient Identity Removed (0012,0062) `NO`, overwriting the source's value, and its De-identification Method says "Header attributes processed, best effort". Version 1 wrote `YES` for a file the [acquisition allowlist](#burned-in-text) stored as `not_required`; files it stamped keep that until uploaded again. `deidentify_dataset` and `deidentify_file` no longer take version 1's `identity_removed` argument; what the uploader said about the pixels is recorded in `DicomInstance.pixel_review` alone.

De-identification Method, its code sequence and Longitudinal Temporal Information Modified describe what was done to the header. The standard requires the two method attributes when the stamp is `YES` and says they "may be present otherwise"; `REMOVED` is what PS3.15 E.2 asks for when no option retaining dates is applied. A file stamped `NO` is not a claim of conformance to the Annex E profile, whose item 6 requires `YES`, and no surface should describe a stored study as de-identified: say that its header attributes were processed.

### Burned-in text

The header pass cannot touch what is rendered into the pixels, and nothing on the platform reads them. Until a redaction stage exists, the uploader attests instead, for every file the platform has no positive reason to pass. The rule is an allowlist, `pixel_review_required` and `ACQUISITION_ALLOWLIST` in [ingest.py](ingest.py), decided from the parsed header as uploaded, on the server, before the pass runs. A file is stored as `not_required` only when all of these hold:

| Condition | Why |
|---|---|
| Modality and SOP class are a pair on the allowlist: `CT` with CT Image or Enhanced CT Image Storage, `MR` with MR Image or Enhanced MR Image Storage, `PT` with PET Image or Enhanced PET Image Storage | Cross-sectional acquisitions, whose scanner reconstructs the pixels from measurements and draws no text into them. Requiring the pair keeps out a secondary capture, which carries the modality of what it captured |
| Image Type is present and begins `ORIGINAL`, `PRIMARY` | Dose reports, protocol pages, reformats and screen saves are stored under the acquisition classes as `DERIVED` or `SECONDARY`. A file that does not say is not taken for an original |
| Burned In Annotation is not `YES` | The file's own statement; an absent value is not read as a claim |
| Recognizable Visual Features is not `YES` | The file's own statement that the subject can be recognised from the image |

Everything else is held: ultrasound (a main use case, alongside nerve conduction studies), secondary captures, photographs, endoscopy and microscopy, projection radiography and fluoroscopy, nuclear medicine (its class also holds planar whole-body images and workstation result screens), the Legacy Converted Enhanced and Enhanced MR Color classes, an unknown or missing modality, a private SOP class, and every non-image object: structured reports, encapsulated documents, presentation states, radiotherapy objects. The header pass empties a report's free text and replaces an encapsulated document with a dummy, so little of those is left to show, but they are not acquisitions and are not passed as one.

A held file is refused with the code `burned_in_confirmation_required` and nothing written for it unless the request carries `confirm_burned_in=true`; the rest of the batch is accepted, and a batch whose only refusals are these answers 200. The Upload dialog shows how many files need checking, asks the uploader to confirm they show no names, IDs, dates or other identifying text, and resubmits only those. `index_dicom --confirm-burned-in` is the same confirmation for an archive. The confirmation lands as `pixel_review = attested` on each instance that needed it, never on one the allowlist passed, and as counts and the flag in the upload's `Activity` metadata, with the actor as the row's user. The gate applies only with de-identification on.

Neither outcome is a check by the platform. `not_required` rests on what the header says the object is, and `attested` on the uploader's word, so no surface may say an image was checked by anything but its uploader. Widening the allowlist stores a kind of object with nobody having looked at it, which is why the allowlist is part of the pinned digest.

## API endpoints

All endpoints are mounted at `/plugin/dicom/api/v1/`.

| Method | Path | Description |
|---|---|---|
| `POST` | `/dicom/upload/` | Upload one or more DICOM files. Returns real study hashes, a per-file accept/reject report keyed by `index`, and description `warnings`. Optional `attached_to_type` + `attached_to_id` query params attach the resulting study to a recording, named by its public hash; `confirm_burned_in=true` confirms the batch's images show no identifying text ([Burned-in text](#burned-in-text)). |
| `GET` | `/dicom/studies/` | List active studies owned by or shared with the caller (includes `is_author`, `can_share`, `deidentification_version` and `created_at`, on the [upload time](#upload-time) rule). |
| `GET` | `/dicom/studies/{hash}/` | Study detail with per-series instance counts. |
| `GET` | `/dicom/studies/{hash}/ohif-json/` | DICOMweb JSON consumed by OHIF. |
| `GET` | `/dicom/studies/{hash}/viewer/` | Redirect to the study's OHIF page on the `platform` source, by UID and hash; the address the [embedded view](#embedded-view) frames. |
| `DELETE` | `/dicom/studies/{hash}/` | Trash a study (soft delete; author or superuser). |
| `DELETE` | `/dicom/studies/{hash}/attachment/` | Detach a study from its recording (the author of either, or a superuser). |
| `PUT` | `/dicom/studies/{hash}/contacts/` | Place the study's contacts from the 3D Slicer markups file in the body, replacing those placed before; optional `type` and `radius` query params give every contact of the file one. Write access; a refused file answers 400 and changes nothing. See [Contact positions](#contact-positions). |
| `DELETE` | `/dicom/studies/{hash}/contacts/` | Remove the study's contact positions (write access). |
| `GET` | `/dicom/contacts/` | The contact positions of the study `studyUID` opens, resolved as the DICOMweb endpoints resolve a UID, `copy_hash` naming the copy: what the framed viewer reads. |
| `GET` | `/dicom/studies/{hash}/access/` | List the study's access rights other than the author's own — see [Access control](#access-control). |
| `POST` | `/dicom/studies/{hash}/access/` | Grant a user an access right (`access_target_id`, `can_read` / `can_write` / `can_share` / `can_annotate`, `expires_at`). |
| `DELETE` | `/dicom/studies/{hash}/access/{right_id}/` | Revoke one access right. |
| `GET` | `/dicom/wado/` | WADO-URI: stream one DICOM instance file by `objectUID` (+ optional `studyUID` / `seriesUID` narrowing). Also at `/dicom/copies/{hash}/wado/`. |
| `GET` | `/dicomweb/studies` | QIDO-RS: search the studies the caller may list — see [DICOMweb](#dicomweb). |
| `GET` | `/dicomweb/studies/{study_uid}/series` | QIDO-RS: the series of one study. |
| `GET` | `/dicomweb/studies/{study_uid}/metadata` | WADO-RS: instance metadata of a whole study. |
| `GET` | `/dicomweb/studies/{study_uid}/series/{series_uid}/metadata` | WADO-RS: instance metadata of one series. |
| `GET` | `/dicomweb/copies/{hash}/studies…` | The four above for a page opened on one copy — see [DICOMweb](#dicomweb). |

Every endpoint annotates its `Activity` row via `log_activity` with a `dicom.<resource>.<action>` verb, and the purge task and the import command open a `with_system_activity` scope; the full set is in the [verb registry](#verb-registry).

### Upload time

A study's `created_at` is served exact to its author and to superusers, and truncated to the first of its month (UTC) to every other reader, in the list and the detail alike. It is the recording rule, applied through the same function: an upload usually follows the examination within hours, so the exact time would return the acquisition date the pass replaced with a dummy. No other surface serialises it; the DICOMweb responses and the attachments listing carry no upload time.

### Attachment target

`attached_to_id` is the recording's public hash, the 32-character identifier every recording response and the attachments listing carry. The 64-character content fingerprint is accepted too; several recordings can share one, so the first the caller may write is taken. A recording that does not exist and one the caller may not write both answer 404. The study is attached only by a batch that adds at least one new file: when every file is a duplicate, the duplicates' reports and the 400 say that nothing was attached.

### OHIF JSON format

`GET /dicom/studies/{hash}/ohif-json/` returns the DICOMweb JSON structure expected by OHIF's `dicomjson` datasource:

```json
{
  "studies": [
    {
      "StudyInstanceUID": "...",
      "PatientName": "...",
      "series": [
        {
          "SeriesInstanceUID": "...",
          "Modality": "CT",
          "instances": [
            {
              "metadata": { "Columns": 512, "Rows": 512, ... },
              "url": "dicomweb:/plugin/dicom/api/v1/dicom/wado/?objectUID=..."
            }
          ]
        }
      ]
    }
  ]
}
```

Instance URLs are root-relative, like the `platform` source's `wadoUriRoot`: the viewer and the endpoint share an origin, and a URL built from the request's scheme reads `http:` behind a TLS proxy that does not forward it, which the browser then blocks as mixed content.

Values are numbers where DICOM's are numeric strings (DS, IS), because OHIF does arithmetic on this metadata, and a tag the file did not carry is left out rather than sent empty — OHIF reads an empty `WindowWidth` as a zero-width window and renders every image as a black-and-white threshold. Instances are ordered by numeric `InstanceNumber`. `RescaleSlope` / `RescaleIntercept` are sent so CT values reach OHIF in HU: OHIF takes the modality LUT from this metadata, not from the file.

Multi-frame instances are expanded: each frame gets its own entry with a `&frame=N` suffix on the URL, the 1-based parameter both the `dicomjson` source and the WADO-URI image loader read. The loader strips it before fetching, so every frame is served from one request for the file. A [header-bearing object](#header-bearing-objects) is listed once with its naturalised header in `metadata`, since its loader reads the frames itself and a header copy per frame would grow with the square of the frame count.

### WADO-URI

`GET /plugin/dicom/api/v1/dicom/wado/?requestType=WADO&objectUID={SOPInstanceUID}` streams the stored DICOM file with `Content-Type: application/dicom`. SOP UIDs are unique per series rather than globally, so the lookup collects every matching ready instance (narrowed by `studyUID` / `seriesUID` when given) and picks the caller's own copy first, then the first copy the caller can read. Missing instances and access denials both return 404, so callers cannot probe for the existence of instances they cannot read.

OHIF's WASM-based decoders (JPEG-LS, JPEG 2000, HTJ2K) need `SharedArrayBuffer`, which requires the COOP/COEP/CORP triple on every response. Those headers are set platform-wide by [`epicurrents.middleware.CrossOriginIsolationMiddleware`](../../epicurrents/middleware.py) — enable it deployment-wide with `ENABLE_CROSS_ORIGIN_ISOLATION=True` in `.env`. See [Cross-origin isolation](#cross-origin-isolation) below for the full requirement.

## Purge

`DELETE /dicom/studies/{hash}/` sets `deleted_at`; the rows and files stay on disk but drop out of every listing and read path. `study_hidden_from_reader` is a read-visibility gate, so no grant of any kind reaches a trashed study, superusers excepted. After `DICOM_TRASH_RETENTION_DAYS` (default 30) the `dicom.purge_deleted_dicom_studies` Celery task hard-deletes the study tree — the GDPR Art. 17 erasure half of the soft-delete contract, the imaging analog of `purge_deleted_media`. It is scheduled every 3 hours via the plugin's `CELERY_BEAT_SCHEDULE` contribution. The backup archives made while the study was stored hold it until they expire ([docs/operations.md → The backup horizon](../../docs/operations.md#the-backup-horizon)).

The task is ⚠️ load-bearing. Its purge filter (`deleted_at__isnull=False, deleted_at__lt=cutoff`) is the line between erasing patient-identifying imaging past the window and reaping live studies. File unlinking happens in the `pre_delete` receiver ([signals.py](signals.py)) inside each per-study delete, so an unlink failure rolls that study's deletion back and the next run retries — rows and files never diverge. The same receiver fires on `erase_user`'s account cascade, so account erasure cleans the stored files too. An orphan branch reaps `pending` instances older than 24 hours (rows stranded between an upload's DB commit and its file move by a crashed request). A staging sweep then unlinks `*.dcm` and `*.dcm.deid` files in `DICOM_STAGING_PATH` whose modification time is older than the same 24 hours (`STAGING_FILE_MAX_AGE`) and which no `pending` row names: what a request that died before its transaction leaves, and the rewritten copy of a reaped orphan, neither of which any row leads to. It touches no other name and no other directory, and its count is the task result's `swept`. Per-row deletes fire the audit signals inside the `with_system_activity` scope, so each erasure lands in `ObjectChangeLog` under one `dicom.purge` activity. See `TestPurgeDeletedDicomStudiesContract` in [tests/test_tasks.py](tests/test_tasks.py) before modifying.

There is no trash listing / restore endpoint yet; until the retention window closes an operator can clear `deleted_at` manually.

### Account erasure and preserved originals

With preservation on, `erase_user` prints the originals-volume directories of the subject's uploads for the operator to remove out of band, since the platform never reads that volume. For DICOM it lists `plugins/dicom/<stored prefix>` for each rewritten file that still has an instance row. An original preserved for a file the pass refused, or for an instance since purged, has no row: only the `author_id` in its `manifest.json` ties it to the subject. The listing therefore ends with a line naming `plugins/dicom/*/manifest.json` and the subject's id, and completing the erasure means searching those manifests for it, for example with `grep -l '"author_id": <id>' <originals>/plugins/dicom/*/manifest.json`, and removing each directory found.

## Management command

```bash
python manage.py index_dicom /path/to/archive/ --user admin [--dry-run] [--resume] [--confirm-burned-in]
```

Bulk-imports an existing DICOM directory tree through the same [ingest.py](ingest.py) logic as the upload endpoint: each candidate file is prepared, rewritten through the header pass to `DICOM_UPLOAD_PATH` (the archive is only read), and persisted as a `ready` instance. `--resume` skips files whose as-archived SHA-256 already appears on one of the owning user's instances as `source_hash`, so a crashed run can be restarted without duplicates. UIDs are replaced under the key of the user named by `--user`, the same key that user's uploads get. Files outside the [acquisition allowlist](#burned-in-text) are held back and counted until the run carries `--confirm-burned-in`. The whole run opens a `with_system_activity("dicom.import", interface=command)` scope, so every row lands in the audit trail.

## Settings / env vars

| Variable | Default | Effect |
|---|---|---|
| `DICOM_UPLOAD_PATH` | `<MEDIA_UPLOAD_PATH>/../dicom` (`/data/media/dicom` in the compose stack) | Directory for indexed DICOM files. On the media volume because the plugin brings no volume of its own, and that one is writable in web and celery. The backup covers `/data/media/dicom` only ([borgmatic/emit_runtime_config.py](../../borgmatic/emit_runtime_config.py)): files stored anywhere else are in no backup. |
| `DICOM_STAGING_PATH` | `<MEDIA_UPLOAD_PATH>/../dicom-staging` | Temporary landing zone during upload, on the same volume so the move into storage is a rename. |
| `DICOM_DEIDENTIFY_ON_INGEST` | `True` | Rewrite every file through the [de-identification](#de-identification) pass at ingest. Off stores and serves files as uploaded. |
| `DICOM_RETAIN_PATIENT_CHARACTERISTICS` | `False` | Keep patient sex, age, size and weight (Annex E's Retain Patient Characteristics option). |
| `DICOM_UID_KEY` | empty | HMAC key for UID replacement. Generated by `init_env` and `scripts/enable_plugin.sh dicom`; while empty with de-identification on, ingest is refused. Changing it makes a later upload of a study already held a separate study. |
| `DICOM_OHIF_DIST_PATH` | `plugins/dicom/ohif-dist` | Filesystem path to the built OHIF dist served by Django. |
| `DICOM_OHIF_DEMO_DATA` | `False` | Development only: serve the [demo data overlay](#demo-data-for-development). Ignored unless `DEBUG` is on. |
| `DICOM_MAX_UPLOAD_FILES` | `500` | Maximum files per upload request. |
| `DICOM_MAX_UPLOAD_FILE_SIZE` | `2147483648` (2 GiB) | Maximum size of a single uploaded file, in bytes. |
| `DICOM_MAX_HEADER_SIZE` | `67108864` (64 MiB) | Maximum size, in bytes, of what one file holds besides its pixel data, which is the part [read into memory](#ingest). |
| `DICOM_TRASH_RETENTION_DAYS` | `30` | Days a trashed study stays recoverable before the purge hard-deletes it. |

## Access control

`DicomStudy` participates in the platform's `AccessRight` system. A study is readable by:

- Its author (who receives a full self-`AccessRight` at study creation, mirroring recordings).
- Superusers.
- Any user with an active `AccessRight` row (`can_read=True`) pointing at the study — created through the access endpoints, which the Share dialog on the study list drives.
- Anyone who can read the study's *attached parent* (typically the recording acquired in the same session), through the `can_read_via_attachment` extension in [permissions.py](permissions.py). Attachment-inherited studies do not appear in the flat study list; they surface through their parent, and through the [attachments listing](../../recordings/README.md#attachments). The extension's listing answer, `attachment_read_candidate_ids`, names the live studies attached to a parent the caller might read, so a tag or dataset holding many studies the caller cannot open is not checked study by study; the failed-parent and stored-as-uploaded refusals stay with the per-object check. Its batch form, `read_via_attachment_batch`, decides a page of studies through their parents and applies both refusals as the extension does; [tests/test_batch_read_parity.py](tests/test_batch_read_parity.py) holds the two together.
- Anyone who can read a dataset holding the study, through the library's dataset extension. A study is a dataset, collection and tag member by its hash through the [item-type registry](../../library/README.md#member-types), never in a release-gated dataset, since the gate has no way to hide a study before its release; "Add to dataset" on the study list adds one.

**A study stored without the header pass is given to nobody who reads it under `apply_middleware`**, however the grant is reached: a dataset, an attachment or a direct row. The plugin registers that as a terms refusal (`register_terms_refusal` in [epicurrents/permissions.py](../../epicurrents/permissions.py)), so every surface that resolves a study inherits it; the study's own author is exempt, and a dataset listing leaves such a study out before it pages (`withheld_under_middleware` on the item type) for a reader who would be refused it, while the dataset's author and superusers are listed every member so one can be removed and a row carries `platform_pass` (`none` or `dicom-header`) for the interface's "stored as uploaded" cue, which [tests/test_dataset_members.py](tests/test_dataset_members.py) pins to the refusal. The study list and the [DICOMweb](#dicomweb) search decide the studies a caller holds a direct row on through `get_read_access_results`, a chunk at a time (`listed_studies` in [dicomweb.py](dicomweb.py)), so they inherit the refusal with every other rule of the per-object check; [tests/test_dicomweb.py](tests/test_dicomweb.py) holds them to its answer with rows written through the ORM, no endpoint writing a de-identifying one today. No DICOM path de-identifies per grant, so a de-identifying grant changes two things for a study: what the platform knows to be raw is withheld rather than served, and annotation text on the study written by someone else is withheld, as on a recording. A study reached through its attachment is read on the terms the caller reads the parent on.

Trashing requires authorship or superuser status, since the purge destroys the study. Detaching a study is for its author, the recording's author and superusers, since no endpoint or rollback attaches it again. Write access (the contact positions) requires authorship, superuser status, or a `can_write` grant. Sharing requires authorship, superuser status, or a `can_share` grant. Annotating a study requires authorship, superuser status, or read together with a `can_annotate` or `can_write` grant on it, or the right to annotate the parent it is attached to. Series and instances are not independently shareable; access is always inherited from the study. Trashed studies are hidden from every surface — including attachment inheritance — and direct hash lookups return 404 rather than 403, so access denials are indistinguishable from missing studies.

**Granting** follows the dataset rules through `epicurrents.granting`, so a study and a dataset are shared alike: managing access needs authorship, superuser status or a `can_share` grant; a delegated grant confers only what its holder has; a target that already holds a right answers 409; and the author's own row is revocable only by the author or a superuser. The study list carries `can_share` per study, and the Share dialog in [DicomStudiesView.vue](../../frontend/src/plugins/dicom/DicomStudiesView.vue) is the shared `AccessRightsPanel` with only the user mode offered.

Two deliberate limits. Only user targets are accepted: group grants are wanted but not built. The study list and the [DICOMweb](#dicomweb) search honour a group row, on the terms the per-object check reads it by, so enabling them means accepting `access_target_group_id` here and offering the panel's group mode. And no grant carries `apply_middleware`: a study is de-identified once, when it is stored, not per grant, so every row is written with it off rather than claiming a per-recipient sanitisation that does not happen. The dialog's notice follows the study's `deidentification_version`: it says the platform cleared header fields as a safeguard, that the content stays the uploader's responsibility and that the images were checked by the uploader where a check applied, or that no safeguard was applied and recipients get the files as uploaded.

Studies readable only through an attachment stay out of both study lists by design; they are reached through their parent recording.

## Viewer URL pattern

The OHIF viewer is mounted at `/plugin/dicom/ohif/` via [public_urls.py](public_urls.py), and the build is made for that mount (`PUBLIC_URL` in the build script, `routerBasename` in [ohif-app-config.js](ohif-app-config.js)); moving it means rebuilding. OHIF's routes are `/<mode>/<data source>`, and `viewer` is the longitudinal mode. Two data sources are configured, and a study opens through either:

```
/plugin/dicom/ohif/viewer?StudyInstanceUIDs=<uid>&copy=<hash>          platform (the default)
/plugin/dicom/ohif/viewer/dicomjson?url=<encoded-ohif-json-url>       dicomjson
```

The bare `/plugin/dicom/ohif/` is OHIF's study list, filled by the `platform` source's [DICOMweb](#dicomweb) search, and opening a row uses the first form without `copy`. `copy` names the exact copy by its hash, as [UID resolution](#dicomweb) describes. The second form names the exact copy by its hash rather than resolving a UID. The [embedded view](#embedded-view) frames `/plugin/dicom/api/v1/dicom/studies/{hash}/viewer/`, which checks the caller can read the study and redirects to the first form with its UID and hash, and "View" on the Vue study list opens the signed-in viewer on it in a new tab. `/plugin/dicom/` redirects to the Vue study list. Any sub-path without a file extension falls back to `index.html` for OHIF's client-side routing, and a missing file with one answers 404 rather than the HTML document.

## Embedded view

The signed-in viewer opens a study in its radiology view, which frames the study's OHIF page in a same-origin iframe rather than loading OHIF into the viewer's own document. OHIF's main bundle compiles code with `new Function`, which the SPA's `script-src` refuses, and it brings a global stylesheet, a router that reads the page URL, document-wide hotkeys and no teardown API; in the frame all of that stays in OHIF's document under the mount's own policy. The viewer edition knows nothing of DICOM: its `rad` module takes a study by the address of a page that renders it, through the `rad/viewer-url` importer, and that address is the study's `viewer/` endpoint, which redirects to the `platform` form above. It is the `platform` form rather than `dicomjson` because OHIF 3.13 loads a multi-frame [segmentation](#header-bearing-objects) through that source only. That form addresses a study by UID, which another author's copy may repeat, so the redirect adds the hash and the page asks for everything under it ([UID resolution](#dicomweb)). The redirect carries the mount's framing headers, since the frame passes through it. Plan and decisions in [dicom-embedded-view-plan.md](../../docs/engineering-notes/dicom-embedded-view-plan.md).

- **Framing.** Every response of the OHIF mount carries `frame-ancestors 'self'` in place of the platform's `'none'`, and `X-Frame-Options: SAMEORIGIN` ([views.py](views.py)); no other response changes. The frame shares the session cookie and the cross-origin isolation headers, so the codecs keep `SharedArrayBuffer`.
- **Framed mode.** [ohif-app-config.js](ohif-app-config.js) checks `window.parent !== window`. Framed, OHIF's study list and the header's return arrow are off, and the logo is replaced by a Back button that posts `{ type: 'epicurrents:radiology:return' }` to the parent at this origin; the radiology view answers it with the nearest step of its trail, the recording the study is attached to or else the dataset. OHIF's investigational-use notice is off in the frame, since the study endpoints serve only signed-in users and the platform viewer spares those its own disclaimer. Framed, the configuration also answers three messages from this origin: `{ type: 'epicurrents:radiology:highlight', contacts: [...] }` marks the segments whose label names one of the contacts, case aside, in each loaded segmentation that has one, or the segment named after a contact's shaft (`LAMY` for `LAMY3`) where a segmentation drawn per shaft has none for the contact, filled and outlined with the others dimmed in a 2D viewport and the other surfaces hidden to their shadow in a 3D one, `{ type: 'epicurrents:radiology:clear' }` restores what it changed, and `{ type: 'epicurrents:radiology:show-contacts', shown }` shows every placed contact or only the highlighted ones again ([Contact positions](#contact-positions)). The sender is not compared with `window.parent`: a frame moved into a Picture-in-Picture window has that window as its parent while the application posting to it is the page that opened it, and a window of this origin could script the frame directly anyway. The viewer's side pane posts them while the pointer is over an event of the recording the study is attached to, naming the event's electrodes ([stereo-EEG contact linking](../../docs/engineering-notes/seeg-contact-linking-plan.md)). Where the study places its contacts, a highlight also marks each named contact where it is ([Contact positions](#contact-positions)). The match is on Segment Label, which the [de-identification](#de-identification) pass keeps. Standalone, the viewer keeps its list and its logo, and the notice stays hidden for 30 days once confirmed.
- **How a study reaches the viewer.** Three routes, each through the plugin's `viewerItems` source in [viewerItems.ts](../../frontend/src/plugins/dicom/viewerItems.ts): `?dicom=<hash>[,…]` on the viewer URL; a study attached to a listed recording, from the [attachments listing](../../recordings/README.md#attachments), listed after its recording; and a study in a dataset, from the dataset item listing. None is listed to a reader holding only a share token, since the study endpoints authenticate by session only.
- **Layout and theme.** The radiology view hides the dataset navigator, since OHIF has a study panel of its own and needs the width, and shows the footer's dataset › study trail, whose dataset step brings the navigator back. The view is dark and the others light; the switch crossfades through the View Transitions API ([interface README](../../frontend/viewer/interface/README.md)).

## Contact positions

A study can place the electrode contacts or sensors of the recording it is attached to on its images, so the [embedded view](#embedded-view) marks a contact where an event names it, rather than only the segment of its shaft. Each placed contact is a name, as the recording names its channel, and a position in millimetres in the study's patient coordinates (LPS), the frame Cornerstone draws in: in tissue for a depth contact, on the scalp for a scalp electrode, above it for a MEG coil. Three fields are optional: `orientation`, a unit vector pointing away from the head, the outward normal of a surface contact or a MEG coil; `radius`, what its marker is drawn with; and `type`, one of `seeg`, `ecog`, `eeg` and `meg`. A position recorded in another frame, a digitiser's head coordinates or a MEG device's, is brought into the study's before it is placed; nothing at the platform can tell one frame from another.

**The file.** Positions are placed from a 3D Slicer markups file (`.mrk.json`): a point list placed on the study's images, one point per contact named as its channel, uploaded from the study list's Contacts dialog, with a type and radius for the whole file if wanted. [contacts.py](contacts.py) reads it and refuses the whole file on any problem rather than placing part of it. A file must declare its coordinate system: a point in RAS has its first two coordinates negated, and one with no declaration is refused, because the same numbers read in the other system mirror every contact with nothing to show for it. Only names and positions are kept. Slicer gives every point an orientation whether or not anyone set one, so a file's orientations are not read; the field is for a reader of a format that records one. A point's label must look like a channel label, a letter followed by letters, digits, primes, dots, hyphens or underscores, with at most one space before a number (`MEG 0111`), so a label cannot carry a phrase. Like the rest of a study, a placed file is its submitter's responsibility; the positions are what the platform keeps of it.

**In the frame.** The page reads the positions of the study it opened once, by UID and hash, from `/dicom/contacts/`. On a highlight message, each named contact with a position is marked in every viewport: a 2D viewport draws the disc its plane cuts from the contact's sphere, no smaller than a few pixels and nothing where the plane misses it, and a 3D viewport adds the sphere, through Cornerstone's `mesh:` loader from a blob address of OBJ text the page writes ([Content Security Policy](#content-security-policy)), with a ring drawn over it. The ring is there because a contact inside the head is hidden by the volume rendering, which draws over geometry within it. A clear removes the markers with the segment marks. Showing every placed contact draws them all, outlined, with the hovered ones filled, so whoever placed them can check them against the images. Once the page has loaded, it posts `{ type: 'epicurrents:radiology:contacts', count }` to its parent when the study places any; the viewer's side pane answers with a `show-contacts` message and offers the toggle in its own header, posting its last highlight again too, since a page framed anew, as a frame moved into the side pane's detached window is, has none. A parent that does not answer within half a second, the radiology view, gets a Show contacts button at the frame's lower left instead, which floats rather than sitting beside Back, where OHIF centres its toolbar over whatever a narrow frame puts there. The overlays and the spheres are not segmentations, so OHIF's segmentation panel lists none of them. A change of layout or protocol replaces OHIF's viewports, and with them the overlays, the spheres and the segment styles a highlight made, so the frame keeps the last highlight and applies it again once the change settles: when Cornerstone enables a viewport element, when a volume or an image set is loaded into one, and when a segmentation representation is added, which also marks a segmentation loaded after the highlight.

## DICOMweb

The `platform` data source is the plugin's own DICOMweb surface under `/plugin/dicom/api/v1/dicomweb`: QIDO-RS search over studies and over a study's series, and WADO-RS metadata for a study or a series. Everything is answered from the indexed rows in [dicomweb.py](dicomweb.py) and returned as `application/dicom+json` encoded by pydicom, so each attribute carries its VR and DS / IS values are numbers. The exception is [header-bearing objects](#header-bearing-objects), whose metadata also carries the stored file's header. Pixels still come from [WADO-URI](#wado-uri), which the configuration names as the source's `wadoUriRoot` with `imageRendering: 'wadouri'`; there is no WADO-RS frame or bulkdata retrieval and no STOW.

**Scope and UID resolution.** The search lists what the Vue study list lists — owned studies and direct read grants, never attachment-inherited ones. A `StudyInstanceUID` is unique per author, and DICOMweb addresses a study by UID alone. With de-identification on, two users who uploaded the same study hold two copies under two [UIDs](#de-identification), so a UID names one copy and a reader granted both sees two studies; stored as uploaded, the copies share the source UID. For that case a UID resolves to the caller's own copy, then to the lowest-keyed listed copy, then to the lowest-keyed copy readable by any route; the search collapses copies to the same choice, so a list row and the study it opens are one copy. WADO-URI serves the instance of the same copy. A series UID is looked up only inside the resolved copy.

A UID alone therefore lets anybody's upload stand in: with de-identification off, whoever knows a study's UID can upload images under it, share them directly with a reader of the real study, and win over a copy that reader holds only through its recording or a dataset. So a page the platform opens names its study by hash as well (`copy` in its address), and [ohif-app-config.js](ohif-app-config.js) points the source at `/dicomweb/copies/{hash}` and `/dicom/copies/{hash}/wado/`. There the study's own UID means that study and nothing else, answering 404 when it is trashed or unreadable, a search naming the UID finds it even where the study list leaves it out, and any other UID resolves as above, since OHIF keeps its source when another study is opened from its list. A study opened from OHIF's own list, or from an address without `copy`, still resolves by UID alone.

The rest of the rules hold for both. An unreadable, trashed or unknown study or series answers 404.

**Matching.** `StudyInstanceUID` takes a list (backslash- or comma-separated); `PatientName`, `PatientID`, `AccessionNumber` and `StudyDescription` match case-insensitively on the literal part of a `*` / `?` pattern; `StudyDate` takes a date or a range open at either end; `ModalitiesInStudy` matches any of the listed modalities. Other attributes are ignored, as QIDO allows, and `includefield` is ignored too (`qidoSupportsIncludeField: false`): the response attribute set is fixed. `limit` and `offset` page the result; an unreadable value is treated as absent.

**Encoding.** An attribute the row does not hold is left out rather than sent empty, and a value that does not parse for its VR — a malformed DS, or `NaN` / `inf`, which parse but encode to JSON no browser accepts — drops only that attribute, so one bad header cannot make a study unloadable.

**Audit.** The search records the names of the filters it was given and never their values, since a filter value is whatever was typed into the study list, a patient's name included.

## Header-bearing objects

A segmentation, parametric map, RT structure set or structured report keeps its content in the header: OHIF's handlers read the segment definitions, the referenced series and the per-frame positions from the instance metadata, and report the SOP class as unsupported when the metadata holds only the indexed image attributes. For the SOP classes in `HEADER_SOP_CLASSES` ([dicomweb.py](dicomweb.py)) the WADO-RS metadata and the [OHIF JSON](#ohif-json-format) therefore read the stored file's header with `dicomweb.file_header`, without pixel data, with every binary value removed at any depth and with private attributes dropped, and lay the indexed attributes over it so the study and series a listing shows are the ones the metadata names. It is the file [WADO-URI](#wado-uri) serves the same caller under the same access check, so the header tells a caller nothing the bytes did not. A file that is missing or does not parse falls back to the indexed attributes with a logged warning.

OHIF 3.13 loads a multi-frame segmentation through the `platform` source only. Its SEG loader expands frames from a `/frames/N` URL or from the data source's per-frame image ids, and the `dicomjson` source returns an instance's URL unchanged for every frame, so a study opened through `dicomjson` lists the segmentation and stacks every frame of it at one position. The [embedded view](#embedded-view) opens studies through the `platform` source for that reason.

## Demo data for development

Trying the viewer on CT, MR, PET, SEG, SR, microscopy and the other study types OHIF handles would otherwise need radiology data of one's own. With `DICOM_OHIF_DEMO_DATA=True` and `DEBUG` on, [views.py](views.py) appends [ohif-app-config.demo.js](ohif-app-config.demo.js) to the served `app-config.js`. The overlay adds OHIF's public demo DICOMweb server as a data source named `demo`; its study list is at `/plugin/dicom/ohif/?datasources=demo`, beside the platform's own at the bare mount.

The demo origin is added to `connect-src` on the viewer's responses only while the overlay is served. The browser then talks to that server directly: the requests carry no platform cookie and no platform data, and the studies are public sample data. The `DEBUG` condition is what keeps this off a production deployment whatever its `.env` says; the overlay is not part of the OHIF build, so a package carries it but never serves it.

## Cross-origin isolation

OHIF's WASM-based decoders (JPEG-LS, JPEG 2000, HTJ2K) need `SharedArrayBuffer`, which is only available in cross-origin-isolated browsing contexts. The browser flips on `crossOriginIsolated` only when every response carries the COOP/COEP/CORP triple:

- `Cross-Origin-Opener-Policy: same-origin`
- `Cross-Origin-Embedder-Policy: require-corp`
- `Cross-Origin-Resource-Policy: same-origin`

**Set `ENABLE_CROSS_ORIGIN_ISOLATION=True` in `.env`** when enabling this plugin. The platform-wide [`CrossOriginIsolationMiddleware`](../../epicurrents/middleware.py) then sets the triple on every response — the OHIF HTML, WADO downloads, the Vue SPA, and the API alike.

The plugin does **not** set the env var itself. A deployment may have explicitly disabled cross-origin isolation (e.g. to support an embed scenario that doesn't tolerate `COOP: same-origin`), and a plugin re-enabling it from [settings.py](settings.py) would silently override that decision. The dependency is documented here; the deployment decides.

Reverse proxies (nginx, Caddy, …) in front of Django must pass these headers through or set them themselves. See `nginx.conf.example` for the required snippet.

## Content Security Policy

The image loader's codec worker compiles code with `new Function`, which the platform's `script-src` refuses, so under the production policy every compressed study (JPEG 2000 and the other WASM codecs) fails to decode while uncompressed ones render. [views.py](views.py) therefore sends the platform policy with `'unsafe-eval'` and `'unsafe-inline'` added to `script-src` on every response it serves, in the same enforce or report-only mode as the platform's. The security middleware sets its own policy with `setdefault`, so the SPA and the API keep the strict one.

The relaxation covers the whole OHIF mount rather than the worker alone because the worker is an unnamed numbered chunk whose name changes with every build. `'unsafe-inline'` is for the inline scripts in OHIF's own `index.html`; the rest of the platform refuses them. The same responses replace `frame-ancestors` with `'self'` for the [embedded view](#embedded-view), and add `blob:` to `connect-src`, because Cornerstone's mesh loader requests a contact marker's sphere by address and the page hands it a blob address of text it wrote; a blob address belongs to the origin that made it, so this reaches nothing outside the page. The whole path, the framed viewer included, was driven in Chrome under the enforced production policy with no violation reported.

`dicomjson` fetches whatever `url` names: OHIF restricts the origin only when it has authentication of its own, which it does not here. The platform's `connect-src 'self'` is what refuses a crafted link pointing the viewer at another origin's metadata or pixels, so a deployment that widens `connect-src` widens what such a link can load.

## Verb registry

Audit verbs this plugin emits. A new verb belongs here in the same commit as the endpoint that emits it: the [`audit-trail-completeness`](../../.review/agents/audit-trail-completeness.md) review agent matches each endpoint's verb against this table and fails the commit when it finds no row. The heading is matched exactly, so keep it as it is.

A † marks a verb emitted from a Celery task or management command rather than an endpoint. The base actions and the distinctions between them are in [activity/README.md](../../activity/README.md#verb-taxonomy); core-app verbs are in the registry after it.

| Verb | Emitted by |
|---|---|
| `dicom.import` | `handle` † |
| `dicom.instance.download` | `wado_uri` |
| `dicom.purge` | `purge_deleted_dicom_studies` † |
| `dicom.study.access.grant` | `grant_study_access` |
| `dicom.study.access.list` | `list_study_access_rights` |
| `dicom.study.access.revoke` | `revoke_study_access` |
| `dicom.series.list.qido` | `qido_series` |
| `dicom.study.contacts.delete` | `clear_study_contacts` |
| `dicom.study.contacts.read` | `get_study_contacts` |
| `dicom.study.contacts.update` | `set_study_contacts` |
| `dicom.series.read.metadata` | `wado_series_metadata` |
| `dicom.study.detach` | `detach_study` |
| `dicom.study.list` | `list_studies` |
| `dicom.study.list.qido` | `qido_studies` |
| `dicom.study.read.ohif_json` | `get_ohif_json` |
| `dicom.study.read.viewer` | `open_study_viewer` |
| `dicom.study.read` | `get_study` |
| `dicom.study.read.metadata` | `wado_study_metadata` |
| `dicom.study.trash` | `delete_study` |
| `dicom.study.upload` | `upload_dicom` |

## Extension points

- **Custom OHIF config**: Set `OHIF_APP_CONFIG` before running [build_ohif.sh](../../scripts/build_ohif.sh) to install another configuration file in place of [ohif-app-config.js](ohif-app-config.js), adding customizations or data sources. Keep `routerBasename: '/plugin/dicom/ohif'` and an `httpErrorHandler` — OHIF throws on a failed image request when the handler is absent, which hides the original failure.
- **Additional metadata tags**: Add fields to `DicomInstance` and extract them in `ingest.py:extract_instance_fields` — then surface them in the OHIF JSON via `urls.py:_instance_metadata`.
- **Pixel redaction**: A redaction stage for burned-in text would run on the instances with `pixel_review = attested` and replace the attestation — see the [roadmap](#roadmap).

## Gotchas

- **Non-image DICOM objects**: SR (Structured Reports), RT Plans, and similar non-image SOP classes index correctly (the pixel fields are null) but will not render in the OHIF viewer without the appropriate OHIF extension/mode loaded.
- **WASM codecs**: OHIF requires `SharedArrayBuffer`. Set `ENABLE_CROSS_ORIGIN_ISOLATION=True` in `.env` to enable it deployment-wide — see [Cross-origin isolation](#cross-origin-isolation) for the requirement and the reverse-proxy implications.
- **Multi-frame instances**: Each frame is listed as a separate OHIF instance with a `&frame=N` URL suffix. OHIF handles this correctly for CT/PET multi-frame, but older single-frame-oriented extensions may show duplicates.
- **Changing `DICOM_UID_KEY`**: every UID is keyed on it, so a study uploaded before the change and again after becomes two studies. Keep the key with the rest of `.env`.
- **One study, two uploaders**: UIDs are keyed on the author as well, so the halves of a study uploaded from two accounts are two studies and stay so. Import an archive for the account that will own it.
- **Derived series ask for a confirmation**: reformats, ADC maps, dose reports and anything else whose Image Type does not begin `ORIGINAL`, `PRIMARY` are held for the uploader even under CT, MR or PET, as is a file with no Image Type. See [Burned-in text](#burned-in-text).
- **Re-uploading a downloaded file**: a file fetched from the platform already carries replaced UIDs, which the pass replaces again, so it arrives as a new study rather than joining the one it came from.
- **Dummied dates**: every stored date is `19850101`, so QIDO date filters and the date in OHIF's study list say nothing about when a study was acquired, and the platform's own study list shows none. A deliberate result of [de-identification](#de-identification), not a fault.
- **Attaching after upload**: a study is attached to a recording only by the upload's `attached_to_type` / `attached_to_id`; it can be detached later, but not attached or moved.
- **Keyboard inside the frame**: the viewer's shortcuts do not reach a focused OHIF frame. That is the isolation working; click outside the frame to use them.
- **Duplicate uploads**: Re-uploading an instance that is already `ready` in the same study is rejected per file (DICOM identity semantics — same SOP UID means same object; replacing bytes under an already-served instance would be a silent mutation). Re-uploading a `pending`/`failed` instance replaces it.

## Troubleshooting

### OHIF viewer fails to decode images or shows a blank canvas

OHIF's compressed-pixel decoders (JPEG-LS, JPEG 2000, HTJ2K) run as WASM modules that need `SharedArrayBuffer`. The browser only makes SAB available in a cross-origin-isolated browsing context — which requires the COOP/COEP/CORP triple on every response. If those headers are missing, the decoders fail silently and the viewer renders nothing for compressed studies.

Symptoms:
- Browser console: `SharedArrayBuffer is not defined`, or `crossOriginIsolated` is `false`.
- Studies stored as uncompressed render fine; compressed studies show blank canvas or a decode error.

Fix:
1. Set `ENABLE_CROSS_ORIGIN_ISOLATION=True` in `.env` and run `docker compose up -d` ([with `COMPOSE_FILE` set on production](../../docs/operations.md#dev-vs-production-compose)).
2. Verify the response headers reach the browser — `curl -I https://your-host/plugin/dicom/ohif/` should show all three headers (`Cross-Origin-Opener-Policy`, `Cross-Origin-Embedder-Policy`, `Cross-Origin-Resource-Policy`).
3. If you're behind a reverse proxy (nginx, Caddy, Traefik, …) the proxy must pass through or set the headers itself. See `nginx.conf.example`.

The platform-wide middleware handles step 1's actual header-setting. See [Cross-origin isolation](#cross-origin-isolation) for the full requirement.

### Uncompressed studies render but compressed ones do not

Browser console: `EvalError: Evaluating a string as JavaScript violates the following Content Security Policy directive`, from the worker `dicomImageLoader`. The OHIF responses are missing the relaxed `script-src` described under [Content Security Policy](#content-security-policy). Check `curl -I https://your-host/plugin/dicom/ohif/` for `'unsafe-eval'`; a reverse proxy that sets its own `Content-Security-Policy` replaces the one Django sent.

### Every image renders as a black-and-white threshold, or CT values are off by 1024

The OHIF JSON is missing or misstating the windowing or rescale tags — see [OHIF JSON format](#ohif-json-format). Studies indexed before the rescale fields existed carry empty values for them; re-import them.

## Roadmap

### 🟡 Redact burned-in text

The [burned-in text](#burned-in-text) gate rests on the uploader's confirmation. An optional Celery stage running `presidio-image-redactor` on the attested instances would check the pixels on the platform and could replace or supplement it; the attested instances are findable by `pixel_review`. Too heavy for the synchronous upload path ([dicom-deidentification-tools.md](../../docs/engineering-notes/dicom-deidentification-tools.md)).

### 🟢 Attach after upload

A study can be attached to a recording only at upload. An endpoint to attach or move one, mirroring the media app's `PATCH attached_to`, would let a study uploaded first be paired with its recording later.

### 🟢 Safe private attributes

Private attributes are deleted wholesale. A modality whose reading needs one (MR diffusion b-values are the likely first) would need a safe-private allowlist in [deidentify.py](deidentify.py), as Annex E's Retain Safe Private option describes, with a version bump.

Resolved earlier roadmap items, for the record: de-identification on ingest ([De-identification](#de-identification)), session-CSRF chokepoint routing (`_require_auth` now calls `enforce_session_csrf`; contract test in [tests/test_csrf.py](tests/test_csrf.py)), `log_activity` verb coverage on every endpoint ([tests/test_api.py](tests/test_api.py) `TestDicomAuditTrail`), scheduled retention purge ([Purge](#purge)), and file cleanup on account erasure (the `pre_delete` receiver in [signals.py](signals.py)).
