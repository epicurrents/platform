# annotations

A generic annotation system: any platform object can carry any number of annotations created by any user who can read the object and holds the right to annotate it. Four concrete annotation types (`Annotation`, `Event`, `Interruption`, `Label`) attach via a generic FK pair, and a fifth model (`Code`) attaches standardised classification codes to the codeable subset (`Event`, `Interruption`, `Label`).

The annotation layer is intentionally lower-bar than write access: a user who can read a recording and holds the right to annotate it can add annotations. Editing or deleting an annotation requires authorship of that annotation, not write access to the recording itself.

## The four annotation types

All four extend the abstract `AnnotationBase`, which provides the generic FK target, identity (`object_hash`), integrity (`content_hash`), authorship, and timestamps. Pick the type by intent:

| Type | Purpose | Type-specific fields |
|---|---|---|
| `Annotation` | Free-form structured note bundling arbitrary JSON content. The "everything else" type — use when none of the others fit. | `name`, `content` (JSONField) |
| `Event` | Time-stamped event at a specific position in a signal. Optional duration (point-in-time when null). | `name` (may be empty, for an event its codes name), `timestamp`, `duration?`, `value?`, `event_class` (project-write-only: absent from the core `EventIn` / `EventPatch` schemas, written by project endpoints and read by export) |
| `Interruption` | Signal interruption / gap in a recording. | `timestamp`, `duration` |
| `Label` | Named label with optional structured value. Distinct from `Event` in that it's not necessarily time-positioned. | `name`, `value?` |

`Event`, `Interruption`, and `Label` all support `Code` attachments (`codes = GenericRelation(Code)`). `Annotation` does not.

## Identity and integrity

### `object_hash`

32-character alphanumeric string supplied by the caller, unique per `(target_content_type, target_object_id, concrete_type)`. It's the *public* identifier — annotation CRUD endpoints use `/{object_hash}`, never the integer PK. Two callers can use the same hash against different target objects without colliding; the same caller can't use the same hash twice against the same target with the same annotation type.

Convention: stored uppercase. The `save()` method uppercases the value before writing.

For server-generated annotations created during recording ingest, `annotation_hash(recording, suffix)` in [recordings/event_translation.py](../recordings/event_translation.py) derives a deterministic hash from the stem of the recording's random `stored_name` + a per-annotation suffix (`"original-annotations"`, `"interruption:<position>"`, `"source-events"`, `"original-annotation:<index>"` and `"source-event:<index>"` for the translated rows). Keyed on the stored name, which is fresh per upload, so re-uploading the same file produces a fresh set of hashes against the new Recording row. Never keyed on the PK: the hash is served to every reader, and a sequential PK behind a fixed suffix is brute-forced in under a second. Rows written before the change keep their PK-derived hashes.

### `content_hash`

HMAC-SHA256 under `DIGEST_KEY` ([epicurrents/digests.py](../epicurrents/digests.py)) of a sorted JSON payload covering the type, author, target content type, `object_hash`, the type-specific fields, *and* any attached codes. Recomputed on every `save()` and (for codeable types) after every `Code` mutation via a `post_save` / `post_delete` signal — the parent's hash stays in sync with its codes without the caller doing anything.

It is keyed and leaves out the target's primary key because it digests text a de-identified reader is not given: as a plain SHA-256 over the target's key it let such a reader confirm a guessed text offline, recover the recording's key from a row with no unknown text, and match a held original's annotations (6b-01). A row served with its text withheld is served with `content_hash: null` too, on every listing, the recording bundle route and the export. `manage.py rekey_digests` recomputes stored rows after an upgrade or a new key.

Three consequences:

- **The hash is meaningful within one deployment.** Two annotations with the same `content_hash` are equivalent in content. Use it for dedup checks and integrity verification; it is not comparable across deployments or across a change of `DIGEST_KEY`.
- **Adding a field to `AnnotationBase` invalidates every stored hash.** Don't add fields there for project-specific concerns; use `Code` (see [Project-specific labelling via `Code`](#project-specific-labelling-via-code)).

## API

Mounted at `/annotations/api/v1/`. The four annotation types each get the same CRUD shape under their own router, plus a `/codes/` router for `Code` operations and a `/content-types` helper. Full request/response detail in [api/v1/ninja.py](api/v1/ninja.py).

| Type | List | Create | Update | Delete | Caller's own |
|---|---|---|---|---|---|
| Annotation | `GET /annotations/` | `POST /annotations/` | `PATCH /annotations/{hash}` | `DELETE /annotations/{hash}` | `GET /annotations/mine` |
| Event | `GET /events/` | `POST /events/` | `PATCH /events/{hash}` | `DELETE /events/{hash}` | `GET /events/mine` |
| Interruption | `GET /interruptions/` | `POST /interruptions/` | `PATCH /interruptions/{hash}` | `DELETE /interruptions/{hash}` | `GET /interruptions/mine` |
| Label | `GET /labels/` | `POST /labels/` | `PATCH /labels/{hash}` | `DELETE /labels/{hash}` | `GET /labels/mine` |
| Code | (via parent's `codes` field) | inline, or `POST /codes/` | inline, or `PATCH /codes/{id}` | inline, or `DELETE /codes/{id}` | — |

List endpoints accept `target_content_type_id` + `target_object_id` (required) and optional `author_id` / `limit` / `cursor`. `/<type>/mine` lists the caller's own across all targets. Both answer `{"items": [...], "next_cursor": ...}`, newest first, `limit` rows a page (default 500, at most 1000): the next request sends `next_cursor` back as `cursor`, and null is the last page. The cursor is opaque, because a row's position is its creation time and primary key and a response serves neither; it is good for the caller and the listing it was issued for, one target's rows of one type or the caller's own, and anything else answers 400 ([epicurrents/cursors.py](../epicurrents/cursors.py)).

`target_object_id`, on a create or a listing, is the target's 32-character hash. A client names a recording by its hash, the `stored_name` prefix the recordings API resolves, because no recording response carries its primary key; a model with an `object_hash`, such as a dataset, is named by that and its primary key answers 404. Only a model with no hash is named by primary key, and it answers 404 to a caller who neither reads nor owns it, because a 403 on a sequential key would count its rows; a reader without the right to annotate gets 403 on a create. Rows store the target's primary key. A recording hidden from the caller — trashed, FAILED and not theirs, or a release-gated member they may not see — answers 404 like one that does not exist, as on the recordings API, and so does a media file that is itself such a member; the permission check's 403 would confirm to a hash holder that it exists.

`GET /content-types` returns the available `(app_label, model, id)` triples for use as `target_content_type_id`. Filterable by `app_label` / `model`.

A response names the row's target as `target_type` (`app_label.model`) and `target_hash`: a recording's hash, a media file's or DICOM study's `content_hash` (the identifier their own APIs take, 2c-11), any other model's `object_hash` where it has one, `null` otherwise. A request names its target the same way, and a recording, media file or DICOM study by that hash only: a recording's primary key answered 403 or 404 by whether it existed (2c-07). The `/mine` listings leave out a row whose target is trashed or a recording hidden from the caller, as the export does (rm-05). No response carries the target's primary key, or a parent's on a code, since a recording's key is its ingest order and the recording responses serve none; the listing across targets prefetches the target for it. `author_id` stays, as the platform rule on annotation responses says.

An event, interruption or label write takes its codes inline as `codes`, an object keyed by standard whose entries are `{value, meta}`. Each is validated against its vocabulary before anything is written, and the first refusal answers 422 naming the standard. On a create the codes are written with the row; on a patch a `codes` object replaces the row's set, `{}` clears it, an absent key leaves it and an explicit `null` is refused. This is how a client attaches codes: the `/codes/` endpoints name their parent by its primary key, which no response carries. A write the model's own validation refuses, such as a label without a name, answers 422 with the model's message per field.

`GET /vocabularies` lists the registered coding standards as `{standard, label, version, closed, confined}`, so a client renders an editor only for a standard the deployment validates. Any authenticated caller may read it; it writes an `annotations.vocabulary.list` row with the count.

`GET /recordings/{hash}/codes/` summarises the codes on a recording for the dataset browser's drawer: the distinct `(standard, value)` pairs across the events, interruptions and labels attached to the recording itself, by every author, grouped by standard as `{standard, label, count, codes: [{value, name, count}]}`. `label` is the registered vocabulary's and null for an unregistered standard, `name` is the vocabulary's `term_name` for the value, and `count` is the number of rows carrying it. It never returns `meta`. Under a de-identifying grant it names and counts only the codes the listings serve that caller, so a code [no vocabulary checked](#code--standardised-classification) is absent from it. The recording is named by its hash only, never its primary key; one the caller may not see answers 404 and one they hold no grant on 403, as the listings answer. It writes an `annotations.code.list` row against the recording with the counts.

`GET /recordings/{hash}/annotation-sets/` serves the raters' readings [`import_annotation_sets`](../library/README.md#annotation-sets) wrote onto a recording, for the viewer to show and hide one by one: `{set, name, events: [{timestamp, duration, codes}]}` per set, in the order of the set codes, with `codes` as value by standard and without the set's own. Only rows the system user wrote are read, and only sets a label declares: anyone who may annotate a recording can put a set's code on a row of their own, which would otherwise read as the rater's. It carries times and codes and no row's name, value or code `meta`, so the response is the same under every grant, and unlike the listings it also takes a `share_token`. Hidden recordings and missing grants answer as for the code summary, except that the recording's author needs no grant. It writes an `annotations.annotation_set.list` row against the recording with the counts.

`GET /export` downloads events and labels in bulk, `GET /export/types` lists the types this deployment can export, `GET /export/annotators` maps the exported annotator ids back to identities — see [bulk export](#bulk-export).

`GET /health` returns `{"status": "ok"}`.

## Bulk export

`GET /export` answers the question the per-target list endpoints cannot: "give me the rows across targets, attributable per annotator". It backs the **Export annotations** page in the SPA and serves the research / QA workflow where rater output has to leave the platform for pandas or R. Implementation in [export.py](export.py).

| Parameter | Meaning |
|---|---|
| `types` | Comma-separated: `events`, `labels`, and any type the active project registered as a row source. Defaults to every type the deployment offers; `GET /export/types` lists them as `{name, label}`, which is what the SPA form builds its checkboxes from. |
| `format` | `json` (default) or `csv`. |
| `recording` | Recording `content_hash`. Repeat the parameter for several. |
| `dataset_id` | Restrict to the recordings in one Dataset. For a caller exporting their own rows only, a dataset they cannot reach matches nothing, like a key in use by none. |
| `annotator_id` | Annotator user id. Repeat the parameter for several. Staff only. |
| `since` / `until` | Inclusive bounds on `created_at`. |
| `version_id` | Restrict to annotations bound to one signal version. |
| `withhold_text` | `true` withholds the text of every row the caller did not write, as a de-identifying grant would. See [the withholding mode](#bulk-export) below. |

**Access follows the staff tier.** A staff or superuser caller exports across all annotators; every other caller is restricted to their own rows. The restriction is applied to the queryset rather than checked afterwards, so no filter combination widens it, and a non-staff caller naming anyone but themselves in `annotator_id` gets a 403 plus a `permission.denied` security-log entry. Passing `recording` and `dataset_id` together intersects them.

### Export extensions

A project plugin extends the exported rows rather than overriding the endpoint, so the access tiers, target hiding, and de-identification above keep applying to project data unchanged. `annotations.export.register_export_extension(target_model_label, columns=..., resolver=...)`, called from the project's `AppConfig.ready()`, complements every row whose target is an instance of `target_model_label` (`"app_label.model"`, the same string the export emits as `target_type`) with the extension's columns.

The resolver is called once per export with `caller` and the distinct, access-filtered target instances, and returns `{str(pk): {column: value}}`; every row on a target inherits its values, and omitted targets or columns fall back to `None`. The caller is passed so a resolver can apply field-level gates of its own. CSV headers for `events` and `labels` always carry every registered column — empty for rows the extension does not cover — so the file shape depends on the deployment, not on which targets matched the filters, and the metadata header lists the active deployment's additions under `extension_columns`. Registered columns are additive and do not bump `format_version`; a column colliding with a base column or a row source's column raises at registration. `id`, `created_at` and `modified_at` are withheld even when declared, unless the registration names them in `include_withheld`. The shape is a project that annotates derived objects and wants their identifiers as export columns.

### Project row sources

A project whose rater output lives outside `Event` / `Label` registers that model as an export type of its own with `annotations.export.register_export_row_source(type_name, label=..., columns=..., get_queryset=..., serialise=...)` from its `AppConfig.ready()`. The type then appears in `?types=`, in the JSON payload, in the roster's per-type counts, and in the export form. The name is lower-case snake, because it travels through a comma-separated parameter and into the download's filename, and may not be `metadata`, the JSON key the export's header sits under.

This is the other half of the extension story, and the halves are not interchangeable: an export extension complements rows the export already found, while a row source contributes rows the annotations app cannot see at all. A deployment that keeps annotations elsewhere and registers neither gets a well-formed empty file, which reads as "nothing was annotated" rather than as "that table was never consulted".

The registration is declarative and the export keeps the enforcement. The export applies the annotator restriction through `author_field`, the `since` / `until` window through `created_field`, and the ordering, so a source cannot widen its own scope; rows with no author are left out. The serialiser's output is projected onto the declared `columns` — an undeclared key is dropped, a missing one becomes `null` — and `author_id` is read off the row's own foreign key, so a serialiser can neither misattribute a row nor ship a field the registration does not show. `columns` must contain `author_id` and may not reuse an export extension's column name, whichever of the two registers first. As for extensions, `id`, `created_at` and `modified_at` are withheld even when declared unless named in `include_withheld`, and an `include_withheld` entry that is not a declared withheld column raises.

A source whose rows refer to a recording names the foreign key in `recording_field`, and the export then holds those rows to the rules it applies to a core row's target. A row is left out when its recording is in the trash, when the FAILED-hidden rule or the release gate hides it from the caller, and, for a caller outside the cross-annotator tier, when they can no longer read it. The `recording` and `dataset_id` filters select the source's rows by that key and the rules still apply to what they select, so a filter cannot confirm that a hidden recording exists, and the header's `deidentification_versions` counts the recordings of the exported rows. A row whose key is null refers to no recording: no rule drops it and no target filter selects it. `get_queryset` receives no caller, so a source cannot apply the caller's rules itself, and a model with a foreign key to a recording always names it. `manage.py check` warns about a source that does not (`annotations.W001`), refuses a named field that is no such key (`annotations.E001`), and warns about further recording keys beside the named one (`annotations.W002`), which the export does not check. It sees direct keys only: a source that reaches a recording through another model gets none of these rules.

A source is omitted from an export narrowed by a filter it cannot answer: `recording` and `dataset_id` without a `recording_field`, `version_id` without a `version_field`. Omission is the safe direction: rows a filter could not be applied to would otherwise arrive looking as though they had passed it. A source's rows carry no `target_*` columns and export extensions do not apply to them.

Registered types are additive and do not bump `format_version`; a parser meets them as new keys in the metadata header's `counts`. The shape is a project whose raters label files that have no `Recording` row, leaving nothing for a `Label` to target.

### Annotator roster

`GET /export/annotators` lists every user who has authored an exportable row as `{id, username, name}` plus one count per export type, sorted by username. Registered row sources are counted alongside `events` and `labels`, so a project's raters appear even when they have authored no Event or Label. Staff only; non-staff callers get a 403 plus a `permission.denied` security-log entry. It is the in-platform counterpart of the export's `author_id` values: the Export annotations page renders it both as the annotator filter and as the mapping an exporter keeps for resolving ids in an exported file back to people. An erased account leaves the roster together with its annotations (the author FK cascades), so ids in previously exported files become permanently unresolvable — the erasure doing its job.

**JSON is the lossless format.** `Event.value`, `Label.value`, and `Code.meta` are `JSONField`s whose shape varies per annotation, so a fixed column set cannot hold them; the CSV path serialises each into one cell instead. CSV also carries one type per file — the types have different columns — so `format=csv` with several types is a 422 rather than a silently truncated file.

**CSV cells never start a formula.** Whoever can read a recording can name an event on it, and the export is opened by a superuser or a research coordinator, so a name like `=HYPERLINK(...)` would run in their spreadsheet. A text starting with `=`, `+`, `-` or `@` gets an apostrophe in front, also after a semicolon, tab or line break inside the text, where some spreadsheets start a new cell. The header lines repeat filter values from the request, so they are guarded too, after a comma as well; each stays on one line, and a double quote in it becomes a single one. Numbers are left alone. The file's header says so, and the JSON export carries the text as written.

Both formats open with a metadata header: the exporter's user id, when, which filters were applied, and the roster of annotator ids whose rows are present with a per-type count for each. In JSON it is a `metadata` object; in CSV it is a block of leading `#` comment lines, which a reader has to be told to skip (`pandas.read_csv(path, comment='#')`). `format_version` in the header is bumped when the field set changes in a way a downstream parser could trip over; version 2 replaced `author_username` with `author_id` and stripped names and usernames from the header, and version 3 added the labelling below and the `text_withheld` column.

### What the file is

**Every export is pseudonymised personal data of the recording subjects, and the header says so.** `data_classification` carries the fixed token `pseudonymised_personal_data`, so a recipient's tooling can refuse to treat the file as anonymous by checking one key; `deidentification_versions` carries the pass currently in force (`current`) and the distinct `RecordingMeta.deidentification_version` values found on the exported recordings (`exported_recordings`, where `0` is a recording processed before the record existed), so the file names the process that produced the recordings it describes, per [docs/anonymisation-compliance.md](../docs/anonymisation-compliance.md). No user-facing string may call the file anonymous; [test_export.py](tests/test_export.py) checks both formats for the word.

**The withholding mode narrows an export for a recipient under a de-identifying arrangement.** `withhold_text=true` applies the [annotation-text rule](#permission-model) to the export by choice rather than by grant: every core row the caller did not write leaves without `name`, `value`, code `meta` and unchecked codes and carries `text_withheld: true`; timing, hashes, author ids and checked codes stay, so attribution and agreement analysis still work on the file. "Text" here means what it means on every other surface of the rule: free-form content a person typed, string or JSON, as opposed to a value checked against a registered vocabulary, which is why a code survives under a [confined vocabulary](#code--standardised-classification) only, and its `meta` not at all. The caller's own rows and machine-produced findings keep their text, exactly as under a de-identifying grant, because the decision is `withheld_under_deidentification` in [redaction.py](redaction.py) and not a second one. Registered row sources are omitted in this mode, since a registration declares columns and not which of them hold text, and omission is the safe direction; export extension columns pass through unchanged, since they describe the target rather than the annotation, and a resolver whose columns carry free text gates it itself. The mode never widens the tier: a caller outside it still gets only their own rows. The header's `text_withheld` and the `annotations.export` audit row record that the mode was on.

### What the rows deliberately omit

`created_at` and `modified_at` are not exported. The de-identification rule in AGENTS.md requires annotation-type responses to omit them, and a bulk export is the last surface that should carry fields the narrower per-target endpoints withhold. Row order still encodes the sequence — the queryset sorts on `created_at` before serialising — so a consumer keeps the ordering without the absolute times. The export registries hold project columns to the same rule, withholding `id`, `created_at` and `modified_at` unless a registration names them in `include_withheld`. A deployment that genuinely needs timestamps for its analysis opts in there and adds an entry to [.review/exemptions/phi-exposure.md](../.review/exemptions/phi-exposure.md) with a justification, rather than adding the columns quietly.

No annotator identity is exported. Rows carry `author_id` and the metadata roster carries the same ids with counts; names and usernames resolve through the [annotator roster](#bulk-export) endpoint, inside the platform. `exported_by` is an id for the same reason — the audit trail, not the file, records the actor with full attribution.

Targets are identified by the most opaque public identifier the target model offers: `content_hash` for a Recording, `object_hash` for an annotation or a project-plugin model that publishes one, and the primary key only as a last resort for targets that publish neither. FAILED-hidden recordings are dropped, reusing `recording_hidden_from` from [recordings/lookup.py](../recordings/lookup.py) rather than restating the rule, and soft-deleted recordings are dropped alongside them so a trashed recording cannot return through an export. `Recording.original_name` never appears; `target_label` carries the grantee-visible display name instead.

### Audit trail

Every export writes an `annotations.export` Activity row recording the format, types, applied filters, returned counts, and `annotator_ids` — the user ids whose rows left the system. Every filter is either non-personal or an opaque user id, so the row carries no username or name: the audit trail is permanent, and the row targets no user, so `erase_subject` can never select it to scrub. A username written there would outlive the account it names. Roster reads write an `annotations.annotator.list` row with the annotator count only, for the same reason, and `GET /export/types` writes an `annotations.export.types` row with the type count.

**Exports carry no annotator identity; the roster endpoint does, and stays inside.** Anything written into an exported file leaves the platform's erasure reach the moment it is saved — an erasure request under GDPR Art. 17 covers the audit trail and the database, not copies an operator has already distributed. Identifying annotators by bare user id keeps rater attribution intact while keeping names and usernames behind authentication, where erasure still works. The file is still personal data of the recording subjects, as its header states (annotation text can carry anything a rater typed, and the timing alone links to the recording); govern it with the same retention policy as the recordings it describes, and treat any saved copy of the roster as personal data under that policy too.

## Permission model

Three different checks, applied at the right point in the lifecycle:

| Operation | Function | Required |
|---|---|---|
| List annotations for a target | `can_read_object(user, target)` | Read access to the **target** (e.g. the recording). |
| Create an annotation | `can_annotate_object(user, target)` | Target authorship, **or** read access to the **target** together with `can_annotate` or `can_write` on it. |
| Update an annotation | `can_modify_object(user, annotation)` | Authorship of the **annotation**. Read access to the target is not enough. |
| Delete an annotation | `can_modify_object(user, annotation)` | Same as update. |
| Create a `Code` | `can_modify_object(user, parent_annotation)` | Authorship of the **parent annotation**. |

**Exporting across annotators is a tier, and the deployment picks it.** `ANNOTATION_EXPORT_ALL_ANNOTATORS_REQUIRES_SUPERUSER` defaults to `True`, so a plain staff account exports only its own rows; set it to `False` where the staff tier is the research-coordinator tier. `can_export_all_annotators` in [export.py](export.py) is the single derivation, called by both the endpoint's own check and the queryset scoping. A caller outside the tier is restricted on the queryset, so no filter combination widens it.

**Reading a list resolves terms, not a boolean.** `_list_for_target` calls `get_read_access_result` and keeps the `ReadAccessTerms`, because a grant carrying `apply_middleware` de-identifies the recording's bytes and these rows hold the same text. [redaction.py](redaction.py) decides whose text the caller may read — their own always, machine-produced findings always, everyone else's not — and the three text-bearing serialisers take the answer as a required `withhold_text` argument. A withheld row keeps its hash, author id and timing, and carries `text_withheld: true`. `withheld_row_ids` refuses `terms=None`: an author or superuser passes stated raw terms, so a missing answer cannot read as raw. The rule is in AGENTS.md → *Annotation text follows `apply_middleware`*.

**An annotation on a hidden target is out of reach.** A target is hidden while it (a recording, media file or study) is in the trash, from everyone, and while it is a recording the recordings API answers 404 for to the caller: FAILED and not theirs, or a release-gated member they may not see. A media file that is itself such a member is hidden too; one that is only attached to a hidden recording is not. `_exclude_hidden_targets` is the rule. The listings and creates answer 404 through `_resolve_target_or_404`, the by-hash `PATCH` and `DELETE` through `_resolve_by_hash`, which leaves hidden rows out before it picks one, the code routes through `_require_codeable`, the `/mine` listings leave the row out in the query, and the export drops it, for its author too. Restoring or releasing the target brings it back.

**The code routes answer 403 only to a caller who may read the annotation's target.** A code and its parent are named by primary key, so everyone else gets the 404 of a key that names nothing.

The right to annotate is a flag of its own on the grant, `AccessRight.can_annotate`, so reading a shared recording does not by itself let anyone add to it, and adding to it does not take write access to the recording. On a dataset it reaches the member recordings, and on a recording the media and studies attached to it. A share link never carries it, since an annotation is attributed to an account. Update / delete is gated by authorship of the annotation, so the original annotator stays in control of their own work, also after the right on the target is withdrawn.

See [epicurrents/README.md](../epicurrents/README.md#permission-functions) for the full permission function table.

## `Code` — standardised classification

`Code` attaches a standardised classification code (ICD-10, SNOMED, LOINC, or any custom standard) to an `Event`, `Interruption`, or `Label`. Three fields:

| Field | Notes |
|---|---|
| `standard` | `CharField(64)`. Identifier for the coding system. External standards use their own registry identifier (`"hed"`, `"icd10"`, `"snomed"`, `"loinc"`) — the string *is* the meaningful public identifier there. Project-specific codes use `"epicurrents.<project>.<concept>"` (see below). |
| `value` | `TextField`. The code value within that system (e.g. `"G40.9"` for ICD-10 epilepsy, `"correct"` / `"incorrect"` for a project mark, a grouped HED string running several hundred characters). Not indexed, so width carries no index consequence. |
| `meta` | `JSONField(null=True, blank=True)`. Arbitrary structured data accompanying the code (e.g. `{"score": 8.5}`). The API schemas type it as the same JSON union the annotation `value` fields use, so objects round-trip; on PATCH, explicit `null` clears the field while an absent key leaves it unchanged. Keep flat; `meta` is not indexed and shouldn't be used as a hot-path filter target. |

Generic FK pair (`content_type`, `object_id`) targets the parent annotation. An annotation carries at most one code per standard ([`Code` uniqueness](#signals)), which is why the inline `codes` of a write is keyed by standard.

### Project-specific labelling via `Code`

Use `Code` rather than adding fields to `AnnotationBase` when a project needs to attach semantic labels or scores to annotations. `AnnotationBase` is abstract and its fields participate in `content_hash` — adding a field there requires migrations on all four concrete types and invalidates stored hashes.

**Naming convention:** `standard = "epicurrents.<project>.<concept>"`.

| Use | `standard` | `value` examples | `meta` |
|---|---|---|---|
| Instructor evaluation in a teaching project `course` | `"epicurrents.course.mark"` | `"correct"`, `"incorrect"`, `"reference"` | `{"score": 8.5}` |

**Wrap project-specific `Code` interaction in dedicated API endpoints** rather than exposing the `standard` string directly to callers. The endpoint validates allowed `value`s and handles `update_or_create` keyed on `(content_type, object_id, standard)` to prevent duplicate rows. Callers send the domain payload (`{mark: "correct", score: 8.5}`); the `standard` string is an implementation detail they never see.

### Vocabulary registry

[vocabularies.py](vocabularies.py) holds a registry mapping a `standard` identifier to a validator callable, registered from the owning `AppConfig.ready()`:

```python
from annotations.vocabularies import register_vocabulary

register_vocabulary("hed", label="HED", version="8.3.0", validator=my_validator, term_name=my_term_names)
```

The validator receives `(value, meta)` and raises `ValueError` naming the offending term; `create_code` and `update_code` translate that into a 422 before opening their transaction. Update validation runs against the combined prospective row state, so patching only `meta` is still checked against the row's `standard` and `value`. A callable rather than a term list, because vocabulary rules are not always membership — HED has value placeholders and group structure, ICD-10 has check characters. The optional `term_name` answers a value's display name, or `None`; ingest names a `Label` it writes from a footer code with it, and falls back to the code. The core vocabularies register one over their pinned terms.

Two flags describe what a value can carry, and the paths that serve or ingest codes read them:

- **`closed`**: every value is a term from an enumerated list. Ingest accepts a code a file declares only under a closed vocabulary, because a file is untrusted input and a code value is exempt from the annotation-text rule.
- **`confined`**: every part of a value comes from a domain the validator declares — a term, a canonical identifier from a closed set, or a number within a range declared for its placeholder, in a declared unit and precision — and a value is bounded in size. Typed text is never part of one. Closed implies confined. A writer can still choose a plausible number, so a confined vocabulary is fit for a gate taking codes a known person wrote, such as a project's reviewer set, and not for ingest.

**A de-identified reader is served checked codes only.** On a row whose text is withheld, `textless_code_value` in [redaction.py](redaction.py) keeps a code whose standard is registered as confined and whose value that vocabulary accepts at the time of reading, and serves it in its stored spelling. Any other code is left out of the listings, the code summary and the withholding export: its standard and value are whatever someone typed. This includes a code written before its standard was registered, and a `hed` code outside `HEDSCORE_ALLOWED_BRANCHES` or on a deployment without the plugin. **A project whose own codes must reach such readers registers a vocabulary for them with `closed=True` or `confined=True`.** Readers with a raw grant, a row's own author and superusers see every code.

`write_meta` returns the `meta` a server-side writer stamps on a code it creates, for a vocabulary whose validator pins its `meta`, such as a schema release. A client writing through the API sends its own.

`canonicalise` rewrites a value into the one spelling the standard stores, for a grammar that admits several spellings of one meaning. `validate_code` applies it before the validator and returns the result, and every writer stores that return rather than the value it was given: the code endpoints, the inline `codes` of an annotation write, a project's own gate and the footer codes ingest accepts from a container. The rules are the standard's: HED collapses whitespace, drops a tag repeated within its group and unwraps a group of one member, because each of those is a place a writer could put something other than the meaning, and a confined vocabulary is one with no such place; a closed list has nothing to rewrite and registers none. The hook raises `ValueError` for a value it cannot read, as the validator does.

Core registers no external vocabulary. Two of its own hold acquisition terms. `epicurrents.biosignal` is the shared set every biosignal event class in the viewer inherits, entirely acquisition-scoped (what was done, given and observed during a recording that the signal cannot recover: calibration, impedance check, trigger, medication, procedures, body position, level of consciousness, visible signs, noise and devices in the surroundings), and `epicurrents.eeg` is the EEG activation set (eyes closed and open, hyperventilation, photic stimulation per frequency, sensory stimuli) which delegates a value it does not know to the shared one. Both come from JSON files the viewer packages ship; [core_vocabularies.py](core_vocabularies.py) registers pinned copies under [vocabulary/](vocabulary/), and [tests/test_core_vocabularies.py](tests/test_core_vocabularies.py) fails when a copy drifts from its pinned version and digest or from the viewer's file. A term is added in the viewer first and copied here with the pin moved; the copy is never edited on its own. Ingest writes these terms too: the events a file arrives with are translated into them through mappers and tables, fail-closed, with the untranslated written as text-free placeholders ([recordings/README.md → Event translation](../recordings/README.md#event-translation)). Every category in a file carries a scope, and only `acquisition` categories are registered. Neither file carries findings: what a reader concludes from the signal, a cardiac or respiratory state a polygraphic channel displays included, is coded in HED-SCORE, registered as `hed` by the [hedscore plugin](../plugins/hedscore/README.md) where it is enabled, so ingest writes no finding and a vendor's finding marker becomes a placeholder. A code's `meta` is documented by the file (the keys a term expects) and validated by nothing. Design and term tables: [docs/engineering-notes/annotation-event-vocabulary.md](../docs/engineering-notes/annotation-event-vocabulary.md).

Core also registers `epicurrents.annotation_set` ([annotation_sets.py](annotation_sets.py)), which names whose reading an annotation belongs to where several raters' sets are stored under the system user: `rater-a` to `rater-z`, a position among a recording's raters and never a person. Its values are enumerated, but it is registered `confined` and not `closed`, so ingest refuses one an uploaded file declares. It is not a viewer vocabulary and has no pinned file. The label and events of a set carry it, and [import_annotation_sets](../library/README.md#annotation-sets) writes them.

The mechanism itself is proven by a vocabulary registered inside the test suite ([tests/test_code_vocabulary.py](tests/test_code_vocabulary.py)). Two enforcement modes:

- Default: an unregistered `standard` is accepted unvalidated — existing rows and project-local codes keep working. Another spelling of a registered one (`HED`, `hed `) is refused, since it would pass unchecked beside it.
- `ANNOTATION_CODE_STRICT_VOCABULARY = True` (a project-settings decision, not `common`): an unregistered `standard` is rejected with 422.

Enforcement is at the API layer, not in `Code.save()`, and that is a choice: the untrusted writer is a user reaching the API, while ingest, management commands, and fixtures are the platform's own code. The control supports the claim "users cannot write non-conforming codes through the API" — not "this deployment's database contains only validated terms", which would need model-level enforcement. The reasoning lives in the module docstring of [vocabularies.py](vocabularies.py).

### Code mutations and `content_hash`

Adding, updating, or removing a `Code` fires `update_parent_hash_on_code_change` in [signals.py](signals.py), which calls `recompute_content_hash` on the parent annotation. This is intentional — a marked annotation is semantically different from an unmarked one and the audit trail should record the change.

If a project ever uses `Code` for labels that should *not* affect the parent's `content_hash` (rare and discouraged), the workaround is `Type.objects.filter(pk=...).update(content_hash=...)` after the Code is created to restore the previous hash. Don't do this casually — it breaks the "content_hash uniquely identifies semantic content" guarantee.

## Signals

[signals.py](signals.py) wires one `post_*` handler.

### `update_parent_hash_on_code_change`

`post_save` and `post_delete` on `Code` recompute the parent annotation's `content_hash`. Uses `Type.objects.filter(pk=...).update(...)` to avoid re-triggering the parent's own `pre_save` / `post_save` signals (which would loop).

**Audit-trail gap.** Because `recompute_content_hash` uses `.update()` instead of `.save()`, the activity-audit signals don't fire — so the resulting `content_hash` change on the parent annotation produces no `ObjectChangeLog` row. The triggering `Code` mutation IS logged (it's a normal save/delete), so the chain of events can still be reconstructed by reading the Code audit entry. But a reader querying "what happened to this Event/Interruption/Label row?" by `content_type` will not see the hash-change events.

This is the same class of gap as bulk DML on tracked models — covered by the "Activity — close the bulk-operations audit-trail gap" entry in [ROADMAP.md](../ROADMAP.md). The fix isn't applied at this site directly because it would couple `annotations` to `activity`; the broader fix (queryset extension or opt-in `AUDITED_MODELS` tracking) will catch this case without per-site changes.

### `Code` uniqueness

`Code` declares a `UniqueConstraint` on `(content_type, object_id, standard)`, enforcing the contract that the canonical write idiom `update_or_create(content_type=..., object_id=..., standard=..., defaults={...})` relies on. Without the constraint, two concurrent requests setting the same `standard` on the same target could both decide to INSERT and leave duplicate rows; with it, the second hits a constraint violation and the application can retry with the row that won. `POST /codes/`, and a `PATCH /codes/{id}` that changes the `standard`, answer 409 for a standard the annotation already carries, and 422 for one that is empty or longer than the column's 64 characters.

### Orphan-on-delete handling

Annotation rows do not orphan when their target is deleted: every annotatable target model (`Recording`, `Collection`, `Dataset`, `MediaFile`, the dicom plugin's `DicomStudy`) declares reverse `GenericRelation` fields for `Annotation`, `Event`, `Interruption`, and `Label`, so Django's `Collector` cascades through them in the same transaction as the target delete. This is the canonical pattern documented as a cross-cutting rule in [Cross-cutting rules → GenericFK target cascade pattern](../docs/agent-rules/cross-cutting-rules.md#genericfk-target-cascade-pattern). Project-plugin models that want to be annotatable must declare the same fields. Soft-delete (setting `deleted_at`) does not trigger the cascade — only an actual row removal does.

`MediaFile` and `DicomStudy` declared no annotation relations before 0.4.0, so a purge or an account erasure left the annotations on them behind. `python manage.py purge_orphaned_annotations` counts those rows and `--delete` removes them one at a time, audited as `annotations.orphans.purge`. It removes only annotations on models that declare the relations, so rows a project keeps on purpose for a model it regenerates are never touched. The API accepts any model its caller may annotate, so an author can also annotate an object whose model declares none, such as their own tag; annotations left on a deleted object of such a model are counted on lines of their own and stay.

The previous `cascade_delete_annotations_for_target_object` `post_delete` signal handler was removed in favour of this approach. The two differ in three ways: the cascade fires `pre_delete` for each row (audit trail captures), the cleanup runs in the same transaction as the parent delete (no race window), and the design is uniform with how every other reference-row type (`AccessRight`, `CollectionItem`, …) is handled.

## Server-generated annotations

[recordings/tasks.py](../recordings/tasks.py) writes annotations during recording ingest, attributed to the system user (`get_system_user()` in [epicurrents/system_user.py](../epicurrents/system_user.py)). The system user is permanently inactive (`is_active=False`) so it can't authenticate.

| Source | Type | `name` | `object_hash` suffix |
|---|---|---|---|
| EDF+ TAL text events parsed from header | `Annotation` | `"Original annotations"` | `"original-annotations"` |
| EDF+ data record gaps | `Interruption` (one per gap) | — | `"interruption:<data_pos>"` |
| Converter sidecar (`.e` → EDF today; generic across future converters) | `Annotation` | `"Source events"` | `"source-events"` |
| Each embedded text event and each sidecar item, through the [event translation](../recordings/README.md#event-translation) | `Event`, with a `Code` where the event translated | The term's name, or `"Source annotation"` / `"Source event"` for an untranslated one | `"original-annotation:<index>"` / `"source-event:<index>"` |

`import_annotation_sets` writes labels and events under the system user too, with the suffixes `"annotation-set:<set>"` and `"annotation-set:<set>:<index>"` ([library/README.md](../library/README.md#annotation-sets)).

All of them use `annotation_hash(recording, suffix)` from [recordings/event_translation.py](../recordings/event_translation.py), keyed on the recording's `stored_name`. See [recordings/README.md](../recordings/README.md) for the ingest pipeline that produces them.

## Settings consumed

| Setting | Default | Effect |
|---|---|---|
| `ANNOTATION_CODE_STRICT_VOCABULARY` | `False` | When `True`, `Code` API writes with an unregistered `standard` are rejected with 422 — see [Vocabulary registry](#code--standardised-classification). A project-settings decision, not `common`. |
| `ANNOTATION_EXPORT_ALL_ANNOTATORS_REQUIRES_SUPERUSER` | `True` | Reserves cross-annotator export, and the annotator roster with it, for superusers. Set to `False` where the staff tier is the deployment's research-coordinator tier. Declared in [common.py](../epicurrents/settings/common.py), so an operator sets it in `.env` — unlike the vocabulary switch above. |

## Project plugin extension points

| Hook | How |
|---|---|
| Attach project-specific labels/scores to annotations | Use `Code` with `standard = "epicurrents.<project>.<concept>"`. Wrap the interaction in a project API endpoint that hides the `standard` string. |
| Register a coding-standard vocabulary | `register_vocabulary(standard, label=..., validator=..., version=..., term_name=..., closed=..., confined=..., write_meta=...)` from [vocabularies.py](vocabularies.py) in the owning `AppConfig.ready()`. |
| Write an annotation's codes from a project endpoint | `replace_codes(parent, {standard: (value, meta)})` from [codes.py](codes.py), inside the write's transaction, after the endpoint has decided which codes it accepts; it validates nothing. The core API's inline `codes` go through it, so the rows and their audit trail are the same on either path. |
| Annotate project models | Project models can be annotation targets without any registration — the generic FK accepts any `(content_type, object_id)` pair. Just pass the model's content type ID to the create endpoint. |
| Make a project model annotatable through the viewer UI | Frontend concern — see the viewer's `DatabaseAPIConnector` setup. |

## Tests

```bash
pytest annotations/tests/
```

## Gotchas

- **`object_hash` is caller-supplied, not generated.** The platform validates the format (32 alphanumeric chars) but doesn't generate it for you. Tests that create multiple annotations on the same target must use distinct hash values, or the unique constraint fires.
- **Re-uploading a recording produces fresh annotation hashes.** `annotation_hash` is keyed on the recording's random `stored_name`, and re-upload creates a new Recording row with a new stored name. The annotations from the previous upload remain attached to the previous row. This is the intended behaviour (file identity is per-row, not per-content), but worth knowing if you're chasing "why are there two sets of annotations on what looks like the same file".
- **`AnnotationBase` is abstract — don't add fields there.** Every field on `AnnotationBase` participates in `content_hash` via subclass `_hash_fields()`, and adding a field requires a migration on all four concrete tables plus invalidates every stored hash. Use `Code` for project-specific labelling instead. The full rationale is in [Project-specific labelling via `Code`](#project-specific-labelling-via-code).
- **`list_annotations` requires the recording author to have an explicit `AccessRight`.** `can_read_object` doesn't auto-grant on authorship for the read-list path — it goes through the standard `AccessRight` lookup. In tests, this means `baker.make(Recording, author=user)` is not enough on its own; create an `AccessRight` row for the author too if the test exercises a list endpoint. (Tests that target a single annotation directly aren't affected.)
- **`Annotation` is the only type without `Code` support.** If a project needs to attach a code to a bundle-style annotation, the workaround is to use one `Event` (with `timestamp=0` if positional context doesn't matter) as the code carrier.
- **All API endpoints declare `auth=None`** in their decorators. Authentication is handled inline by `_require_auth(request)`. Don't change this without checking every endpoint.
