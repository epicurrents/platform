# recordings

EDF/BDF file upload, processing, storage, and delivery. Owns the ingest pipeline (and the registry that lets projects override it), the format-converter registry that lets non-EDF inputs be converted at ingest, the soft-delete / purge lifecycle, and the bulk-import management command.

## Lifecycle of a recording

```
upload (POST /upload)
    │
    ▼
staging directory                  ← RECORDINGS_STAGING_PATH
    │  Recording row created with status=PENDING
    │  process_recording dispatched via transaction.on_commit
    ▼
process_recording Celery task
    │  opens with_system_activity("recordings.process", interface=CELERY)
    │  if RECORDINGS_PRESERVE_MODE == "all": copy staging file
    │    to RECORDINGS_ORIGINALS_PATH (host-controlled volume)
    │  move to RECORDINGS_UPLOAD_PATH
    │  if extension has a converter: run it, replace stored file
    │    (a file neither EDF nor converted fails here)
    │  if the file is the viewer's container (EDF EC: marker):
    │    detach the JSON footer, keep the EDF alone
    │  parse EDF/BDF header; refuse a length that disagrees with it
    │    or a signal carrying TALs under another label
    │  strip annotation TALs (default), read the flag back from the bytes
    │  de-identify channel block: canonical labels, blank
    │    transducers, reconstructed prefiltering (source_* kept)
    │  reorder channels into canonical homologous-pair order
    │    (source_index records the original position)
    │  file times → epoch 0, after the last write
    │  write RecordingMeta + SignalInfo rows, stamped with the pass
    │    version and the annotation-text flag
    │  write Interruption rows, one Event per embedded text event
    │    (translated to the platform vocabulary, else a text-free
    │    placeholder) and the "Original annotations" raw record;
    │    a detached footer's coded events and interruptions the same way,
    │    and a Label per footer label declaring an accepted code
    │  on processing failure: populate Recording.processing_error
    │    and (if mode in {"failed", "all"}) preserve the original
    │  audit: final transition row carries a SignalInfo digest and the
    │    de-identification record in extra_payload
    │  ingested_at stamped; the lifecycle plans post-ingest work
    │  push notification to author when nothing is left to run
    ▼
FAILED (hidden from grantees; see FAILED-hidden rule), or the status
the post-ingest work implies (see Post-ingest lifecycle):
    PROCESSING ── reconstruction stages build the default version
    AVAILABLE  ── openable; derive jobs read the default version
    READY      ── everything settled; push notification to author
    │
    ▼
serve (GET /{hash}/file, from AVAILABLE on)
    │  raw bytes for author / superuser
    │  middleware-piped for AccessRight grantees with apply_middleware=True
    ▼
soft-delete (DELETE /{hash})
    │  Recording.deleted_at set; row hidden from default queries
    ▼
purge_deleted_recordings Celery task
    │  hard-deletes rows past RECORDINGS_TRASH_RETENTION_DAYS (default 30),
    │    with the recording's versions in the artifact cache
    │  also reaps PENDING / PROCESSING rows whose ingest never finished
```

## Post-ingest lifecycle

Ingest ends with a final stored file; what runs after it is planned by [lifecycle.py](lifecycle.py), and the status follows from that work rather than being set by whoever finishes a step ([recording-lifecycle-design.md](recording-lifecycle-design.md)):

| Status | Meaning | Openable |
|---|---|---|
| `pending` | Queued for ingest. | no |
| `processing` | Ingest running, or — with `ingested_at` set — reconstruction stages building the default version. | no |
| `available` | The default version is final; derive jobs still read it. | yes |
| `ready` | Everything has settled, including failed and skipped work. | yes |
| `failed` | Ingest left no usable file. A failed stage or job never sets this. | author download only |

`recordings` owns the status and knows nothing about stages or jobs. The work is tracked by *lifecycle providers*, registered with `register_lifecycle_provider` from an `AppConfig.ready()`; `compute` registers the only one in core, which runs reconstruction stages and derive jobs ([compute/README.md → Recording lifecycle](../compute/README.md#recording-lifecycle)). A provider plans its rows inside the ingest's final transaction (`plan`), says which phases it still has work in (`outstanding`), dispatches on commit (`start`), and names the files it keeps for the recording (`derived_files`), which `unlink_recording_file` removes with the recording's own on every deletion path. `settle` re-derives and persists the status after each step, so it can move backwards: a rerun takes a `ready` recording back to `processing`. A deployment with no provider, or none with work for a recording, takes it straight to `ready` at the end of ingest.

`processing` covers both a running ingest and a finished one whose stages are still to settle, so the orphan reaper reads `ingested_at` to reap only the first ([soft delete and purge](#soft-delete-and-purge)).

## Jobs and versions

A recording's post-ingest work and the versions it builds are read through the routes below, on the recording's own access terms — the read check, the FAILED-hidden rule and the serve pipeline all apply. The data comes from the lifecycle providers' optional calls (`jobs`, `update_jobs`, `versions`, `version_file`).

- **`GET /{hash}/jobs`** — the stages in run order and the derive jobs reading the current default version, with `done` / `failed` / `skipped` / `total` counts for a progress badge. The author and superusers see everything; every other reader gets states and counts only — no `error` (it can quote a path), no `started_at` / `finished_at` (a stage starts minutes after the upload, which `created_at` is truncated to hide), and no `version_id` where the stored digest is withheld from them.
- **`PATCH /{hash}/jobs`** — write access. `{"stages": [{"name", "enabled"}], "order": [...]}`; a changed plan reruns from the source, and an unchanged one reruns a recording with a failed stage. 409 for an order that runs a stage before one it `requires`, or while a stage runs.
- **`GET /{hash}/versions`** — the listing of [version-fetch-contract.md](version-fetch-contract.md) §2.1: `source`, every built version with its manifest, per-channel `modified_by` and, on a channel a stage kept as it read it, `variant_of`, the planned default while it is `building`, after its build `failed`, or while `unbuilt`, and `default_version`.
- **`GET /{hash}/variants`** — `{"variants": {"MISC_1": "Fp1"}}`: the [kept variants](../compute/README.md#recording-lifecycle) of the version `/file?version=default` serves, each kept channel's name and the channel it is a variant of. It is what the viewer needs to draw a kept channel with its channel, and it carries no version id, so every reader of the recording is served it, those `/versions` refuses included. Both names are the ones the caller's file carries: under middleware they are read through `_build_serve_pipeline`, which matters for a linked recording, whose labels the header pass works out on the way out. Empty for a recording with no versions, a default version that keeps nothing, or one not built.
- **`GET /{hash}/versions/{version_id}/signal`** — §2.2: `channels`, `start_sec`, `duration_sec` on the record grid; per-channel float32 at native rates, framed as §3 describes. The window is decoded before the response starts, so a refusal is still a status code, and is then sent channel by channel, each freed once sent: a request at the limit of 32 M samples holds about 128 MiB. 202 while building, 409 when the build failed. Only signal channels are ever decoded. A de-identifying reader's channels are decoded as the wire pass serves them (`read_window(deidentify=True)`): a channel whose label reads as annotations is not offered, a record in which a channel's bytes are a TAL is decoded as zero, and the unit is canonical, which covers a file a pass before version 11 stored with TALs in a signal.
- **`GET /{hash}/file?version=<id|default>`** — a version as a whole EDF, through the same serve pipeline as the stored file. The viewer opens `default`, which is the stored file for a recording with no stages. The content pin covers the stored file only and is refused beside a version.

Two deliberate departures from the contract draft. The routes are here rather than in `compute`, so that no second copy of the access rules exists to drift. And the signal response is not marked `public, immutable`: the platform keeps every PHI-bearing response out of shared caches ([Cross-cutting rules → PHI no-store caching](../docs/agent-rules/cross-cutting-rules.md#phi-no-store-caching)). Two kinds of reader get 403 from the listing and the signal route, and open the default version through `/file?version=default` instead, which names no id. One reads a linked recording under a de-identifying grant: its stored labels are the operator's, which only `/file`'s serve pipeline rewrites. The other is denied the recording's `stored_hash` by the rules every recording response applies — a linked recording, a gated member they do not manage, a text-preserving recording under middleware: a version id hashes a manifest that names the stored digest, so the ids would hand back what the rules withhold.

A linked recording gets no reconstruction stages, only derive jobs against its source: its file was never de-identified by the platform, and a version built from it would be a new platform-held copy.

## Models

### `Recording`

The canonical file row. Fields:

| Field | Notes |
|---|---|
| `author` | FK to user; cascades on delete. Never named in a recording response: `RecordingOut.is_author` says whether the caller is the author, and is false for a superuser who is not. |
| `original_name` | Filename as uploaded. Visible only to the author and superusers — grantees, share-token holders, and federated peers see `null` in API responses. Can carry PHI (`MRN_12345_routine.edf` and similar) so all grantee-facing surfaces use `display_name` instead. **Not user-mutable** (PATCH does not accept it), but is rewritten by the ingest pipeline when a converter runs — for example a vendor-format upload becomes `<stem>.edf` after its converter so the filename matches the stored format. |
| `display_name` | Nullable. Grantee-visible label. Defaults to the `stored_name` hash prefix (first 8 chars, uppercase) when unset. Editable via PATCH; set to `""` to clear. The collection bulk-rename endpoint writes this field. |
| `stored_name` | Unique name under `RECORDINGS_UPLOAD_PATH`. Format: 32 hex chars + extension. Never derived from user input. **Immutable** across the recording's lifetime (the file is rewritten in place during de-identification, but the name is not). |
| `file_extension` | Lowercased with leading dot. Updated by the converter when format is changed. |
| `file_size`, `file_hash` | `file_hash` is the SHA-256 of the bytes as uploaded, before de-identification, recomputed after conversion. Never serialised, to anyone: it is a bit-exact link to the original held by whoever acquired the recording, and an endpoint answering whether a hash exists is a membership oracle for anyone holding a copy. Internal uses only (the preservation manifest, `content_hash`, a project's withdrawal command). |
| `stored_hash` | SHA-256 of the file as stored, taken at the end of ingest after the last in-place rewrite and re-derived by `refresh_signal_metadata` whenever the platform rewrites the file. The one digest the API serves; a hash of already-de-identified bytes links to nothing outside the platform. Served empty to everyone but the author and superusers for a [linked recording](#linked-recordings), whose file is never rewritten and whose digest is therefore the source file's. Served empty to a reader of a release-gated dataset's member who does not manage it ([library/README.md → Release gating](../library/README.md#release-gating)), and to a reader whose grant carries `apply_middleware` when the stored file keeps its annotation text (`annotation_text_preserved`): that reader receives the file with the text stripped, so the digest covers bytes they never receive and would let them confirm a guessed annotation offline. Empty until processing completes and for FAILED recordings; `backfill_stored_hash` stamps recordings processed before the field existed. |
| `content_hash` | HMAC-SHA256 under `DIGEST_KEY` over `file_hash` and the serialised row (`recording_content_digest` in [tasks.py](tasks.py)); keyed because it is served to every reader and a plain digest of `file_hash` would be the membership test withholding `file_hash` prevents (2b-14). Recordings ingested before keep the value they were given, since snapshot manifests and exports name it. A content fingerprint, not the URL identifier: the public `hash` in `/recordings/api/v1/{hash}` is the 32-hex-char prefix of `stored_name`, which is random, stable for the row's lifetime, and what the by-hash resolvers match on. `content_hash` can change when the platform rewrites the file (de-identification). |
| `status` | `pending` → `processing` → `available` → `ready`, or `failed`; see [post-ingest lifecycle](#post-ingest-lifecycle). FAILED recordings are visible only to the author and superusers — every grantee surface filters them out (see [FAILED-hidden rule](#failed-hidden-rule)). |
| `ingested_at` | When ingest finished, or `null` while it runs. Tells a `processing` recording whose ingest finished (reconstruction running) from one whose ingest never did, which only the second the orphan reaper may take. |
| `processing_error` | Populated when ingest fails so the FAILED state carries enough information for the author to act. Capped at 4 KB. Same visibility rule as `original_name` — author + superuser only. |
| `modality` | Declared by the author, see [Modality](#modality). An upload that declares nothing is `eeg` regardless of header content; `import_recordings` without `--modality` votes on the channel types. |
| `power_line_frequency` | Nullable. Operator-set mains frequency in Hz (50 EU / 60 US) for the recording's environment; `null` = inherit the deployment `EEG_MAINS_HZ` default. Lives here (not on `RecordingMeta`) so it survives reprocessing. Not personal data. Batch-set via `POST /set-mains`; resolved for detectors/BIDS by the mains resolver in the compute app (precedence: explicit request value → this field → `EEG_MAINS_HZ`). The header-parsed `SignalInfo.notch` is advisory evidence only, not this value. |
| `public_source` | The DOI or URL of the published dataset the data was taken from; empty for data acquired here. Set on upload (`public_source`), by PATCH or by `import_recordings --public-source`, and validated for shape only by `normalise_public_source` in [public_source.py](public_source.py): a DOI is stored bare and lower-cased, a URL as given, anything else (a citation, say) is refused, and so is a URL carrying a login, a query string or a fragment, the parts where a patient or site reference hides, because a locator is what makes "public" checkable and a citation is one more channel for a site name. The author's assertion, never the platform's finding. Served to every reader, since it names a public dataset rather than a person; every write returns `name_warnings` rows for it, as for `display_name`. Lives here (not on `RecordingMeta`) so it survives reprocessing. `deidentification_report` repeats it per recording and `grant_assessments` counts it per grant. |
| `storage` | `managed` (the default) or `linked`. A managed file is the platform's own copy under `RECORDINGS_UPLOAD_PATH`; a linked one is the operator's file in place under a linked root, never written by the platform. See [linked recordings](#linked-recordings). |
| `linked_at` | When a linked file was registered; `null` for a managed one. A linked file modified after it is refused to every reader. |
| `deleted_at` | Soft-delete timestamp. `null` for active recordings. |
| `events`, `interruptions`, `labels`, `annotations` | `GenericRelation` reverse accessors for annotation rows that target this recording. |
| `access_rights`, `collection_memberships`, `dataset_memberships`, `tagged_items` | `GenericRelation` reverse accessors for `AccessRight`, `CollectionItem`, `DatasetItem`, and `TaggedItem` rows. These plus the four annotation accessors above make Django's `Collector` cascade-delete every row that targets the recording when the recording itself is hard-deleted. Soft-delete (setting `deleted_at`) does not trigger the cascade. See [Cross-cutting rules → GenericFK target cascade pattern](../docs/agent-rules/cross-cutting-rules.md#genericfk-target-cascade-pattern) for the project-wide rule. |

### `RecordingMeta` and `SignalInfo`

Format-level and per-channel metadata extracted from the EDF/BDF header at processing time.

`RecordingMeta` is one-to-one with the recording but stored via generic FK (`content_type` + `object_id`) so the meta system can extend to other content types later. Carries `format`, `duration`, `data_record_count`, `data_record_duration`, `signal_count`, `discontinuous`, and `recording_date` — which is always nulled by de-identification at ingest — plus the montage-shape assessment: `channel_layout` (`referential` / `bipolar` / `mixed` / `unknown`, computed by `assess_channel_layout` in [processors/channel_labels.py](processors/channel_labels.py) from the resolved EEG canonicals) and `unresolved_channel_count` (non-annotation channels the canonicaliser could not resolve; `0` means fully normalised). Consumers that assume a referential montage (remontaging, trend computation, epoch generation) gate on `channel_layout` instead of discovering the shape at failure time; a shape-incompatible recording is never FAILED — it parses, views, and serves fine. Both values are content-free, served to every reader, and re-derived by `refresh_signal_metadata`. `channel_order_version` records which canonical channel-order spec (`CHANNEL_ORDER_VERSION` in [processors/channel_labels.py](processors/channel_labels.py)) the stored file was written under — `0` means unordered; it is stamped at ingest and never re-derived, since a refresh cannot know which spec wrote the bytes. `deidentification_version` and `annotation_text_preserved` are stamped the same way: the first names the version of the header and channel-block pass (`DEIDENTIFICATION_VERSION` in [processors/edf.py](processors/edf.py)) that wrote the file, `0` being a file processed before the record existed, and the second says whether the stored file keeps its annotation text, read back from the written bytes since pass version 11 (before it, the strip setting, which a file the strip did not reach contradicted). Neither is re-derived by a refresh, both are content-free and served to every reader, and with the READY audit row's payload they are the per-recording process record described under [De-identification](#de-identification). Detection keys on the parsed structure, never raw label strings: platform-written `<label>_orig` derived copies (the signal-repair convention, registered as `DERIVED_COPY_SUFFIX` in [processors/channel_labels.py](processors/channel_labels.py)) classify as `misc` with a suffixed canonical, so a re-uploaded platform-processed file cannot read as a duplicate-electrode export — nor lose its `_orig` pairing to the `MISC_<n>` fallback at ingest.

When `discontinuous` is true, the detail response embeds each interruption's timing (`start`, `duration` in data-position seconds) alongside its `object_hash`, not just the reference. This lets the viewer seed a complete, trusted gap table from the metadata alone: the viewer needs the full interruption table to allow random access on a discontinuous recording, and without the embedded timing it would fall back to discovering gaps by decoding and clamp navigation to the decoded span. The starts share the data-position time base the interruption rows store, so they map to the viewer's cache timeline without conversion.

`SignalInfo` is one row per channel, ordered by `index`. Stores the full EDF channel descriptor (`label`, `canonical_label`, `signal_type`, `physical_unit`, `transducer_type`, `prefiltering`, physical/digital min/max, `units_per_bit`, `digital_offset`, `sample_count`, `sampling_rate`, parsed `highpass` / `lowpass` / `notch`, `is_annotation_channel`) plus the author-private `source_label` / `source_transducer_type` / `source_prefiltering` / `source_physical_unit` originals described below. Used by federation to compute download sizes without re-parsing the file — see [federation/middleware.py](../federation/middleware.py).

**Channel-block de-identification.** `deidentify_signal_infos` in [processors/edf.py](processors/edf.py) runs inside `process_edf_file`, so the stored file's channel labels, transducer fields, and prefiltering strings never carry acquisition-site conventions (the site-fingerprint threat model is in [docs/engineering-notes/channel-deidentification-plan.md](../docs/engineering-notes/channel-deidentification-plan.md)). Labels become the canonical name, or `MISC_<n>` when the resolver returns none — fail-closed, because unresolvable vendor labels are the strongest site fingerprint; annotation channels keep their spec-mandated label. `MISC_<n>` is numbered in the order the channels are stored in, not the source order, which the numbering would otherwise partly give away. The stored header reads back as itself: `DeidentifyEDFHeader` re-runs this pass over the stored file on every de-identified download, so a label that did not resolve to itself would be renamed on the wire and disagree with the `SignalInfo` rows. The underscore in `MISC_<n>` is load-bearing: the earlier `MISC<n>` form embedded electrode tokens (`MISC3` contains `C3`), which substring-matching consumers — the viewer's setup matcher among them — resurrected as false EEG channels. Trailing prime marks and the `+` of an amplifier's positive input are normalised away (`EEG C3'` → `C3`, `Fp1+` → `Fp1`): a primed montage never coexists with its unprimed originals — the primes are the montage — so stripping loses nothing within a recording, keeps the channels usable by every canonical-name consumer, and removes the prime convention's own site fingerprint; the primed original survives in `source_label`. When reference stripping would collide two channels on one canonical (`Fp1-A1` + `Fp1-A2` → `Fp1`), the colliding EEG channels keep their reference (`canonicalise_label_keep_reference`), and any residual duplicate demotes to `MISC_<n>` — the written header never carries duplicate EEG labels. Transducers are blanked; prefiltering is reconstructed from the parsed filter values in the spec-suggested format. The originals are captured to `source_*` before the rewrite: they are **author-private** (serialized as `null` to everyone else, exactly like `original_name`) and are the one part of a row `refresh_signal_metadata` cannot re-derive, so the refresh carries them over by channel index.

**Canonical channel order.** `reorder_edf_channels` runs as the final ingest pass, permuting each data record so channels appear in a fixed order: EEG in the homologous-pair sequence (`CANONICAL_EEG_ORDER` in [processors/channel_labels.py](processors/channel_labels.py) — pairs adjacent, so per-channel strided reads over left/right pairs touch adjacent blocks), then stereo-EEG contacts by shaft and then by contact number (`contact_order_rank`, so `LA2` precedes `LA10` and a bare contact its derivations), then EOG, EMG, EKG, then aux/unresolved channels in original relative order, annotation channels last. Every `MISC_<n>` channel sorts with the unresolved group whatever its parsed type, so a demoted EEG duplicate does not sort among the EEG at ingest and elsewhere once read back. The acquisition-template order is itself a site fingerprint, which is the primary reason for the pass; the pair-adjacency read locality is a free rider. Sample bytes move verbatim (bit-exact, 3-byte samples for BDF), the transform streams record-by-record with bounded memory, and a short record read raises rather than permuting a truncated tail. Each channel's original file position lands in `SignalInfo.source_index` (author-private, carried over by refresh like the other `source_*` fields); `RecordingMeta.channel_order_version` names the spec the file follows.

`canonical_label` is a conservative canonical channel name derived from the raw `label` at ingest by [`processors/channel_labels.py`](processors/channel_labels.py). EEG electrodes use the 10-10 standard (`EEG T3-Ref` → `T7`; referential montages lose their reference suffix, genuine bipolar pairs become `A-B`); EOG → `LOC` / `ROC` / `EOG` (`E1`/`E2` taken as left/right per AASM; the primary of a derivation like `E1-M2` decides the side); EMG → `EMG/<site>` (`Chin`, `LegL`, `LegR`, `ArmL`, `ArmR`; derivations like `Chin1-Chin2` collapse to the site) or a kept `EMGn`; EKG → a lead name, a kept `ECGn`, the number at most two digits in either (a longer one is unresolved, since a label field holding more digits holds something else), `ECGL` / `ECGR` for the chest sides (kept apart so a consumer can derive the bipolar trace, which carries no EEG reference; a pair stored as one bipolar derivation, `ECG L-ECG R`, is `ECG`), or `ECG`. A bare lead name (`II`, `V1`) is cardiac, because it is the form a lead is stored under. The generic input prefixes `POL` and `ECG`/`EKG` followed by a further token (Nihon Kohden's `POL T9`, BrainQuick's `ECG EOG+` and `ECG emg1+`) name an input rather than a modality: the rest of the label is classified on its own, and an unknown rest fails closed rather than taking the prefix word's type. A reference may follow whitespace when it is a reference word (`EEG Fp1 Ref`). Auxiliary channels are named by [channel rules](#channel-rules). Matching is conservative — anything not well-known (individual muscle names, a lone ambiguous `LAT`) stays `''`; the channel is then written as `MISC_<n>` by the de-identification pass, with the raw name surviving in the author-private `source_label`. The same resolver (`classify_channel`) also **refines `signal_type`**: a bare `Fp1` / `C3` with no `EEG` marker is typed `eeg`, since a recognised electrode is definitionally EEG. `canonical_label` is recomputed on every reprocess from the stored `label`, so it cannot drift; it exists so `to_bids`, the spike detectors, the YASA remontage, and the forward model share one name instead of each re-implementing affix-stripping. Old→new EEG mapping covers only the unambiguous position renames (T3/T4/T5/T6 → T7/T8/P7/P8); A1/A2 are kept verbatim, never remapped to the mastoid M1/M2. Trailing primes are stripped on resolution (`C3'` → `C3`) — the channel-block de-identification paragraph earlier in this section carries the reasoning. Backfill existing rows with `python manage.py backfill_canonical_labels` (idempotent; `--show-unclassified` lists non-standard labels; it writes only `canonical_label`, never `signal_type`, so type improvements need a reprocess). `canonical_label` is **excluded** from the `audit_digests.py` SignalInfo digest below — a deterministic function of the already-covered `label`, so it adds no tamper-detection value and its backfill can't invalidate digests baselined before it existed. `signal_type`, by contrast, *is* in the digest — which is exactly why its refinement is ingest/reprocess-only.

**Both rows describe the file as it was at ingest, and nothing keeps them there.** Anything that rewrites the stored file afterwards — a project's reprocessing stage, a converter re-run — must call `refresh_signal_metadata` from [recordings/metadata.py](metadata.py) or the rows are left describing a file that no longer exists. That drift is not cosmetic and not loud: every byte-serving path sizes the EDF header as `256 * (1 + meta.signal_count)`, and a header read short of its real length parses its per-signal fields as zeroes rather than raising, so the serving pipeline computes record geometry from a record size of nothing and cuts the response at the wrong offsets. Repair an already-drifted deployment with `python manage.py refresh_signal_metadata` (`--dry-run` reports without writing, `--recording <content_hash>` scopes to one). It is idempotent, so a sweep over recordings that are already correct writes nothing.

The refresh deliberately leaves `Interruption` and "Original annotations" rows alone: both are derived from signal *content*, which a header re-read has no view of, and recreating them would duplicate rows a user may have edited.

**Audit-trail coverage.** `SignalInfo` rows are bulk-created in `_save_edf_results` and don't fire `post_save` signals individually. Per-row chain entries would inflate `ObjectChangeLog` by tens of rows per upload without analytical benefit — the channel descriptors are deterministic functions of the EDF header. Instead, [recordings/audit_digests.py](audit_digests.py) computes a sha256 digest over the full set of `SignalInfo` rows for a recording, and `process_recording` embeds that digest in `extra_payload` on the final READY transition's audit row. See [activity/README.md → Derived-row digests](../activity/README.md#derived-row-digests) for the verification contract and threat-model coverage. The same row carries `deidentification_record` from [recordings/deidentification_record.py](deidentification_record.py): the stamped pass versions, the annotation-text flag and the four ingest privacy overrides in force at the time. It is declared with `register_derived_state_record` rather than as a digester, because the overrides are a fact about the moment and nothing can recompute them; the row's hash seals it, and `verify_derived_state` reports it as `record`. A FAILED transition has no meta row and carries no record.

### `ImportJob` and `ImportJobFile`

Progress tracking for the bulk-import management command. `ImportJob` is one row per `import_recordings` invocation; `ImportJobFile` is one row per file discovered. The job's `status` is `in_progress` → `completed` | `aborted`; only one `in_progress` job may exist at a time. Files can resume from where the previous run stopped — see the [bulk import](#bulk-import-via-import_recordings) section.

### `SubmissionLedger` and `SubmissionFile`

The validating [submission](#submissions) path's rows. A ledger is one contributor's record for one submission pool, created by the server with their first accepted file, one per contributor per pool, and never named to them. It holds `ingested_count` and serves as the audit target of their accepted submissions; it stores nothing, and its profile is the pool's. `contributor` is `SET_NULL` so erasing the account clears its one link to a person. A file row is an accepted submission waiting in the spool: the random `stored_name`, the verified `file_hash`, the sidecar and a status of `pending` or `failed`. It has no recording foreign key by design and is deleted once its recording exists.

## Ingest pipelines

A *recording pipeline* is a named set of processing options applied to an EDF/BDF file at ingest. Defined in [pipelines.py](pipelines.py) as the `RecordingPipeline` dataclass:

```python
@dataclass
class RecordingPipeline:
    header: HeaderPipelineOptions = field(default_factory=HeaderPipelineOptions)
    signals: SignalPipelineOptions = field(default_factory=SignalPipelineOptions)
```

`HeaderPipelineOptions.strip_annotation_text` defaults to `True`: text TALs are removed from the stored EDF file at ingest. The text is always saved to the database as an "Original annotations" `Annotation` first, so nothing is lost — only the on-disk copy is de-identified. `SignalPipelineOptions` is currently a placeholder for future signal-level transforms (channel filtering, downsampling, etc.).

### Built-in pipelines

| Label | Used by | Defaults |
|---|---|---|
| `"web"` | `process_recording` Celery task (every HTTP upload) | `strip_annotation_text=True` |
| `"import"` | `import_recordings` management command | `strip_annotation_text=True` |

Both built-ins are identical today. They exist as separate labels so a deployment can diverge them without forking code.

### Per-request opt-out

The default strip behaviour can be turned off for a single recording without changing the pipeline definition:

- **HTTP upload** — query parameter `preserve_annotations=true`, which the upload page's checkbox sends. Inspected by `process_recording(recording_id, preserve_annotations=True)`, which keeps the choice in a local rather than changing the resolved pipeline.
- **Bulk import** — `--preserve-annotations` flag on `import_recordings`.

### Overriding or adding pipelines

Set `RECORDING_PIPELINES` in settings ([common.py](../epicurrents/settings/common.py) has the documented default of `{}`). Three value forms are accepted:

```python
RECORDING_PIPELINES = {
    # 1. Dict — partial overrides merged onto the default pipeline.
    "web": {"header": {"strip_annotation_text": False}},
    # 2. Dotted import path — a RecordingPipeline instance, or a zero-arg
    #    factory callable returning one. Resolved lazily.
    "research": "mysite.pipelines.research_pipeline",
    # 3. RecordingPipeline instance — used as-is.
    "operator": RecordingPipeline(
        header=HeaderPipelineOptions(strip_annotation_text=False),
    ),
}
```

`get_pipeline(label)` resolves a label using:

1. `RECORDING_PIPELINES` if defined and the label is present.
2. Built-in `"web"` / `"import"` if the label matches.
3. `ValueError` otherwise.

New labels can be added without forking the upload endpoint — the management command takes `--pipeline <label>`. The HTTP upload endpoint always uses `"web"`.

## Format converters

A *converter* turns a non-EDF input file into an EDF before the rest of processing runs. The contract is:

```python
def convert(input_path: Path, output_dir: Path) -> Path | tuple[Path, dict | None]: ...
```

Return either the EDF path alone, or a two-tuple `(edf_path, sidecar_data)`. When a sidecar dict is returned, the [post_convert hook](#conversion-hooks) dispatcher fires registered handlers — the built-in [sidecar module](converters/sidecar.py) parses sidecars of the shape it pins and writes one `Event` per item through the [event translation](#event-translation) plus a "Source events" `Annotation`, the raw record, distinct from the "Original annotations" record written from the EDF+ TAL parse. Plugin-supplied converters that emit a different sidecar shape register their own post_convert handler.

After conversion, `Recording.stored_name`, `file_extension`, `file_hash`, `file_size`, and `original_name` are updated to reflect the EDF.

### Built-in converters

| Extension | Converter | Source |
|---|---|---|
| `.csv` | Tabular signal data to EDF via a registry of per-format subconverters | [converters/csv2edf.py](converters/csv2edf.py) |

Converters for vendor formats are separate programs the deployment describes in `RECORDING_CONVERTERS`; the platform carries no vendor-specific conversion code at all, and core names no vendor package. See External converters below. A converter that emits a JSON sidecar has each item saved as an `Event` through the [event translation](#event-translation) and the whole saved as an `Annotation` named `"Source events"` (the generic name used for sidecar-derived events from any converter). A converter that would emit more than one EDF for one input should raise `ConversionError` and fail the task rather than pick a segment.

### Registering or disabling converters

Set `RECORDING_CONVERTERS` in settings:

```python
RECORDING_CONVERTERS = {
    # Disable the built-in .csv converter — uploads with a .csv extension fail.
    ".csv": None,
    # An in-process converter for another format.
    ".ncs": "mysite.converters.ncs.convert",
    # A direct callable.
    ".smr": my_smr_converter,
    # An external program — see External converters below.
    ".vnd": {
        "command": [
            "{python}",
            "-m",
            "vendor2edf",
            "--in",
            "{input}",
            "--out",
            "{output}",
            "--json-sidecar",
        ],
        "requires": "vendor2edf",
    },
}
```

`get_converter(ext)` lookup order:

1. `RECORDING_CONVERTERS` if defined. A `None` value explicitly disables; a dict is an [external command](#format-converters) rather than an import path.
2. Built-in registry (`.csv` at present).
3. Returns `None` — no conversion, pass through to EDF processing.

Extensions are normalised to lowercase with a leading dot before lookup, the keys of `RECORDING_CONVERTERS` included, so `.WAV`, `wav` and `.wav` register the same format.

`converter_extensions()` answers the same question as a set: which extensions a converter is registered for, honouring a `None` disable exactly as `get_converter` does. File discovery in [import_recordings](management/commands/import_recordings.py) calls it instead of holding its own list, so registering a converter makes its format bulk-importable with no second edit. Resolve it at call time — `RECORDING_CONVERTERS` is assembled by the plugin loader from `common < plugins < project`, so a set captured at import misses every converter a project or plugin registers. The loaders merge the setting key by key, so each plugin registers its own formats beside the others', and a project drops one a plugin registered by mapping it to `None`.

The two lists were maintained separately once and drifted in both directions: `.csv` had a working converter that bulk import never reached, while `.e` was collected for a converter the platform does not ship, failing per file. `converter_extensions(available_only=True)` narrows it further to converters whose program is actually installed, which is what discovery uses. Files it passes over are reported by extension and count, separating "the converter is not installed" from "nothing handles this", so an operator never sees a bare "0 files".

### External converters

The platform carries no vendor-specific conversion code. A converter for a proprietary format is a separate program, developed and licensed on its own terms, and [converters/command.py](converters/command.py) is how one is driven: a deployment describes the command, and the platform runs it without knowing what format it reads.

```python
RECORDING_CONVERTERS = {
    ".zip": {
        "command": ["{python}", "-m", "natus2edf", "--in", "{input}", "--out", "{output}", "--json-sidecar"],
        "requires": "natus2edf",
    },
}
```

`{python}` is the interpreter running the platform, `{input}` the source file, `{output}` a scratch directory. `requires` names an importable module whose absence means the converter is not installed; `timeout` bounds the run, defaulting to an hour. When the program ends, or at the timeout, the processes it started are killed with it; one that opens a session of its own escapes that. Two optional keys describe a program registered for an extension other formats share. `declined_status` is the exit status the program gives a file that is none of its formats: the run raises `ConverterDeclined`, which `import_recordings` records as a skipped file and the [CSV converter](#format-converters) answers with its own error. `modality` is the modality of what the program writes, which the upload page compares with the declared one. `manage.py check` refuses two keys that spell one extension (`recordings.E006`) and a malformed spec (`recordings.E007`), the fallback's included.

**What the program can reach.** It runs as the worker's user, over a file somebody uploaded. It does not get the worker's environment, which holds `SECRET_KEY` and the database password: only `PATH`, the locale and time zone, `PYTHONPATH`, `LD_LIBRARY_PATH`, a scratch `HOME` and `TMPDIR` removed after the run, and the variables its spec names in `environment`, a list of names. `memory_mb` and `output_mb` bound its address space and the size of any one file it writes. Neither is set by default, because a long recording can need any amount of either, so set both for a program that untrusted uploads reach. None of this is a sandbox: a hostile program can still read the worker's volumes and its process table. A program that needs one runs in a container of its own, started by the command.

The contract the command must meet is small: write exactly one `.edf` into the output directory, and, if it emits events, a `.json` sidecar beside it under the same stem in the shape [sidecar.py](converters/sidecar.py) validates. Two EDFs is refused rather than guessed at — a multi-segment recording has to be split deliberately, not reduced to whichever file sorted first.

A subprocess rather than an import, and the licence is the sharpest reason. [nicolet-e2edf](https://github.com/urh92/e2edfconverter) is GPLv3: importing it would combine it with the platform and carry its copyleft across, where running it as a separate program at arm's length does not. Installing one into the same environment is not combination either — the platform never imports a converter, and `requires` is checked with `importlib.util.find_spec`, which locates a module without executing it. The practical benefits come free with it: the converter's dependencies cannot collide with the platform's, and a crash in it is an exit status rather than a dead worker.

`requires` is what lets file discovery tell a converter that is registered from one that is installed. Registering and installing are two acts, and a deployment that did only the first would otherwise have `import_recordings` collect those files and fail every one. `converter_extensions(available_only=True)` reports what can actually run, and the skip report names the two cases separately because the remedies differ.

Nothing raised by a command converter names the source file. Converters are handed the path and echo it back in their diagnostics, and an ingest failure is logged with `exc_info` into a permanent stream, so that output is scrubbed of the path and length-bounded before it is quoted.

**Vendoring a converter.** Everything below [converters/](converters/) is git-ignored except the modules the platform ships, so a converter checkout lives there without the platform tracking it:

```bash
git clone git@github.com:epicurrents/converter-natus2edf.git recordings/converters/natus2edf
pip install ./recordings/converters/natus2edf
```

Name the target directory explicitly: the repository and the package are not always called the same thing, and the install path has to match what the directory is called.

Three converters are known to work this way, none required and none named by core:

| Format | Converter | Licence |
|---|---|---|
| Natus / Xltek NeuroWorks studies | [converter-natus2edf](https://github.com/epicurrents/converter-natus2edf) | Apache-2.0 |
| Nicolet / Nervus `.e` | [e2edfconverter](https://github.com/urh92/e2edfconverter) | **GPLv3** |
| Single-channel EMG exports: 16-bit WAV, Synergy text, Sierra CSV, KeyPoint curves | `converter-emg2edf` | Apache-2.0 |

The EMG converter recognises its formats from their contents, so one program serves three extensions. Two of them share an extension with other formats: `.txt` covers both the Synergy and KeyPoint exports, and `.csv` is already the [CSV converter's](#format-converters), which hands it a CSV no built-in format reads. The [emg plugin](../plugins/emg/README.md) registers it for `.wav` and `.txt` and as `RECORDING_CSV_FALLBACK`, so a deployment enables the plugin instead of writing the spec.

A WAV states no calibration, and the converter reads one at ±50,000 µV full scale, the scale Synergy's WAV export states; `--full-scale-uv` in the command changes it. A KeyPoint curve states no rate, and the converter reads one at 24 kHz, the rate KeyPoint.net writes EMG curves at; `--rate` changes it. A command takes its arguments from settings, so either applies to every file of that extension. The converter labels the channel `EMG`, a stored name, and drops the muscle a Sierra export names. It writes no patient, test, date or export-file field of the source into the EDF, and the [de-identification pass](#lifecycle-of-a-recording) runs over what it writes as over any upload.

Registering `.txt` and `.wav` makes every such file a candidate. A bulk import collects each one under its tree and skips those the converter declines, a notes file or the `Header.txt` of a KeyPoint folder. Two cases it cannot tell apart are the operator's to sort before the run: a text file holding whole numbers and nothing else is read as a KeyPoint curve, and a recording exported both as WAV and as text becomes two recordings, of which the text export is the more exact. On the upload page a selection of these files declared as another modality is flagged before it is sent, and the declaration still stands if the uploader keeps it.

**Getting a converter into a container.** A checkout under [converters/](converters/) is excluded from the Docker build context as well as from git, so the image never carries one by default, which keeps a copyleft converter out of every image build and out of the distribution obligations that would come with it.

`docker exec` is not a route, and it is worth saying why since it is the obvious thing to try: the image has no `git`, it runs as a non-root user so `pip install` cannot write to site-packages, and anything installed into a running container is lost the next time it is recreated — which an update does. Development is the exception, because the dev compose file bind-mounts the repository at `/code`; production runs the code baked into the image and has no such mount.

The route is the [bundled-converters/](../bundled-converters/) directory at the root of the tree. The image's runtime stage installs every directory in it, constrained to the versions the platform's lock pins, so a converter that needs another version of a platform dependency fails the build instead of replacing it. A distribution package fills it with the checkouts its builder names, `make-bootstrap-fixture.sh --with-converter NAME` for each, and records them in its manifest; an update refuses a package that drops one the deployment's image installs, both at upload in the Maintenance tab and in [update.sh](../scripts/update.sh), so the converter survives every later release. A git-checkout deployment copies the checkout into that directory itself. Either way the converter's licence travels with every image built from that tree.

A downstream image is the alternative for an operator who would rather keep the converter out of the platform's image altogether:

```dockerfile
FROM <your-platform-image>
USER root
COPY recordings/converters/e2edfconverter /opt/converters/e2edfconverter
RUN pip install --no-cache-dir /opt/converters/e2edfconverter
USER appuser
```

Copy the checkout in rather than cloning it, so the build needs no `git` and no network. Point the compose service's `build` at this file through an overlay.

Neither route is needed to develop against a converter: the dev stack's `/code` mount means a checkout under `recordings/converters/` is already inside the container, and `pip install ./recordings/converters/<name>` in the running service picks it up until the container is recreated.

### CSV subconverters

`.csv` is not one format — the same extension covers many device exports — so [csv2edf.py](converters/csv2edf.py) splits the work. Shared logic parses the leading `# key: value` comment block, the column header, and the numeric table into a `CsvDocument`, then hands it to a list of *subconverters*. The first whose `detect()` accepts the document wins; its `build()` maps columns to `EdfChannel` objects, which the shared layer writes to a de-identified EDF through `write_edf` in [processors/edf.py](processors/edf.py). No match raises `CsvConvertError`, failing the recording with a message naming the known formats.

`write_edf` derives each channel's physical min/max from its own data range, so an axis carrying a large DC offset — the gravity-loaded accelerometer axis — keeps full 16-bit resolution over its actual span instead of a symmetric scale. It is used only for genuinely float-valued sources; EDF→EDF transforms copy the original integer samples verbatim and never round-trip through float.

Projects add formats by registering a subconverter from their `AppConfig.ready()`:

```python
from recordings.converters.csv2edf import register_csv_subconverter


class MyDeviceConverter:
    name = "my_device"

    def detect(self, doc):
        return doc.header[:1] == ["timestamp"] and "device_id" in doc.comments

    def build(self, doc):
        # return list[EdfChannel]
        ...


register_csv_subconverter(MyDeviceConverter())
```

Registered subconverters are tried before the built-ins, so a project may override a built-in format.

A CSV no subconverter accepts, or one the shared parse cannot read, such as a semicolon-separated export with decimal commas, goes to the converter `RECORDING_CSV_FALLBACK` names, which takes any form `RECORDING_CONVERTERS` does. That is how a vendor's CSV reaches an [external converter](#format-converters) without displacing the formats read in-process: registering the program for `.csv` itself would replace this module. Without a fallback the recording fails as before, naming the known formats, and so it does when the fallback declines the file with its `declined_status`: the error is then the one this module raised, the cell the parse stopped at for a built-in format with a bad row.

**Built-in format — `tremsys_acc`.** A wrist-accelerometer export: a `time` column followed by `label[unit]` signal columns (e.g. `leftwrist_x[m/s2]`), with the integer sampling rate declared in a `# resampled_fs:` comment. Each non-time column becomes an EDF signal at that rate.

## Conversion hooks

Three extension points fire around the converter call in `process_recording`. Plugins use them to observe or act on the source bytes without modifying the worker:

| Hook | When | Use cases |
|---|---|---|
| `pre_convert(recording, source_path, ext)` | Before the converter runs. `source_path` is the as-uploaded file at its original format. | Preserve source bytes for later inspection; pre-validate against a project schema; log a provenance hash to an external system. |
| `post_convert(recording, source_path, converted_path, sidecar_data)` | After the converter succeeds, before the source file is removed. Both paths still exist on disk. | Parse a converter-specific sidecar (the canonical case); maintain source-to-converted mapping records; run post-conversion validation. |
| `convert_failed(recording, source_path, exception)` | Inside the converter `except`, before the exception re-raises and the task cleanup runs. `source_path` still holds the source bytes. | Preserve source bytes when the converter raises; log a conversion-failure incident. |

### Registration

Register from your app's `ready()` to avoid import-time cycles:

```python
from recordings.pipelines import register_pre_convert, register_post_convert, register_convert_failed


class MyPluginConfig(AppConfig):
    def ready(self) -> None:
        register_pre_convert(my_pre_handler)
        register_post_convert(my_post_handler)
        register_convert_failed(my_failed_handler)
```

Registration is idempotent — the same handler registered twice yields a single entry. Handlers fire in registration order.

### Failure modes

Each `register_*` call accepts a `fail_mode` keyword:

- **`"soft"`** (default) — handler exceptions are caught and logged; ingest continues. Subsequent handlers still run. For preservation, archival, provenance, and any other observer that must never block uploads.
- **`"hard"`** — handler exceptions propagate; ingest aborts and the recording is marked `FAILED` via the outer task error path, with the exception recorded in `processing_error`. For pre-validation that must refuse the upload.

Pick `"hard"` only when the handler's purpose is *gating*. Anything that's observing for side effects (logging, copying, indexing) is `"soft"` — a failure there must not lose the user's upload.

The outer task error path catches *any* unexpected exception (a `"hard"` handler, a missing file, a database error), marks the recording `FAILED`, and writes `Unexpected processing error: …` to `processing_error` rather than deleting the row — so a failure always leaves a record the author and operator can inspect. See [docs/debugging.md → Recording processing failures](../docs/debugging.md#recording-processing-failures).

### Worked example — the built-in sidecar parser

A command converter emits a sidecar dict in the shape [converters/sidecar.py](converters/sidecar.py) pins; the matching post_convert handler lives there and is registered in [apps.py](apps.py):

```python
# recordings/converters/sidecar.py
def _looks_like_event_sidecar(sidecar_data: dict) -> bool:
    """Filter on shape so other converters' sidecars are not parsed by this handler."""
    if not isinstance(sidecar_data, dict):
        return False
    return isinstance(sidecar_data.get("annotations"), list) or isinstance(sidecar_data.get("events"), list)


def handle_post_convert(recording, source_path, converted_path, sidecar_data) -> None:
    if sidecar_data is None or not _looks_like_event_sidecar(sidecar_data):
        return
    save_sidecar_events(recording, sidecar_data)
```

The per-item event schema (`onset_seconds` required and numeric; `duration_seconds` and `text` optional and typed; `type` and `label` optional and either strings or null, since a converter writes null for an event it has no label for) is pinned in [converters/sidecar.py](converters/sidecar.py) and validated by `save_sidecar_events` — a converter emitting different key names fails loudly per recording instead of writing rows of null onsets. Both callers catch and log the `ValueError`, so ingest continues.

The shape filter is load-bearing — the post_convert dispatcher fires every registered handler for every successful conversion regardless of source format, so each handler must self-filter to its own sidecar shape. A plugin author writing a handler for, say, `.ncs` (Neuralynx) emits its own dict shape and filters on those keys; the built-in handler ignores it and the Neuralynx handler ignores the built-in shape.

### Why hooks instead of a single hardcoded path

The historical preservation gap motivated the protocol: when `RECORDINGS_PRESERVE_MODE="failed"` and a converter ran, the bytes preserved to the originals volume were the converted EDF, not the user-uploaded source. Special-casing each converter in `process_recording` doesn't scale (converters know their input format, not the platform's preservation policy). The `pre_convert` + `convert_failed` hooks let the preservation module ([preservation.py](preservation.py)) stash source bytes before conversion and write them on failure, without `process_recording` needing to know about the stash. The same extension surface enables plugin-supplied archival, pre-validation, and provenance handlers.

## Modality

`Recording.modality` says what a recording is, and the viewer opens it with the importer of that name. [modalities.py](modalities.py) is the one place a client's value is accepted: `normalise_modality` for the upload's `modality` query parameter, `PATCH` and `import_recordings --modality`, `ensure_continuous_file` for the condition `psg` carries, and `ensure_names_registered` for the one a [pattern modality](#registered-channel-names) carries.

A pattern modality (`seeg`) is refused at upload and import, a resumed import job included, when no plugin has registered a pattern for it. Declared without one, every contact would be stored as `MISC_<n>`, and the names cannot be recovered after the pass has run; `PATCH` refuses any change to or from one anyway. The upload form offers `seeg` only when the server enables the `seeg` plugin, and the edit dialog shows it only on a recording that already holds it.

A polysomnography is declared, never inferred. The channel vote calls most of them `eeg`, and a long EEG with a chin lead and a belt looks like a study to any heuristic.

A study must be continuous, because the viewer pages through a night by epoch on one timeline. The test is `read_record_gaps` over the file's own timekeeping records, not the EDF+D marker: a file marked discontinuous whose records run without a jump passes, and one marked continuous whose onsets jump fails. A timeline that cannot be read refuses like a gap. The check runs before the de-identification pass rewrites the file, so a refused EDF or BDF upload is a `FAILED` recording that still holds its bytes as uploaded, with the reason in `processing_error`; a refused import file fails and creates no recording. An interrupted recording may stay `eeg`. An import job keeps its modality across `--resume`.

A study keeps its derivations. Channels are recorded already referenced and the scoring rules name the derivation, so `C4-M1`, `EEG Fpz-Cz` and `ROC-LOC` are stored as such, where any other recording is stripped to the electrode. `derivation_label` keeps a label only when both sides are vocabulary tokens, so a reference word (`C4-Ref`) is still removed and nothing from the source survives. `canonical_label` stays the electrode, because that is what consumers match channels by. The pass does not decide derivations from the modality: `process_edf_file`, `read_linked_edf` and `DeidentifyEDFHeader` take `keep_reference` beside it. Serving keeps the labels of any file the platform wrote, since those labels already are what the file should say and the modality can change after it was written; a pass that stripped them would rename `C4-M1` on the way out and disagree with the rows. Only a linked file, which was never rewritten, has its labels worked out from the modality, so `PATCH` refuses to change one to or from `psg`. Declaring `psg` by `PATCH` after ingest cannot bring a reference back, because the stored file has lost it; declare it on upload.

A stage annotation is translated to the `epicurrents.psg` vocabulary by [translations/sleep-stages.json](translations/sleep-stages.json), and the two older Rechtschaffen and Kales deep stages both become `PSG_STAGE_N3`. Stages are coded events, because a code's value is served under a de-identifying grant and a name is not. That is also why `write_source_events` writes a scoring term on a recording declared `psg` only, whichever route the code arrived by: a stage is a reading about the subject, and elsewhere the event stays a placeholder, or is skipped where a deployment discards them. The rule is about what ingest takes in. Scoring is not removed when `PATCH` changes the modality, and a hypnogram accepted for a study is written even if the modality changes while it waits, because a scorer's work is not derived from the declaration and an overnight EEG may carry scoring as a study does.

A hypnogram may also arrive as a file of its own: an EDF+ file holding only annotations, in the form Sleep-EDF ships with one record of duration 0, which `parse_edf_header` refuses unless `allow_zero_duration` is set. [hypnogram.py](hypnogram.py) reads one at the door, in the upload request (the `hypnogram` file part, for a study declared `psg`) or the import loop, and the file goes no further: not staged, not preserved, not copied, and with no raw record of its labels. Django's memory threshold applies to the whole request, so beside any real study the part is spooled to a temporary file, as the study is, removed when the request ends and left behind if the worker dies during it. Its `{onset, duration, code}` events are merged into one per run of a stage and wait on `Recording.pending_scoring`, withheld from the audit trail, until the study can be opened. The transition that first makes it `available` or `ready` — the end of ingest, or a later one when reconstruction stages run first ([post-ingest lifecycle](#post-ingest-lifecycle)) — writes them as the same coded events an embedded stage becomes, under the hash prefix `hypnogram`, in one transaction with the status, and clears the field; a failed ingest clears it too. So the stages follow the study: a reader granted the recording at upload finds none until the recording can be read, and a study the worker refuses never has any. They stay out of the task message, because a stage is a reading about the subject and the broker's append-only file has no erasure path. Reading the file has to happen before ingest because the onsets count from the hypnogram's own start time and only the study's raw header states the study's: ingest blanks it and `recording_date` is always null, so a hypnogram cannot be attached to a recording already ingested. The two start times align the file, and one whose start lies as far from the study's as the study is long, in either direction, is refused, which is also what a wrong file or one blanked date looks like. A hypnogram starting earlier by less than that keeps what overlaps the study. Stages past the end of the study are cut, a stage stating no duration runs to the next stage, and a label that is not a scoring term is dropped without a placeholder. Given stages replace any among the study's EDF annotations, whose raw record is untouched, though not those in a viewer container's footer; a refusal at the door stores nothing. Once written, a stage's live rows go with the recording and its audit snapshots stay, as every event's do ([docs/gdpr-compliance.md](../docs/gdpr-compliance.md)). An annotation-only file of record duration 0 sent as the recording is refused with a reason rather than failed in the worker; one with a real record duration parses, and is stored as a recording with no signals as before.

`import_recordings --modality psg` sorts annotation-only files out of the run and pairs each with the study in its directory that has the same subject field and start time, since dataset file names need not share a stem (`SC4001E0-PSG.edf`, `SC4001EC-Hypnogram.edf`). A pairing that is not one-to-one is reported as `UNPAIRED` and not guessed at, so a dataset whose headers do not tell its nights apart, or a hypnogram starting at a different time from its study, needs the single-file upload; one with no readable start date cannot be aligned at all. The upload page pairs a browser batch by the same rule (`pairHypnograms` in [frontend/src/lib/hypnogramPairing.ts](../frontend/src/lib/hypnogramPairing.ts)), when two or more files are selected for a study declared `psg`, and sends each hypnogram with its study; what it cannot pair is left out of the upload and counted for the author. The rule is duplicated because each upload is its own request, and the server re-reads and re-aligns every pair. A paired hypnogram that cannot stand fails its study's file. Linked recordings take a hypnogram the same way, since only rows are written.

## Channel rules

[processors/channel_rules.json](processors/channel_rules.json) names the auxiliary channels: triggers, respiration, oximetry, pulse, position. Labels are compared whole, after the modality prefix and any reference are removed, ignoring case and separators. Rules are tried in order and the first that holds names the channel, so a conditional rule comes before the unconditional rule for its label. A rule may also ask for a `unit` (canonical units, [processors/units.py](processors/units.py)) or for words in the `transducer` field, which is how `Flow` becomes `Resp oronasal` on a thermistor, `Resp nasal` on a pressure transducer or in `cmH2O`, and the generic `Resp` with no evidence. The two sensors stay apart because they are scored differently.

Names follow the EDF+ standard texts where a new one was needed (`Resp nasal`), and `signal_type` follows the BIDS `channels.tsv` types (`resp`, `ppg`, `temp`, plus our `spo2`). All are `AUXILIARY_TYPES`, so none takes part in the modality vote. The table is written from the EDF+ texts, the AASM terms and the labels real exports use; Luna's `CANONICAL` is the model for matching on header fields, but its rule files are GPL and nothing is copied from them. Unlike `CANONICAL` a rule only names a channel: it never re-references, resamples or rescales, and every channel gets a role or `MISC_<n>`, not only the ones a harmonisation wants.

A stored name resolves to itself before any rule runs, because the pass blanks the transducer and the serving middleware classifies the stored label on every de-identified download. So a stored name cannot itself be the label of a conditional rule: a `Pulse` channel stays `Pulse` whatever its rate. The table is part of the de-identification pass. [tests/test_deidentification_record.py](tests/test_deidentification_record.py) pins its parsed content with the source, so a changed rule bumps `DEIDENTIFICATION_VERSION`.

A deployment names its own tables in `RECORDING_CHANNEL_RULES`, tried first, with the same keys except `type`. A site rule teaches a new spelling and never a new name: its `canonical` must be a stored name, shipped or [registered](#registered-channel-names), which keeps the site's own spellings out of every stored file, and the type comes from that name. `manage.py check` refuses a table it cannot use (`recordings.E003`); one broken under a running worker is skipped with an error in the log, so its channels fail closed to `MISC_<n>`. The READY audit row seals a digest of the tables the process has loaded as `site_channel_rules`. `backfill_canonical_labels --show-unclassified` lists the labels still unresolved.

The shipped table and the keys in [processors/channel_labels.py](processors/channel_labels.py) read generic English and international terms. A language's, vendor's or site's spellings go in a [channel map](#channel-maps) or a site table, not here. A label that merely looks plausible stays out too: bare `Pressure` is a nasal cannula in one export and a therapy line in another, so it is `MISC_<n>` until a map says which.

Two checks run outside the table. A channel in a unit of resistance is `Impedance` whatever its label, because such a trace carries the name of the electrode it measures (`E1-M2 (Imp)`), and the unit is what tells it from `Resp Imp`, a respiration signal. A label that is already a stored name is exempt, so a file an earlier pass wrote does not change under the serving middleware. A label resolving to nothing on a channel whose transducer says `EMG` is stored as `EMG`, a muscle channel of no known site.

## Registered channel names

A project or plugin whose devices record channels no shipped name fits registers stored names for them from its `AppConfig.ready()`: `register_channel_names({"Xy1": "eeg"})` in [processors/channel_labels.py](processors/channel_labels.py), each name mapped to `eeg`, `acc` or one of `AUXILIARY_TYPES`. The name becomes one the platform stores, beside the shipped ones. A [channel map](#channel-maps) cannot do that: it chooses among stored names, and every later look at a stored file (the serving middleware, a metadata refresh) classifies it without the map. A registered `eeg` name resolves wherever a 10-10 electrode does, behind the `EEG` prefix, with a reference stripped and inside a derivation (`F7-Xy1`). A channel whose primary electrode is a registered name is stored after the ranked electrodes, so `CHANNEL_ORDER_VERSION` does not move. An auxiliary-typed name resolves as a shipped auxiliary name does. Site tables and maps may name a registered name as their `canonical`.

Registration refuses, with `ChannelRuleError`, a type other than those, and a name the platform could not read back as itself. That means a name already shipped or registered (in compact form, so case and separators do not tell two apart; the same name under the same type again does nothing), an old 10-20 name (`T3`), a reference, eye, EMG-site or ECG-lead word, a spelling a shipped rule answers to, and a name whose text the type inference or a generic input prefix reads as something else (`Xemg1`, `Pol_A`, `DC1`). It also refuses a `MISC_<n>` form, a leading `EEG`, anything but one ASCII token of letters, digits and `_` starting with a letter, and anything that would not fit the 16-byte label field. It refuses everything with `RuntimeError` once the app registry is ready, because a name added under a running worker would make one process store a file another renames on the way out. `manage.py check` reports a site-table spelling that a registered name resolves before the table is read (`recordings.E005`).

A registered name travels in every stored, served and federated file, so whatever it says about the device goes with the data; registering it is the deployment accepting that. The names are deployment data, not pass code: changing them needs no `DEIDENTIFICATION_VERSION` bump. The READY audit row seals them in the clear as `project_channel_names` (`{}` with none), and `deidentification_report` prints the names in force and flags each recording sealed under different ones, since a name dropped after ingest is renamed on every later read of that file. Cleaning stages that need electrode positions select channels with `compute.cleaning.positioned_channels`, which leaves out a registered EEG name the standard montage does not position.

Names that cannot be listed are registered as a pattern: `register_channel_patterns({"<regex>": "seeg"})` in [processors/channel_patterns.py](processors/channel_patterns.py), from the same `ready()`. Stereo-EEG contacts are the case it exists for, a shaft name plus a contact number with shafts named per implant. A pattern is read only for a recording declared that modality, because a contact and a scalp electrode share names (shaft `A` contact 1 is `A1`): `pattern_name(label, modality)` answers nothing for any other. The expression matches the whole name, case-sensitively, so it decides the case a contact is stored in. A contact is read behind the `EEG` prefix and against a reference, and a derivation of two contacts is stored whole when it fits the label field; a second part that is both a contact and a reference word (`A1`) is a contact. A match is stored only when it meets the registered-name refusals that do not depend on the shipped vocabulary: one ASCII token, no leading `EEG`, no `MISC_<n>` form, 16 bytes at most. Registration refuses a pattern that does not compile, a type other than `seeg`, and one wide enough to admit a name the platform writes or removes itself (`MISC_1`, `EEG`, `Ref`). The READY audit row seals the patterns as `project_channel_patterns`, and `deidentification_report` prints those in force and flags a recording declared `seeg` that was sealed under others.

The pass reads the patterns from version 8. `deidentify_signal_infos` and `process_edf_file` take the declared modality as a required keyword, and under `seeg` a label the pattern admits is stored as a `seeg` channel under the name the pattern reads, ahead of the vocabulary, so `C3` is a contact there; anything the pattern does not admit is read as in any other recording. Two channels never store one contact's name: the second becomes `MISC_<n>`, as a duplicate EEG electrode does. The serving pipeline re-reads the stored file under `Recording.modality`, which is why `PATCH` refuses a change to or from `seeg` for every recording: away from it the contacts would be renamed on the way out, and towards it the file has already lost the names. A linked file is read under its import's `--modality` the same way, `refresh_signal_metadata` reads the stored file under the declaration as serving does, and `backfill_canonical_labels` leaves a `seeg` channel alone. Contacts are stored after the scalp electrodes, shafts in alphabetical order and each shaft's contacts by number, so the implant session's acquisition order is not kept; the order is part of `CHANNEL_ORDER_VERSION` 2, which needed no bump because no released pass stored a contact before it. The [seeg plugin](../plugins/seeg/README.md) registers the pattern a deployment holding such recordings enables. The rest of the plan is in [docs/engineering-notes/seeg-contact-linking-plan.md](../docs/engineering-notes/seeg-contact-linking-plan.md).

A name registered as `acc` is an accelerometer axis. It is held to every rule of a registered name and to one more: two channels never store one axis, so the second becomes `MISC_<n>`. An axis is stored in whatever recording it appears, so the modality of a recording holding axes changes freely by `PATCH`. Core ships no axis name. The [acc plugin](../plugins/acc/README.md) registers `<site>_<axis>` over a closed list of body sites, a limb site sided with the laterality letters `d_` and `s_` (`s_wrist_x`), and adds a table of the longer spellings a file may carry (`leftwrist_x`) to `RECORDING_CHANNEL_RULES`, which plugin and project settings extend where they replace most settings. The upload endpoint and `import_recordings` refuse `acc` on a deployment where no `acc` name is registered, as they refuse `seeg` without a pattern.

### Channel check

A channel the pass cannot name is stored as `MISC_<n>` for good, which is wrong for a whole recording declared as something it is not. `POST /channel-check` takes a file's labels, the modality and the channel map an upload would declare, and answers how many signal channels would be stored unnamed, `warn` when that is more than 80 % of them (`UNNAMED_WARNING_SHARE` in [channel_check.py](channel_check.py)), and `suggested_modality` when a modality read through a registered pattern would name most of them. The upload page reads the labels from the header of the first ten files of a selection in the browser, an EDF or BDF header or a CSV header row, and shows one warning for the files the server warns about. The count is the pass's reading label by label, without a channel's unit or transducer and without the uniqueness sweep, so it is an estimate. The labels are counted and neither stored nor logged; the audit row carries the modality and the two counts.

## Channel maps

A channel map is an exact table for one source's labels, chosen when its files are ingested: `channel_map` on `POST /upload`, offered by the upload page, or `--channel-map` on `import_recordings`. `RECORDING_CHANNEL_MAPS` names the maps by key, and `GET /channel-maps` lists the keys. A map is applied to the files it was written for, which is what makes `1`, `F` or `PLM` safe to name, where a site table would apply them to everything the deployment takes in.

The format is a site table's, with one difference: a label is compared with the whole header label, in either case, and nothing is removed from it, so `Leuka ref` and `Leuka` are two entries. The `canonical` may be any name the platform stores, electrodes, eyes, ECG leads and `EMG/<site>` included, and the type comes from that name. A map is consulted before everything else, so it decides any label it holds. Anything it does not hold falls through to the site tables and the shipped rules. A map works on any modality, but a stored name is a single electrode, so it cannot name an EEG derivation, an intracranial contact or a high-density label. A [registered name](#registered-channel-names) is a stored name, so a map may choose it.

[channel_maps/](channel_maps/) holds examples, inactive until configured: `italian` carries Italian spellings of common sleep channels, `nox` and `finnish` were written from real exports. The `nox` map leaves out the chin inputs `1`, `2` and `F`, which nothing yet confirms. The file format and the EEG limits are in [channel_maps/README.md](channel_maps/README.md).

A stored name resolves to itself, so reading a stored file needs no map, and the serving paths know nothing of them. That is why `--link` refuses one: a linked file keeps its source labels and every path reading it classifies them again, with no map in hand.

The map's key and the digest of its bytes are sealed in the READY audit row as `channel_map`, and `deidentification_report` names the key. No response says which map a recording went through. `GET /channel-maps` lists the keys to every signed-in account, because anyone who uploads chooses among them, so a key names a kind of source rather than a site. A map changing later does not touch stored files. One that cannot be used by the time a queued upload runs fails that recording, since ingesting without it would leave the channels unnamed with no sign of why. `manage.py check` refuses a map it cannot use, or a key that is not lower-case letters, digits, `-` and `_` (`recordings.E004`).

## Event translation

The events a file arrives with, the text TALs of an EDF+ and the `annotations` and `events` of a converter sidecar, each become an `Event` row on the recording through [event_translation.py](event_translation.py). A source event that a mapper or a table translates to a term of the platform's own vocabularies ([annotations/vocabulary/](../annotations/vocabulary/)) is written with the term's name and class and a `Code` under the standard that owns the term, `epicurrents.biosignal` or `epicurrents.eeg`; one nothing translates is written as a placeholder, named `Source annotation` or `Source event` by its kind, timed and carrying no text. The rule is fail-closed on purpose: a mapper answering a code no vocabulary has, a finding-scoped term or an exception is logged and the event stays untranslated, because a silently wrong term is worse than an untranslated event. The vendor's string reaches no `Event` or `Code` row. It stays in the raw record the two seams keep, the "Original annotations" and "Source events" bundles, which follow the [annotation-text rule](../docs/agent-rules/cross-cutting-rules.md#annotation-text-follows-apply_middleware) like every row: served under a raw grant, withheld under a de-identifying one. So a translated event explains the signal to every reader, and the vendor's own vocabulary only to those who could have read the file.

Two kinds of mapper, asked in this order until one answers. A project or plugin registers a callable with `register_event_translation(mapper, name=...)` from its `AppConfig.ready()`; it receives a `SourceEvent` (`onset`, `duration`, `label`, and `type` where the source distinguishes a vendor type) and returns a code, a `Translation(code, meta)` or `None`. A deployment names translation tables in `RECORDING_EVENT_TRANSLATIONS`, JSON files read at `manage.py check`, which is the shape a mapping for an [external converter](#external-converters) takes: the table ships beside the converter as data, under the same git-ignored directory, so the platform learns the vendor's strings without importing the program and the repository names no vendor's vocabulary. A table matches what the converter's sidecar carries, so it is written against that converter's output rather than against the vendor's file; the converter's own type strings are the keys, in whatever language the converter assigns them. A table is an object with a `rules` list tried in order, each rule a `code` plus at least one matcher: `type` and `label` compare casefolded with whitespace collapsed, `pattern` is a regular expression the whole label must match, and with a pattern `{1}`, `{2}` in `code` are filled from its groups, the assembled code checked against the vocabularies at match time. `meta` is stored as the table gives it: a group reference in it is refused at load, since it would copy the vendor's label onto the code. Under `RECORDINGS_DISCARD_EMBEDDED_ANNOTATIONS`, and always on the pooled path, translated codes are written without `meta`, which a Python mapper may have filled from the source's text.

```json
{"name": "Vendor X events",
 "rules": [{"type": "Eyes closed", "code": "EEG_ACT_EC"},
           {"type": "Photic", "pattern": "(\\d+) ?hz", "code": "EEG_ACT_PHOTIC_{1}HZ"},
           {"label": "Recording Paused", "code": "BIO_TECH_PAUSE"}]}
```

A converter that emits a sidecar writes the same events into the EDF it produces, as annotation records. Both ingest paths ask `sidecar_carries_events` in [converters/sidecar.py](converters/sidecar.py) and, when the sidecar passes the schema and has at least one item, the TAL seam writes no `Event` rows: the sidecar keeps the vendor's event type, which the text of a TAL has lost, and a second set of rows would put every event on the recording twice. Both raw records are still written. A converter that emits no sidecar, an empty one or one the schema refuses has its TALs translated like any EDF+.

The viewer's EDF export writes the platform its own shape, and it is the shape most recordings arrive in, since most are converted in the browser. The export is a container: an EDF with the EDF+ header conventions for its identification fields, no annotation channel, and a JSON footer after the last data record holding the sidecar the viewer's encoder builds, marked in the header's reserved field as `EDF EC:<byte size of header and records>:<footer size in whole KiB>`. [container.py](container.py) detaches the footer on both ingest paths before the processor runs, truncating the file and restoring a standard reserved field, so the stored recording is the EDF alone and the container is transport only; a marker that disagrees with the file's length or with the header's own geometry, or a footer that is not a JSON object, fails the recording rather than storing it, as does a footer over 16 MiB, and under preservation mode `failed` the bytes as uploaded are stashed before the detach so a failure that follows preserves the container. Each footer event becomes an `Event` through the same writer, resolved from the code it declares under `epicurrents.eeg` or `epicurrents.biosignal` before any mapper is asked, so a recording the viewer coded needs no table on the platform; an event that declares no code is translated by its text like any other, and its class decides whether the placeholder is a source annotation (a `comment`) or a source event. The footer's interruptions become `Interruption` rows, in the data time the viewer keeps them in, and the raw record of both is written as "Source events". Each footer label that declares a code of one of the platform's pinned vocabularies (`epicurrents.eeg`, `epicurrents.biosignal`) becomes a system-authored `Label` through `save_footer_labels`: its accepted codes become `Code` rows, its `name` is the term's name where the vocabulary gives one and the code otherwise, and its `value` is the code. A label with no accepted code writes nothing, and only the count is logged, because a label without a code carries only text. The registry is applied fail-closed here, stricter than the API: any other standard is refused, registered or not, whatever `ANNOTATION_CODE_STRICT_VOCABULARY` says, because a project vocabulary may admit placeholders (HED `Description/<text>`) and a code value is exempt from the annotation-text rule; so is a value the validator rejects or fails on. The template's own value, text and annotator are stored nowhere. The footer is the viewer's sidecar appended to the file, and a pooled submission sends the same sidecar beside a plain EDF; both can reach the same release-gated pool, the upload through a release run, so both are written by `save_viewer_sidecar`, which checks the whole document before writing any of it. The pooled run always discards the file's text; the upload path follows `RECORDINGS_DISCARD_EMBEDDED_ANNOTATIONS`, which a release-gated deployment must set (`library.E002`), so the two arrive in the same shape. An ordinary EDF carries no marker and never reaches the module.

`manage.py check` refuses a table that does not parse (`recordings.E001`) or names a literal code outside the pinned vocabularies (`recordings.E002`), because both otherwise fail quietly as events that never translate. `RECORDINGS_DISCARD_EMBEDDED_ANNOTATIONS` skips the raw record and the placeholders and keeps the translated events: a term of the platform's own vocabulary and a timestamp carries nothing from the file. Tests in [tests/test_event_translation.py](tests/test_event_translation.py); design and term tables in [docs/engineering-notes/annotation-event-vocabulary.md](../docs/engineering-notes/annotation-event-vocabulary.md).

## API

Mounted at `/recordings/api/v1/`. Full request/response detail in [api/v1/ninja.py](api/v1/ninja.py).

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/upload` | Multipart upload. Returns 202 immediately with the staging metadata and `warnings` for a `display_name` that looks like an identifier; poll `/status/{hash}` for processing progress. An optional `hypnogram` file part carries a study's scored stages, see [Modality](#modality). `public_source` records the published dataset the data was taken from, 400 when it is neither a DOI nor a URL. |
| `GET` | `/status/{hash}` | Current processing status of a recording. |
| `GET` | `/attachments/` | What is attached to each of up to 100 named recordings; see [Attachments](#attachments). |
| `GET` | `/` | List visible recordings for the caller, paginated by `limit`/`offset`. Filterable by `status`, `trash`, and `uncollected` (only recordings the caller has filed in no collection — the library root; for a superuser, those nobody has filed). |
| `GET` | `/{hash}` | Full recording metadata including `RecordingMeta` and per-channel `SignalInfo`. `created_at` is month-truncated for every reader but the author and superusers; `file_hash` is not part of any response. |
| `GET` | `/{hash}/slice` | Metadata scoped to a time window, with annotations clamped to the slice. |
| `GET` | `/{hash}/annotations` | List events / interruptions / labels for a recording. |
| `GET` | `/{hash}/file` | Binary download. Pipes through the API serve-pipeline when `apply_middleware=True` (see [Serving](#serving-and-the-middleware-pipeline)). `?version=<id|default>` serves a reconstructed version instead ([Jobs and versions](#jobs-and-versions)). `?expect_stored_hash=<sha256>` pins the content: **412** when the recording's `stored_hash` differs, 400 when the value is not a digest or the digest is withheld from the caller (a gated member they do not manage, or a text-preserving recording read under `apply_middleware`), checked after access resolution. |
| `GET` | `/{hash}/file/slice` | Byte-range slice of the binary download. Takes the same `expect_stored_hash` pin. |
| `GET` | `/{hash}/jobs` | Post-ingest stages and jobs with progress counts. See [Jobs and versions](#jobs-and-versions). |
| `PATCH` | `/{hash}/jobs` | Enable, disable or reorder the reconstruction stages; reruns them. |
| `GET` | `/{hash}/variants` | The kept variants of the default version, by the names the caller's file carries. |
| `GET` | `/{hash}/versions` | The recording's versions: source, built versions, the default. |
| `GET` | `/{hash}/versions/{version_id}/signal` | Per-channel float32 samples of one version over a record-aligned window. |
| `PATCH` | `/{hash}` | Update mutable metadata (`display_name`, `modality`, `public_source`). `original_name` is immutable — sending it is silently ignored. A changed `modality` must be one [the platform knows](#modality), and `psg` must pass the continuity check; either refusal is 400 and nothing is written. Returns `warnings` for a label that looks like an identifier; the rename happens either way. A `public_source` that is neither a DOI nor a plain URL is 400 and nothing is written; an accepted one is checked by `name_warnings` too. |
| `POST` | `/channel-check` | How many of a file's channels would be stored unnamed under a declared modality, asked before upload. See [Registered channel names](#registered-channel-names). |
| `GET` | `/channel-maps` | Keys of the [channel maps](#channel-maps) an upload may name. |
| `GET` | `/upload-extensions` | The extensions an upload is accepted with, as `{extension, modality}` rows: `.edf`, `.bdf` and each extension whose [converter](#format-converters) is installed, with the modality a command spec declares or `null`. The upload page filters a selection by it and flags one declared as another modality. A caller the [direct upload route](#api) is closed to gets `.edf` and `.bdf` only. |
| `GET` | `/upload-policy` | Whether the direct upload route is open to the caller, and the extensions their upload may have. See [The direct upload route](#api). |
| `POST` | `/set-mains` | Batch-set (or clear, with `null`) `power_line_frequency` across a list of recording hashes. Skips invalid hashes and recordings the caller cannot write; returns `{updated, skipped}`. |
| `DELETE` | `/{hash}` | Soft-delete (sets `deleted_at`). Author or superuser: a write grant does not include trashing, since the purge destroys the recording. |
| `GET` | `/{hash}/access/` | List the access rights granted on a recording. See [Access management](#access-management). |
| `PATCH` | `/{hash}/access/{right_id}/` | Record, update or clear the sharer's contextual assessment on one access right. |
| `DELETE` | `/{hash}/access/{right_id}` | Revoke one access right. |
| `GET` | `/submissions/pools` | The open pools the caller may submit to, each with the public shape of its ingest profile, for preparing a file before it is sent. See [Submissions](#submissions). |
| `POST` | `/submissions/pools/{dataset_hash}/files` | Submit one prepared file with its sidecar. **202** accepted into the spool, **422** refused with the violations and nothing written, **404** for a pool the caller may not submit to, **409** when its profile is no longer registered. |
| `GET` | `/submissions/profiles` | Every registered ingest profile's public shape, for choosing one when configuring a pool. |

### Access management

Grants on a recording are created at upload (`user_access` / `group_access` / `share_link` on the upload payload) and by `import_recordings`. These two endpoints are how they are inspected and withdrawn.

Access to *manage* access follows the collection and dataset rule: `can_modify_object` — author or superuser — or the holder of a `can_share` grant, directly or through a group. Staff is deliberately **not** a route in. Who may see a recording is the author's decision; an account administrator with no grant of their own has no business reading the guest list. Every row carries its `kind` (`user`, `group`, `token` or `peer`). A share-token row's value is served only to a caller who could have conferred the row: the author and superusers see every link, a delegated sharer only those within their own read, terms and expiry, as [epicurrents/share_tokens.py](../epicurrents/share_tokens.py) decides with the delegation cap. A sharer who reads de-identified sees that a raw link exists, not the link, which would read past their own terms (2b-02).

A FAILED recording answers 404 here to everyone but its author and superusers, per the [FAILED-hidden rule](#failed-hidden-rule) — otherwise the access list would confirm that a failed upload exists.

A grant a workflow holds is kept off all three routes. A project registers the rows it issues and revokes itself with `register_held_grants` in [epicurrents/granting.py](../epicurrents/granting.py); the listing leaves them out and the `PATCH` and `DELETE` routes answer 404 for them, so the recording's author never reads the grantee's username off a grant the workflow made on their behalf. A review workflow's claim is one: the reviewer is a role to the submitter, and the listing would name them.

The one editable part of a grant is the sharer's contextual assessment, `assessment_reference` and `assessment_date`, set together or cleared together through the `PATCH` route. Managing access gets a caller to the route; recording an assessment on a row additionally needs the caller to be that row's giver, the recording's author or a superuser, and the listing serves the pair to the same three and `null` to every other manager, so a `can_share` holder sees their own grants' assessments and nobody else's. Recording it is audited as `recordings.access.assess` against the grant row, with whether a record now exists and never the reference. What the record is for, and its Art. 15 and Art. 17 handling, is in [epicurrents/README.md → AccessRight model](../epicurrents/README.md#permissions).

**The author's own grant cannot be revoked**, by anyone, including a superuser. Reading resolves through `AccessRight` and `get_read_access_result` has no author fast-path (only superusers get one), so the self-grant written at upload is the author's sole read access. Deleting it would leave them able to rename and soft-delete the recording — `can_modify_object` *does* check author — while unable to read or download it, and no endpoint creates a grant, so there would be no way back. The refusal is a 409.

`AccessRightOut` is shared with the library endpoints from [epicurrents/api/schemas.py](../epicurrents/api/schemas.py) rather than redefined here, so a field added to `AccessRight` cannot reach one app's access screen and not the other's.

### Upload contract

The upload endpoint accepts these multipart fields beyond `file`:

| Field | Notes |
|---|---|
| `user_access` | Semicolon-separated `user_id:perms` grants. `perms` is any subset of `r`, `w`, `s`, `a` (read, write, share, annotate), plus `raw` to serve the raw file; without `raw` the grant is de-identified, as on every other grant surface, and an empty `perms` is de-identified read. `w` and `a` carry `r` (writing and annotating imply reading); `raw` with `m` and an unknown right are a 400. A repeated id, or the uploader's own id, is a 400 — the uploader's full-rights row is created unconditionally, and `AccessRight` enforces one row per target. |
| `group_access` | Same shape as `user_access` but against group IDs. An unknown user or group id is a 400 that does not name it. |
| `share_link` | Default `False`. Creates a share-token read row whose token the server generates and returns in the response's `share_token`. Always `can_write=False`, `can_share=False`, `can_annotate=False`. A client-chosen `share_token` is a 400: a typed token was guessable, and refusing a duplicate told any caller which values existed. |
| `share_token_expires_at` | ISO-8601 timestamp. Requires `share_link`. |
| `share_token_apply_middleware` | Default `True`. Whether the token grant pipes the file through the serve pipeline. |
| `preserve_annotations` | Default `False`. When `True`, the stored EDF keeps embedded annotation text. |
| `display_name` | Optional grantee-visible label. When omitted, the field is left null and responses fall back to the `stored_name` hash prefix. The original filename is never used as the display name unless the author explicitly passes it here (or via a later PATCH). |

The endpoint wraps the `Recording` row, the `AccessRight` rows, and the `process_recording` dispatch in a single `transaction.atomic()` block — the Celery worker never sees a row that wasn't committed.

### The direct upload route

By default the endpoint takes any file ingest can read and prepares it on the platform: the bytes as sent are staged, then de-identified, converted or renamed. `RECORDINGS_DIRECT_UPLOAD=False` closes that route. The endpoint then accepts only a file the viewer prepared and answers anything else with 422 and every violation, as `{"accepted": false, "violations": [{code, message}]}`, before it is staged ([recordings/direct_upload.py](direct_upload.py)).

A prepared file is an EDF or BDF with at least one signal that passes the [submission gate's](#submissions) header checks under a profile with no values: identification fields as the de-identifier writes them, no annotation channel, a blank transducer, a unit the platform reads, prefiltering in the de-identifier's `HP: LP: N:` form, blank per-signal reserved fields, one-second records, a length matching the header. `validate_file` is called for it, so a header check added to the gate closes this route too. Three checks are this route's own: the fixed header's reserved field holds a format marker or the container marker and nothing else; every channel label is one the platform resolves whole to a stored name, or `MISC_<n>`, where a pool's profile pins the channel set instead; and a container's footer has the length its marker states and parses as the viewer's sidecar. A format that needs a converter, `channel_map`, `hypnogram` and `preserve_annotations` are refused, each being work on bytes nobody prepared.

**What is written when.** The header check runs while the body arrives. `PreparedUploadMiddleware` installs `PreparedUploadHandler` as the only upload handler on the route: the header is held in memory, and the part goes to a temporary file only after it passes, so a file whose header fails is written nowhere. A file whose header passes and whose length or footer does not is refused before staging, and its temporary file goes with the request. The view runs the same checks when the request carries no verdict from the handler; Django's own handlers may by then have written a temporary file. A refusal audits as `recordings.upload.reject` with the violation codes and no target; a message can quote the file and is not kept.

**What the checks do not read.** No header field is left that takes free text. A label that resolves may still be spelled the source's way (`EEG Fp1-A1` for `Fp1`), which ingest rewrites. Sample bytes are not inspected. The labels a user types get the [text hygiene](../epicurrents/text_hygiene.py) warning, and a container's events are read by ingest under the [ingest privacy overrides](#ingest-privacy-overrides). A project's own upload routes and `import_recordings`, which runs on the host with files the operator already holds, are outside the switch.

**Allowances.** A project lets named accounts keep the direct route with `register_direct_upload_allowance(predicate)` from its `AppConfig.ready()`. With none registered nobody has it, superusers included; a predicate that raises allows nobody. An upload made under one carries `direct_upload_allowance` in its `recordings.upload` row. A request the handler judged is held to its verdict whatever the caller may do.

**Further formats.** `register_prepared_check(extension, check, header_length=..., first_bytes=..., check_tail=...)` declares a stored format: how long its header is, what the header must say, and optionally what lies past it. The handler and the view both go through the registration.

`GET /upload-policy` answers for the caller, and the upload page shows a notice in place of its file picker to an account without the route.

### Serving and the middleware pipeline

The download endpoint resolves the caller's access via [epicurrents.permissions.get_read_access_result](../epicurrents/permissions.py) and inspects `ReadAccessTerms.apply_middleware`:

- **Author or superuser** → raw bytes always. The flag is ignored.
- **Other readers with `apply_middleware=True`** → bytes pass through `_build_serve_pipeline(recording)` in [api/v1/ninja.py](api/v1/ninja.py), which always applies `[DeidentifyEDFHeader, StripAnnotationTextMiddleware]`.
- **Other readers with `apply_middleware=False`** → raw bytes.

A reader under middleware is refused with 403 and a code, never served the stored bytes, whenever the pipeline cannot apply: `recording_not_deidentifiable` for a file that is not EDF/BDF or an empty pipeline, `recording_unprocessed` for a missing `RecordingMeta`, `recording_layout_mismatch` for a file whose length disagrees with its header, and `middleware_unsupported` for a full-file pipeline. Every path cuts records by the stored header's own geometry (`_stored_geometry`): the slice route included, which answers 422 under middleware for a file whose length disagrees with its header. A raw reader's slice (the author, a raw grantee) is cut from the declared records and tolerates bytes after them, which that reader can download anyway; a file shorter than its declared records is 422 for everyone.

The serve pipeline is scope `"api"`; the federation FUSE filesystem builds its own pipeline scoped `"fuse"`. Both share the same middleware classes — see [federation/README.md](../federation/README.md) for the pipeline class hierarchy.

The `Content-Disposition` filename is built from the resolved `display_name` plus the recording's `file_extension` — never the original filename. The author sees their original filename only as an editable metadata field in the API response, not in the on-disk filename of any download.

### FAILED-hidden rule

Recordings with `status=FAILED` are visible only to the author and to superusers. Every grantee-facing surface filters them out so the failure state does not leak:

- `GET /` (recordings list) — omitted from the grantee branch of the queryset.
- `GET /status/{hash}`, `GET /{hash}`, `GET /{hash}/slice` — return 404 for grantees.
- `GET /{hash}/file` (download), `GET /{hash}/file/slice` — return 404 for grantees before reaching the file path.
- Federation `GET /api/v1/federation/inbound/objects/{ct}/{id}/` — collapses into the same 404 + indistinguishable body as a missing object.
- Library collection / dataset / tag item listings — dropped from `_enrich_collection_items` and the tag-items queryset.

Enforcement is two-layer. The read-visibility gate `recording_hidden_from_reader` in [permissions.py](permissions.py), registered with the permission resolver from `RecordingsConfig.ready()`, denies `can_read_object` itself for FAILED (non-author) and trashed recordings — so surfaces outside this app that resolve recordings generically (the annotations API, extension grants) hide them without knowing the rule. [lookup.py](lookup.py) is the endpoint-side layer: `recording_hidden_from(recording, user, fed, share_token)` is checked *before* the read-permission check on every recording surface, writes included, so a grantee with a valid `AccessRight` on a FAILED recording sees 404 rather than the resolver's 403 — indistinguishable from absence, because the data they would receive is meaningless and the failure detail is author-private. `resolve_recording` finds a recording by its hash and applies the rule in one call, `find_recording` is the lookup alone and `find_recordings` its batch form. `test_one_resolver.py` scans the tree for any other `stored_name__startswith`. A hidden recording answers as a missing one; a visible one the caller holds no grant on still answers 403 on a write, which confirms only a hash the caller already holds. Every route that names a recording, in this app and in annotations, library, media, activity, the DICOM plugin and the example project, goes through the module, and none accepts a primary key.

Defense in depth on the serve path: when a recording is somehow READY but `RecordingMeta` is missing (a race window or pathological state), the serve helper refuses raw bytes to `apply_middleware=True` callers and returns 403 with `{"code": "recording_unprocessed", "detail": "..."}` rather than leaking the unrewritten header.

## Attachments

`GET /recordings/api/v1/attachments/?recordings=<hash>,…` lists what is attached to up to 100 recordings in one request through the registry in [epicurrents/attachments.py](../epicurrents/README.md#attachments). Session or share-token callers; a recording the caller cannot read or that is hidden from them (`recording_hidden_from`) contributes nothing, and is not told apart from one with nothing attached. Each item names its `parent` recording by hash, its `type`, its own `hash` and grantee-visible `name`, `platform_pass` and a per-type `details` map; items come in the named order, by name within a recording. The audit row carries counts. The limit is `ATTACHMENT_LISTING_LIMIT`, set so a full list of names fits gunicorn's default 4094-byte request line; a client holding more asks in batches. The viewer lists every attachment but videos after its recording, which keep playing on the recording's timeline; tests in [tests/test_attachments_listing.py](tests/test_attachments_listing.py).

## Submissions

The validating counterpart of `/upload`, for a [release-gated dataset](../library/README.md#release-gating) fed by contributors who prepared their recordings elsewhere against a published profile. A pooled dataset cannot trust an arriving file the way an upload trusts its author: a file that departs from the profile either fingerprints its origin (a site's channel template, a vendor's sampling rate) or carries what the profile said to leave behind (header identification, annotation text). The path is inert on a deployment that registers no profile; the upload endpoint and the bulk import are not involved and do not change.

**Who may submit.** Members of a [submission pool](../library/README.md#submission-pools)'s dedicated group while its intake is open, and only while the dataset is release-gated, since a submission into an ungated dataset would surface on arrival. Managers are not implied contributors and superusers are not either; `can_submit_to_dataset` in [submissions.py](submissions.py) is the single check. A pool the caller may not submit to answers 404 on the file endpoint and is absent from the listing, so the path does not tell a non-member which datasets are pools. A contributor sees nothing of the pool until a release publishes it, and nothing of their ledger at all.

**The gate.** `POST /submissions/pools/{dataset_hash}/files` reads the file and the sidecar into memory under `RECORDINGS_SUBMISSION_MAX_SIZE`: [upload_handlers.py](upload_handlers.py) installs a memory-only upload handler on the route before the body is parsed and answers 413 to a body too long for two parts, so nothing reaches a temporary file before authentication, membership or the gate have run. It checks them against the pool's `IngestProfile`, and writes nothing until the violation list is empty: no row, no file. The platform's checks read the EDF header and the sidecar's shape: the four identification fields blanked exactly as `_build_clean_header` writes them, every per-signal reserved field blank (`signal_reserved`), no annotation channel, the file length matching its header, the channel set and order (canonical labels where the platform resolves one, raw labels otherwise), the sampling rate, the unit and the physical and digital ranges, the length on one of the profile's fixed durations, the forbidden sidecar keys (`annotations`, `text`, `annotator`, timestamps and subject keys, plus whatever the profile adds) refused wherever they occur rather than dropped, the required keys present, `recording_sha256` equal to the digest of the received bytes, a sidecar that parses as JSON without `NaN` or `Infinity`, nests no deeper than `SIDECAR_MAX_DEPTH` and carries no NUL character (what PostgreSQL's `jsonb` could not store), and the sidecar's events, interruptions and labels in the viewer's shape, since the pooled run writes them and a sidecar it could not read must be refused rather than fail after acceptance. Every check the profile leaves unset is skipped. The profile's own `validate_sidecar` runs once the shape checks pass; an exception from it is a `sidecar_profile` violation, logged by type only. Whatever the profile, data records must be one second long (`record_duration`): the ingest normalises every other split it can, and the ones it cannot are a particular writer's choice that would survive into the pool as its signature. A refusal answers 422 with `{code, message}` rows; the audit row (`recordings.submission.file.reject`, target the pool, since a refusal writes nothing and a first file may be refused before any ledger exists) carries the codes and their count, never a message, because a message may quote a site channel label. An acceptance writes the bytes to the spool under a random name (the client filename is not kept), inside the transaction and after a `SubmissionFile` row holding the verified hash and the sidecar on the caller's ledger, creating the ledger with their first accepted file, and answers 202. The audit row (`recordings.submission.file.accept`) targets the ledger and records whether it was created.

**The accept path.** `accept_submission` in [submissions.py](submissions.py) is the one way a file enters the spool, shared by the endpoint and any server-side hand-over. It runs the gate before any write, raises `SubmissionRefused` with the violations, re-checks `can_submit_to_dataset` under the pool's row lock and raises `PoolUnavailable` if the pool closed or the contributor left meanwhile, creates the ledger with the first accepted file, sets `not_before` when given, and leaves the audit row to its caller. Received bytes are written after the row, inside the transaction. A file the server already holds goes in through `spool_held_file`, which copies it into the spool under a fresh name and re-dithers the copy, leaving the source alone. Its digest then matches nothing recorded for the source, so no value joins the spool row to the source's trail. A held copy never travelled, so `accept_submission` writes its digest into the sidecar's `recording_sha256` before the gate runs. The copy is mapped rather than read, so the hand-over holds none of it in memory. A refused or unavailable held copy is unlinked. No receipt names a held copy's digest, so `purge_dataset_recordings` cannot find it, and withdrawal has to happen before the hand-over. A copy waits without a row until it is accepted, so the caller accepts it within the spool sweep's grace period. A hand-over is to date the copy past every backup that holds its source, with `not_before` set to the hand-over time plus `backup_horizon().total` from [epicurrents/backup_horizon.py](../epicurrents/backup_horizon.py) ([docs/operations.md → The backup horizon](../docs/operations.md#the-backup-horizon)).

**Ledgers and the pooled run.** A ledger (`SubmissionLedger`) belongs to a pool and a contributor and is the audit target of every accepted submission, so the trail names the contributor and the pool without naming a recording. `ingest_pooled_submissions` runs hourly under `recordings.submission.ingest` and takes every accepted file older than `RECORDINGS_SUBMISSION_POOLING_DELAY_HOURS` and past its `not_before` date across all ledgers, shuffled with a system random source, and for each renames the spooled bytes to a fresh stored name, re-dithers them and creates the recording under the system user with that name as `original_name`, a membership in the ledger's pool (unreleased, so hidden), writes the sidecar's events, interruptions and coded labels through `save_viewer_sidecar` with the file's text always discarded, hands the sidecar to the profile's `ingest` callable inside the same transaction, and queues `process_recording` after the commit so the de-identification pass runs on the file as defence in depth. The re-dither ([processors/redither.py](processors/redither.py)) moves every sample by -1, 0 or +1 digital units, drawn from a cryptographic source, clipped to the channel's digital range and kept nowhere; its version is in the run's metadata. Without it a file already in canonical form passes every pass unchanged and its stored digest is the contributor's receipt, which anyone who can download the pool could match. `Recording.file_hash` keeps the received digest, since withdrawal is keyed on it and it is never served. The viewer's own dither is the complement rather than a duplicate: it covers the submitted bytes in the spool, on the file row and in backups, which the ingest cannot reach. Only once every recording of the run exists are the file rows settled, in key order: failures marked, each ledger's `ingested_count` moved once, the ingested rows deleted. The recording carries nothing that names the ledger, and three rules keep the permanent trail from joining them. The recording shares no name or path with the file row. `SubmissionFile.file_hash`, `file_size`, `sidecar` and `sidecar_hash` are withheld rather than masked, because the recording's own trail rows carry the hash and the size in the clear and a mask is a digest recomputable from them. And no file-row or ledger change is written beside the recording it became, where adjacency would pair them whatever the shuffle. `TestPooledIngestTrail` asserts all three over a run of several ledgers. A run that stops between its two phases leaves its rows pending with the bytes moved; the next run fails them as missing and the purge retires them, so a ledger under-counts and nothing is ingested twice. Closing intake does not stop the run: a file accepted while the pool was open is ingested. A pool that has been trashed or lost its gate fails the file instead. What the operator's own database still holds is the correlation between a ledger's timestamps and the recordings that appeared one delay later, recorded in [docs/anonymisation-compliance.md](../docs/anonymisation-compliance.md) as an operator-level residual. A file that fails ingest keeps its row as `failed` with the error and `failed_at` for the operator and is not retried; `RECORDINGS_SUBMISSION_FAILED_RETENTION_DAYS` after `failed_at` the run unlinks the spooled bytes and deletes the row under `recordings.submission.purge`, since the contributor holds the file anyway. Deleting a `SubmissionFile` by any path, a ledger or dataset cascade included, unlinks its spooled bytes once the deletion commits, and each run sweeps spool files that no file row and no recording names and that are older than `RECORDINGS_SUBMISSION_SPOOL_SWEEP_GRACE_HOURS`, the bytes of a worker that died between writing and committing.

**The contributor hold.** A profile's `m` holds its pool: the run takes none of the pool's files while fewer than `m` of its ledgers have a file ingested or waiting past the pooling delay (a file the run would take; one still inside the delay does not count), so the run that first takes the pool's files takes them from `m` contributors (a file failing at ingest aside), and a ledger whose every file failed does not count. The count is the pool's and never a class's; counting per class would need the ledger of each class's files, and beside the run's own rows that is the join the rules above remove. A file of a held pool still waiting `RECORDINGS_SUBMISSION_WAITING_RETENTION_DAYS` after its receipt, or after its `not_before` date where it has one, is retired the same way as a failed one (`reason` in the metadata tells the two apart), so a pool that never fills does not keep its contributors' files indefinitely. **The not-before date.** `SubmissionFile.not_before` holds a file back beyond the pooling delay, for a file the server accepts on a contributor's behalf that must not be pooled while older copies of it can still be restored. Before the date the run neither takes the file nor counts its ledger towards `m`; both go through one condition, `_due` in [tasks.py](tasks.py), so the two cannot disagree. The submission endpoint leaves it null. It is withheld from the trail with the four values above: a batch of files accepted together shares one date, which would group their rows across ledgers and state the deployment's backup horizon. The profile's `k` is the release side's, applied by the project's selector ([library/README.md → Release gating](../library/README.md#release-gating)); neither is in the published profile.

**Withdrawal reaches the spool.** `purge_dataset_recordings` matches a file still in the spool by `SubmissionFile.file_hash`, pending or failed, as well as a recording by `Recording.file_hash`, so a withdrawal works at any stage and its report does not say which. It deletes the spool rows first under a row lock that the run's per-file transaction takes before creating anything: a withdrawal that wins leaves the run to discard the renamed bytes and create nothing, and one that waits finds the recording the file became.

**Spool rows stay out of the backups.** A `SubmissionFile` row names its ledger beside the received digest and the sidecar, both of which the pooled member repeats, and withholding them from the audit trail keeps them out of the trail, not out of a database dump. Both dumps therefore leave the table's rows out: the borgmatic emitter dumps the deployment's database in the custom format with `--exclude-table-data` for each table in `EXCLUDED_TABLE_DATA` ([borgmatic/emit_runtime_config.py](../borgmatic/emit_runtime_config.py)), and the pre-update snapshot in [scripts/update.sh](../scripts/update.sh) passes the same flag. The spool's bytes are on the staging volume, which is not backed up either, so a restore or a rollback brings the table back empty and discards every file waiting in it, without telling the contributor; `sweep_spool` unlinks the bytes left behind. A deliberate contributor still holds the original. A table added later that joins a ledger to submitted content goes into `EXCLUDED_TABLE_DATA` and into the snapshot's `pg_dump` together; a test fails when the two lists differ, and another when the spool's table is not among them.

**An upload held to a profile.** `validate_upload` in [submissions.py](submissions.py) runs the gate's file checks on an ordinary upload, for a project that wants the file to conform to a pool's profile before it reaches the pool: a refusal while the uploader can still act on it, then a second check of the stored file before a hand-over. An upload carries no gate sidecar, so only `validate_file` runs. A container from the viewer's export is checked as the EDF it carries, provided its marker matches the file's length (`container`), and the footer is left to the upload's ingest. A file that passes still passes once the upload pipeline has processed it: the profile lists its channels in canonical order, so the reorder leaves them in place, and the de-identification writes what the gate requires. `TestUploadAgainstProfile` in [tests/test_submissions.py](tests/test_submissions.py) pins that for a template ending in ECG, as a plain EDF and as a container, with the discard settings on and off. The function decides nothing about who may submit, so a project calls `can_submit_to_dataset` beside it.

**The profile.** `IngestProfile` in [submissions.py](submissions.py), registered from a project's `apps.py::ready()` with `register_ingest_profile`. The platform owns the checks; the project owns the values, `validate_sidecar` (whatever the sidecar must say beyond its shape: enums, a vocabulary) and `ingest` (what else to write from the sidecar once the recording exists and its viewer rows are written). `forbidden_sidecar_keys` extends the default set and cannot shrink it. `server_sidecar_keys` are top-level keys the gate accepts only in a sidecar the server built for a file it holds, which `accept_submission` takes to be the case for a held copy and never for received bytes, so the endpoint refuses them as `sidecar_server_key`. What a project derives from such a key, a review route's reviewer sets for instance, can then be trusted not to come from a contributor.

**The embargo.** `min_recording_age_months` is the least time between a recording's acquisition and its export, counted in months. The platform never sees the acquisition date, so where a profile sets an embargo a contributor's sidecar carries `attestation`: exactly `{"min_recording_age_months": <the profile's value>, "source_not_on_platform": true}`, the second key stating that the recording the file was exported from is not held on the platform, since an attributed whole beside its excerpt is matchable by content and the platform cannot check that without making the match. The gate compares the value exactly, JSON types included, and refuses anything else as `sidecar_attestation`: a longer embargo or an extra key would be something a contributor varies, and so a mark of their files. A sidecar the server builds attests nothing; whoever calls `accept_submission` for a held copy dates it with `not_before` instead, and `months_after` counts calendar months for that.

**Subject fields.** A sidecar may carry `subject_fields`, an object of the pool's [subject schema](../library/README.md#subject-fields) keys, each set to one of the field's declared choices. `validate_subject_fields` in [submissions.py](submissions.py) refuses an unknown key, a value outside its field's choices and anything but a string with `sidecar_subject_fields`, naming the key and never the value; `subject` stays forbidden. The check runs with the gate and again under the pool's row lock, because the schema of a pool that has not filled can still change in between, and the pooled run writes the values with the recording's membership, checking them against the schema once more so an undeclared value fails the file. The values join the recording to nothing on the ledger: they are stored on the membership, and the trail withholds them. Values are optional unless the profile lists the key in `required_sidecar_keys`.

**The published profile.** `GET /submissions/pools` serves each open pool's `public_profile(profile)` and its `subject_fields`, the pool's subject schema: every value the gate checks, the required sidecar keys with `recording_sha256` first, the forbidden keys in full, and the embargo with the exact `attestation` value to add once the person has confirmed it, so a contributor's preparation tool, a project frontend handing constraints to the viewer, can refuse a file before any byte leaves the browser. `validate_sidecar` and `ingest` are code and are not published. The listing answers exactly the pools the file endpoint accepts, leaving out one whose profile is no longer registered, and audits as `recordings.submission.pool.list` with the count. A published channel is a promise that a channel labelled with it passes, so `register_ingest_profile` refuses a profile naming a channel that does not fit an EDF label (16 printable ASCII characters) or that the platform's resolver maps to another label (`Chin` to `EMG/Chin`, `Fz-Cz` to `Fz`, `T3` to `T7`): no file could ever satisfy it, and the refusal belongs at boot rather than on every submission. `unsatisfiable_channels` and `gate_label` in [submissions.py](submissions.py) are the check.

## Soft delete and purge

`DELETE /{hash}` sets `Recording.deleted_at` to `now()`. The row is hidden from the default list queryset but remains queryable via `Recording.objects.filter(deleted_at__isnull=False)`. Restoration is just clearing `deleted_at` — the cleanest path is via the activity rollback API, since the soft-delete is logged as a MODIFY change. See [activity/README.md](../activity/README.md#worked-example--restore-a-recording-from-trash).

`purge_deleted_recordings` ([tasks.py](tasks.py)) runs every 3 hours (scheduled in [settings/common.py](../epicurrents/settings/common.py)) and:

1. Hard-deletes soft-deleted recordings whose ingest finished — `READY`, `AVAILABLE`, `FAILED`, or `PROCESSING` with `ingested_at` set — and whose `deleted_at` is older than `RECORDINGS_TRASH_RETENTION_DAYS` (default 30). The recording's versions in the artifact cache and then its file are removed from disk first; if removal fails the row is left for the next run. A [linked recording](#linked-recordings)'s file is never removed; its purge deletes the rows and the versions built from it.
2. Reaps orphaned `PENDING` / `PROCESSING` rows whose ingest never finished (`ingested_at` null), created before the same cutoff. These are leftovers from worker crashes. The upload is removed from wherever the ingest had got to, then the row; if removal fails the row is left for the next run. A `PROCESSING` recording with `ingested_at` set is live data whose reconstruction stages are running or stuck, and is never reaped.

**After a killed worker**, the row still names the staging file while the upload, patient header included, may already lie in `RECORDINGS_UPLOAD_PATH`, beside a converted copy or a half-written `.tmp`. `unlink_recording_file` therefore also removes the files an ingest writes under the recording's `stored_name` ([leftovers.py](leftovers.py)), so the reaper, `erase_user` and every other deletion path reach them. The purge run also clears conversion directories and preservation stashes over a day old from the temporary directory of the worker it runs in.

**Files without a row.** `python manage.py sweep_recording_files` lists the files in `RECORDINGS_UPLOAD_PATH` that carry a platform-made name no recording accounts for, and `--delete` removes them (audited as `recordings.files.sweep` with a count). Run it once after upgrading from a version whose reaper did not look there. It is not scheduled, because after a database restore the recordings uploaded since the backup look the same and may be the only copy.

Each hard-delete triggers the normal `pre_delete` signal so an audit `ObjectChangeLog` entry is written with the row's final state.

A row the database refuses to delete is logged, counted in `errors` and left, and the run goes on to the next recording and the reaper. The refusal seen in practice is a foreign key from a table Django no longer knows, left by a deactivated project or a disabled plugin ([epicurrents/README.md → Project switching](../epicurrents/README.md#project-switching)). Its file is already gone by then, so the row stays behind a missing file and is retried on every run until the blocking table is dropped.

**Dataset withdrawal.** `python manage.py purge_dataset_recordings <sha256> [...]` (`--hashes-file`, `--dataset <hash>`, `--dry-run`, `--format json`) is the withdrawal path for a [release-gated dataset](../library/README.md#release-gating): a contributor names a recording by the SHA-256 of the file it submitted, which the viewer's submission hands back as a receipt at the moment of acceptance and which nothing else holds, the operator runs the command, and for each hash it unlinks and deletes every matching member of a release-gated dataset (trashed ones included) and reports `purged` or `not found`. The report, handed back by the operator, is the only confirmation of withdrawal and the platform's only answer to whether a hash exists; no endpoint answers that to any role. Scope is gated-dataset members only, so a platform user's own upload that happens to share the bytes is reported as not found and kept. Audited as `recordings.purge_dataset` with each deletion recorded under it; an unlink failure keeps the row, reports `error` and fails the run. The originals volume is never touched, and a release-gated deployment refuses to configure one.

## Bulk import via `import_recordings`

Operator-friendly bulk ingest from a local directory tree.

```bash
docker compose run --rm web python manage.py import_recordings \
    <source_path> --username <owner> \
    [--pipeline import] \
    [--structure recursive|recursive-flat|flat] \
    [--preserve-annotations] \
    [--public-source DOI_OR_URL] \
    [--reprocess] \
    [--resume | --discard]
```

Arguments:

| Flag | Default | Notes |
|---|---|---|
| `source_path` | — | Directory containing EDF/BDF files, plus anything an installed converter handles — the command asks the registry rather than carrying its own list. |
| `--username` | — | Required. Owner of all created `Recording` rows. |
| `--pipeline` | `import` | Pipeline label. Must exist in `RECORDING_PIPELINES` or be a built-in. |
| `--structure` | `recursive` | `recursive` mirrors subdirs as Collections; `recursive-flat` scans subdirs without creating Collections; `flat` scans only the top level. |
| `--preserve-annotations` | off | Don't strip annotation text from stored EDFs. |
| `--public-source` | — | Record every imported recording as taken from this published dataset (`Recording.public_source`), as a DOI or an http(s) URL. Refused when it is neither. |
| `--reprocess` | off | When resuming, re-process files already marked `done` (default: skipped). |
| `--resume` / `--discard` | — | Required when an `in_progress` job already exists. Mutually exclusive. |
| `--link` | off | Register EDF/BDF files in place instead of copying them; see [linked recordings](#linked-recordings). A resumed job keeps the mode it was created in. |
| `--source-deidentified` | off | The operator's assertion that the files to be linked are already de-identified. Required by `--link` and refused without it. |

The command shares its EDF processing path with the upload Celery task — `_save_edf_results`, `_annotation_hash` and `_determine_modality` in [tasks.py](tasks.py) are private helpers imported by this command, as is `save_sidecar_events` in [converters/sidecar.py](converters/sidecar.py). Renaming or removing any of them requires updating the command in the same commit.

A converter that reads a multi-file study is registered on the one extension that identifies it — a Natus study on its `.stc` segment table, for instance — so a tree of unpacked studies imports one recording per study rather than one per segment file. The remaining files are read by the converter as siblings and are never enumerated as recordings in their own right.

Mount the source directory into the container at `RECORDINGS_IMPORT_PATH` (default `recordings_import/`) so the command can read it.

The import command honours `RECORDINGS_PRESERVE_MODE = "all"` — each imported source is also written to the originals volume so a single canonical archive covers both web uploads and imports. Mode `"failed"` is moot for imports: EDF parse errors re-raise and the row is never persisted, so there is no FAILED status to trigger the failed-mode preservation path.

## Linked recordings

A dataset too large to duplicate is registered in place: `import_recordings --link --source-deidentified` writes the same rows an import does and leaves the file where it is, recorded with `storage = linked`. The platform reads such a file and never writes it — no copy, no header rewrite, no record normalisation, no channel reordering, no annotation stripping, no timestamp reset, no preservation copy. The mechanics live in [linked.py](linked.py). A file is read once, in blocks of whole records, keeping only its annotation signals; it is not mapped, because a file that shrinks or a mount that fails under a map would end the whole import instead of failing that one file.

It is a superuser-level operation, for a deployment whose users are all entitled to the source data. The owner must be a superuser, the command refuses to run without `--source-deidentified`, and the de-identification the files rest on is that assertion, not the platform's pass. A deployment with `RECORDINGS_ALLOW_PRESERVE_ANNOTATIONS` off cannot link at all, since a linked file keeps its annotation text.

**Configuring a source.** Set `RECORDINGS_LINKED_HOST_PATH` in `.env` to the host directory, and `RECORDINGS_LINKED_ROOTS=/data/linked`. Both compose files mount the host directory read-only at `/data/linked` in `web` and `celery`; left unset, the mount is the empty `linked/` directory beside the compose file, which the start, bootstrap and update scripts create, and with `RECORDINGS_LINKED_ROOTS` empty nothing can be linked. Then, inside the stack:

```bash
docker compose run --rm web python manage.py import_recordings /data/linked/<subtree> \
    --username <superuser> --link --source-deidentified
```

**What a link writes.** Rows as for an import: `RecordingMeta`, `SignalInfo`, interruptions, translated events, the raw annotation record, collections mirroring the tree, the owner's access right. The channel block is cleaned in the database only, so readers get the canonical labels and the file's own labels sit in `source_*`; the channels keep the file's order, which is the order its bytes are in. `deidentification_version` and `channel_order_version` are `0`, `annotation_text_preserved` is true, and the READY audit row seals `storage: linked` with the operator's assertion. `deidentification_report` lists such a recording as linked rather than as behind the current pass. Only EDF and BDF are linked: a file that needs conversion is passed over, and a viewer export container, whose footer is detached by truncation, is refused. So is a file its header's record geometry does not account for, a file dated in the future, a file already linked, and a file reached through a symlink out of the root.

**Serving.** Unchanged in what each reader gets: raw bytes for the author, superusers and grants without middleware, the de-identifying pipeline for grants with it. `DeidentifyEDFHeader` refuses a file whose header it cannot parse or rewrite (`HeaderNotDeidentifiable`, answered with 403 `recording_not_deidentifiable`), `StripAnnotationTextMiddleware` zero-fills what it cannot read, and a file whose length disagrees with its header is refused, but a linked file's header is whatever its producer wrote and the wire pass is isometric: a de-identifying reader receives the source's channel order, record layout and units as the canonical vocabulary reads them, so a de-identifying grant on a linked recording rests on the operator's assertion as much as the raw ones do. Linked files are always streamed by Django, never offloaded, since they lie outside the offload root. A linked file is served only while it is the file that was linked: every byte-serving path and the compute signal loader refuse it (409 on the API) once it is no longer under a linked root, no longer `file_size` bytes, or modified after `linked_at`. The rows describe the bytes as read, and a changed file would be cut at the wrong offsets. `stored_hash` is the source file's own digest, so it is served only to the author and superusers.

**Removal.** Every path that deletes a recording's file goes through `unlink_recording_file`, which leaves a linked file alone: the trash purge, the orphan reaper, `erase_user`, `purge_dataset_recordings` and a curator's veto delete a linked recording's rows only. `refresh_signal_metadata` refuses a linked recording, and its sweep passes them over, because re-deriving the rows from the file would put its uncleaned labels back.

## Preservation tiers

The platform optionally copies the as-uploaded file to a **host-controlled originals volume** so the operator has a regulatory backstop independent of the processed-files store. Three tiers (`RECORDINGS_PRESERVE_MODE`):

| Mode | Behaviour |
|---|---|
| `"none"` *(default)* | The platform never writes to the originals volume. Failed uploads stop at the FAILED row + the processed-files store; the originals volume can be unset. |
| `"failed"` | On ingest failure, the worker copies the current permanent file to the originals volume after the failure handler runs. Successful uploads are not preserved beyond the processed-files store. |
| `"all"` | Every upload is copied to the originals volume **before** any processing runs — the only correct time, since processing rewrites the file in place for header de-identification. |

### The regulatory threshold

Crossing from `"none"` to `"failed"` or `"all"` is the hard line. The originals volume contains files with the original PHI-bearing headers and filenames; once that infrastructure is in place, the regulatory and operational requirements (storage encryption, access auditing, retention policy, secure disposal) attach to the volume itself, not just to the processed store. Stepping from `"failed"` to `"all"` is then mostly a storage-cost decision — the same compliance posture covers both.

### Volume layout and manifest format

Layout, per recording::

    <RECORDINGS_ORIGINALS_PATH>/
        <stored_name_prefix>/
            <sanitized-original-filename>
            manifest.json

`stored_name_prefix` is the 32-hex-char prefix of `Recording.stored_name` — unique per upload and stable across the recording's lifetime (independent of `content_hash`, which the platform rewrites during de-identification).

`manifest.json` carries:

| Field | Type | Notes |
|---|---|---|
| `recording_pk` | int | Internal PK of the `Recording` row. |
| `stored_name` | string | Public stored name (`<32-hex>.<ext>`). |
| `original_name` | string | Filename as uploaded. May contain PHI — the file is on the operator's volume by design. |
| `file_hash` | string | SHA-256 of the original bytes. |
| `file_size` | int | Size in bytes. |
| `author_id` | int | User PK of the uploader. |
| `uploaded_at` | string | ISO 8601 datetime (`Recording.created_at`). |
| `preservation_reason` | string | `"all"` or `"failed"`. Records which tier produced the copy when multiple tiers could apply. |

### Strict write-only — the platform never reads back

`recordings/preservation.py` only writes. No code path in the platform — including the `validate_originals` command — opens the preserved file contents. The command reads filesystem metadata (`stat()`, directory listings, `manifest.json` parsing) and that is all. This isolation is deliberate: the originals volume is the operator's responsibility, and exposing a read API on it would re-introduce every PHI-leak risk the preservation tier exists to bound.

Recovery of original bytes happens out-of-band — the operator mounts the volume, finds the recording by stored-name prefix, and uses whatever tooling fits their workflow.

### `validate_originals` management command

Cross-checks the volume against the DB, read-only and metadata-only:

```bash
docker compose run --rm web python manage.py validate_originals          # human report
docker compose run --rm web python manage.py validate_originals --json   # machine-readable
docker compose run --rm web python manage.py validate_originals --no-size-check
docker compose run --rm web python manage.py validate_originals --expect-tier all
```

Reports four categories:

| Category | Meaning |
|---|---|
| **Orphans** | Directory on disk has no matching `Recording` row. Most commonly produced when a recording is purged from the platform; the operator decides whether to keep, archive, or remove. |
| **Missing** | `Recording` row that the assumed tier should preserve, but no directory exists. Useful for spotting recordings processed before the tier was switched on. |
| **Size mismatches** | On-disk file size ≠ `manifest.json` `file_size`. Indicates external mutation of the volume (the platform never rewrites preserved files). |
| **Malformed** | Stray files, missing/unreadable `manifest.json`, or directory-name vs. manifest mismatch. |

The "missing" set depends on the assumed tier:

- `"none"`: empty (nothing is expected).
- `"failed"`: every FAILED active recording.
- `"all"`: every active recording except those still in `PENDING` / `PROCESSING` (the worker has not yet written).

Use `--expect-tier` to override the current mode when auditing the volume after a tier switch. The command exits non-zero when any category has at least one row so cron / CI pickups can branch.

### Operator runbook for tier migration

| From → To | What to do |
|---|---|
| `none` → `failed` or `all` | Mount the originals volume, set `RECORDINGS_ORIGINALS_PATH`, recreate the worker and web containers (`docker compose up -d`, [with `COMPOSE_FILE` set on production](../docs/operations.md#dev-vs-production-compose)). The startup check fails loudly if the mode is non-default and the path is unset. New uploads start preserving immediately; existing recordings are not backfilled. |
| `failed` → `all` | Just flip `RECORDINGS_PRESERVE_MODE`. Past FAILED rows already preserved stay where they are; future *successful* uploads begin preserving as well. |
| `all` → `failed` | Flip the mode. Existing preserved successful uploads stay on disk (the platform never deletes). Run `validate_originals --expect-tier=failed` to flag the now-redundant successful-upload directories for operator-driven cleanup. |
| `failed` or `all` → `none` | Flip the mode and remove `RECORDINGS_ORIGINALS_PATH` from the environment. The volume contents are *not* deleted by the platform — operator does the cleanup, informed by `validate_originals --expect-tier=none` (which reports everything as orphans). |

The startup check in `recordings/apps.py` calls `recordings.preservation.validate_settings`; a non-default mode without a configured path raises `ImproperlyConfigured` at boot.

### Source bytes preserved under `"failed"` mode

Under mode `"failed"`, the bytes written to the originals volume are the as-uploaded source — not a converted derivative — even when a format converter runs between upload and failure. Two failure scenarios are covered:

- Converter succeeded, EDF processing on the converted file failed. The [pre_convert hook](#conversion-hooks) stashes a copy of the source bytes before the converter overwrites them; the end-of-task preservation finalises from the stash.
- The converter itself raised. The [convert_failed hook](#conversion-hooks) preserves source bytes inside the converter `except` block, before the outer task cleanup deletes them.

Mode `"all"` is unaffected — the worker writes the staging file before any conversion runs, so the originals volume already holds the source bytes regardless of what the converter does.

Native EDF/BDF uploads have no converter to interact with; the failure path preserves the file directly as before.

## De-identification

What happens at ingest, in order:

1. **Filename randomisation** — `stored_name` is a 32-hex-char token used as both the on-disk filename and the public URL hash. `original_name` is preserved on the row as an author-private reference (visible only to the author and superusers) and never used as a filesystem path.
2. **Display-name decoupling** — `display_name` is the grantee-visible label, distinct from `original_name`. Defaults to the `stored_name` hash prefix when the author does not supply a custom name. The `Content-Disposition` header on every download uses `display_name + file_extension`, so a filename that encodes subject identity never reaches anyone but the author. Push-notification bodies name the recording by its hash-prefix handle only, never by either name: they surface on lock screens and cross the Celery broker in plaintext.
3. **File timestamp normalisation** — `settle_file_times` in [metadata.py](metadata.py) sets the file's times to the epoch after the last write to it, on the upload, pooled and import paths alike. Every rewrite sets the time again, so an earlier reset was undone by the pass and the proxy offload served the ingest second as `Last-Modified` and inside the `Etag` until 2026-12-20; the offload block in the Caddyfile now drops both headers as well. `check_stored_recordings --reset-file-times` resets files stored before.
4. **EDF header de-identification** — `process_edf_file` writes the stored file with `_build_clean_header`: patient and recording identification become `X X X X`, the start date becomes `01.01.85` and the start time `00.00.00`. The EDF+/BDF+ marker is written only when the file has an annotation signal, which the plus formats require, so a plain EDF or BDF stays plain: until version 2 of the pass every plain file was marked `EDF+C`, which strict readers refuse. The header on disk therefore carries no identification. When an authorised reader (not the author / superuser) requests the file with `apply_middleware=True`, the serve pipeline additionally runs `DeidentifyEDFHeader` over the bytes on the wire — defence in depth for a file that reached storage by some other path.
5. **Annotation text stripping** — by default (`strip_annotation_text=True`) the stored EDF has its annotation TALs replaced with the minimum timekeeping records. The original text is stored in the database as an "Original annotations" `Annotation` so the author can still see what was there. The pass fails closed (version 11): `is_annotation_label` in [processors/edf.py](processors/edf.py) is the one test of an annotation signal for the parser, the strip and the wire pass, reading any label holding `annot` once case and spaces are folded, and such a signal is stored under the format's own label; the strip runs whatever the header's reserved field says; a file whose length is not its header plus its declared records (`record_layout_error`; a `-1` count over a whole number of records is resolved first by `resolve_unknown_record_count` and written into the stored header), or one with a signal whose records are TALs under another label (`looks_like_tal`: the record opens with an onset in the EDF+ grammar or a widened form, padded, unsigned, with a decimal comma or an exponent, and then shows a TAL's end: a separator and a null followed by another TAL start or by padding alone, or, for an exporter that drops the null, a record ending in a separator with no control byte text never holds; a shape test, so a TAL in another shape is not found, and a channel held at one value whose bytes spell an onset and a separator is refused), is refused and FAILED; and `annotation_text_preserved` is read back from the written file (`annotation_text_remains`), a strip that leaves text failing the recording. A signal whose label holds `annot` but which carries samples loses them to timekeeping and the uploader is not told yet ([ROADMAP](../ROADMAP.md)). `python manage.py check_stored_recordings` re-reads stored files and names those an older pass left text in, a length mismatch, an unnamed annotation signal or a file time not at the epoch; an empty or unparsable file is a layout finding, and a linked file's times, which the platform never writes, are not named.
6. **FAILED-state hiding** — failed uploads (which may carry a PHI-bearing filename and an unrewritten header) are entirely invisible to grantees. See [FAILED-hidden rule](#failed-hidden-rule).
7. **PK suppression in responses** — recording responses use the `stored_name` hash prefix as the public identifier, never `id` or `author_id`. See the de-identification rule in [epicurrents/README.md](../epicurrents/README.md#cross-app-rules-this-app-enforces).
8. **Recording date stripped** — `RecordingMeta.recording_date` is always nulled at ingest, and the EDF startdate field in the stored header is the fixed `01.01.85` written by step 4.
9. **Linkage keys kept off the wire** — `file_hash` is never serialised, and `created_at` is served exact to the author and superusers and truncated to the first of its month (UTC) to every other reader (`_visible_created_at`), since the upload time on a clinical deployment is the acquisition date at hours' resolution. A released member of a release-gated dataset serves its release month in place of the truncated upload month, and sorts by it in the listing, then by name ([library/README.md → Release gating](../library/README.md#release-gating)); an unreleased member answers 404 to everyone but the dataset's managers, and any member answers 404 to a request carrying a share token, both through `recording_hidden_from` beside the FAILED-hidden check. `stored_hash` is the digest a reader gets. The exact key set every non-author reader receives is pinned by [tests/test_grantee_visible_shape.py](tests/test_grantee_visible_shape.py); a new `Out` field fails that test until the given-data table in [docs/anonymisation-compliance.md](../docs/anonymisation-compliance.md) has been re-read.
10. **Per-recording record** — every recording names the pass that wrote it. `RecordingMeta.deidentification_version` and `annotation_text_preserved` are stamped at ingest, the READY audit row seals the same values with the ingest privacy overrides in force, and `python manage.py deidentification_report` (`--recording <hash>`, `--format json`; also the `recordings.deidentification_report` maintenance operation) presents them per recording and flags any recording written by an older pass than the running code. The platform never reprocesses on its own; a flagged recording is brought up to date by a deliberate re-ingest. Any behaviour change to `_build_clean_header` or `deidentify_signal_infos`, or to what they depend on, bumps `DEIDENTIFICATION_VERSION`, and [tests/test_deidentification_record.py](tests/test_deidentification_record.py) pins a digest of the source against the constant so the bump cannot be forgotten; from version 3 the digest covers the helpers they call, the prefiltering format, the ASCII cleaning and the label resolution and tables in [processors/channel_labels.py](processors/channel_labels.py). Version 3 blanks the per-signal reserved field. Version 11 fails closed on annotation text (step 5), stores the physical unit as its canonical token with the original in the author-private `source_physical_unit`, and caps a numbered ECG or EMG lead at two digits, a longer number falling to `MISC_<n>`; a row an older pass wrote still holds the source unit text in `physical_unit`, which `RecordingOut` serves as its canonical token to everyone but the author and superusers. The unit vocabulary holds `m/s2`, `g` and `deg/s` for accelerometer and gyroscope channels; any other unit becomes `a.u.`. From version 11 the digest covers the entry point, the strip and the annotation-signal predicate too. The version listing and the signal route name channels as stored, so a de-identifying reader is refused them (403) for a recording stored before version 3 or with no record (`0`); `/file` still serves it through the wire pass. This is the documentation EDPB Guidelines 02/2026 ¶ 41 ask for, as far as the software holds it; recordings processed before the record existed carry version `0`, and the report says so rather than reading the flag's default as a decision.
11. **Free-text warnings** — `display_name` is typed by the uploader and shown to every recipient as typed, so the upload and PATCH responses carry a `warnings` list from `name_warnings` in [epicurrents/text_hygiene.py](../epicurrents/text_hygiene.py) when the label reads as a personal name, a run of digits, a date or one of the deployment's `TEXT_HYGIENE_PATTERNS`. A warning, not a refusal: a false positive on a legitimate label must not block work, and the frontend shows it as a toast against the field. The same applies to media display names and to the library's names ([library/README.md](../library/README.md#free-text-warnings)).
12. **Published source on the recording** — a recording taken from a published dataset carries a different anonymity argument from one acquired here: a recipient who can fetch the same data from the publisher gains no means from the platform's copy (EDPB Guidelines 02/2026 ¶ 26). `Recording.public_source` records the DOI or URL, so `deidentification_report` can say per recording that the data is already public and `grant_assessments` can say per grant how many of the recordings it covers are. The field is the author's assertion, checked for shape and for nothing else, and it takes a locator rather than a citation so that "public" means something anyone can fetch.

## Settings consumed

| Variable | Default | Notes |
|---|---|---|
| `RECORDINGS_UPLOAD_PATH` | `recordings_uploads/` | Permanent storage for processed files. |
| `RECORDINGS_STAGING_PATH` | `recordings_staging/` | Temporary area for uploads in flight. Files here only exist between request commit and the Celery task completing. |
| `RECORDINGS_IMPORT_PATH` | `recordings_import/` | Source directory for bulk import. |
| `RECORDINGS_LINKED_ROOTS` | empty | Container paths `import_recordings --link` may register files from, comma-separated. Empty disables linking. See [linked recordings](#linked-recordings). |
| `RECORDINGS_TRASH_RETENTION_DAYS` | `30` | Days before soft-deleted READY recordings are hard-purged. Also used for orphaned PENDING/PROCESSING rows. |
| `RECORDINGS_MAX_UPLOAD_SIZE` | `2 * 1024 * 1024 * 1024` (2 GiB) | Hard cap, enforced by the upload endpoint as it streams chunks to disk. Nothing in Django enforces it: Ninja streams a file part straight to disk, and `DATA_UPLOAD_MAX_MEMORY_SIZE` bounds form fields rather than files. Ingest maps the file and works a record or a block at a time, so a worker's memory does not follow this cap; a file whose data records are not one second long needs its own size again on disk while it is rewritten. A file with more than ten million data records (counted after long records are split into one-second ones), one million text annotations or 100,000 gaps is refused. |
| `RECORDING_PIPELINES` | `{}` | Override / extend named ingest pipelines. |
| `RECORDING_CONVERTERS` | `{}` | Override / extend the converter registry. Merged key by key across plugin and project settings. A `None` value disables a built-in or a plugin's registration. |
| `RECORDING_CSV_FALLBACK` | unset | The converter a `.csv` no built-in format reads is handed to, in any form `RECORDING_CONVERTERS` takes. See [CSV subconverters](#format-converters). |
| `RECORDING_EVENT_TRANSLATIONS` | [translations/sleep-stages.json](translations/sleep-stages.json) | Translation tables for the events a file arrives with, JSON files read at `manage.py check`. A deployment extending it keeps the shipped entry. See [Event translation](#event-translation). |
| `RECORDING_CHANNEL_RULES` | `[]` | Site channel tables, JSON files read at `manage.py check` and tried before the shipped rules. See [Channel rules](#channel-rules). |
| `RECORDING_CHANNEL_MAPS` | `{}` | Channel maps by key, JSON files an upload or import can name. See [Channel maps](#channel-maps). |
| `RECORDINGS_PRESERVE_MODE` | `"none"` | `"none"` \| `"failed"` \| `"all"`. See [Preservation tiers](#preservation-tiers). |
| `RECORDINGS_ORIGINALS_PATH` | unset | Mount point for the host-controlled originals volume. Required when mode is `"failed"` or `"all"`; the startup check fails loudly otherwise. Strict write-only from the platform. |
| `RECORDINGS_DISCARD_ORIGINAL_NAME` | `False` | Replace the uploaded filename with an upload timestamp before the row is written. See [Ingest privacy overrides](#ingest-privacy-overrides). |
| `RECORDINGS_DISCARD_EMBEDDED_ANNOTATIONS` | `False` | Write no raw record and no placeholder for events that arrived inside the file. Translated events and gap records are unaffected. |
| `RECORDINGS_DISCARD_SOURCE_CHANNEL_METADATA` | `False` | Store no `SignalInfo.source_*` values — the pre-cleaning channel originals. The cleaned values are unaffected. |
| `RECORDINGS_ALLOW_PRESERVE_ANNOTATIONS` | `True` | When false, a caller may not ask for annotation text to be kept in the stored file. `RECORDINGS_DISCARD_EMBEDDED_ANNOTATIONS` governs rows and not the file, so a deployment that wants neither sets both. |
| `RECORDINGS_DIRECT_UPLOAD` | `True` | When false, `POST /upload` accepts only a file the viewer prepared and refuses everything else before staging it; a project's allowance may name accounts that keep the route. See [The direct upload route](#api). |
| `RECORDINGS_SUBMISSION_MAX_SIZE` | `64 * 1024 * 1024` (64 MiB) | Cap on a submitted file or sidecar, read into memory for the gate. Prepared excerpts, not whole recordings. See [Submissions](#submissions). |
| `RECORDINGS_SUBMISSION_POOLING_DELAY_HOURS` | `24` | How long an accepted submission waits in the spool before the hourly pooled run may take it. |
| `RECORDINGS_SUBMISSION_SPOOL_PATH` | `<staging>/submissions` | Where accepted submissions wait. |
| `RECORDINGS_SUBMISSION_FAILED_RETENTION_DAYS` | `30` | How long a failed submission's row and spooled bytes stay for the operator before the hourly run removes both. |
| `RECORDINGS_SUBMISSION_SPOOL_SWEEP_GRACE_HOURS` | `24` | How old a spool file no row accounts for must be before the hourly run unlinks it. |
| `RECORDINGS_SUBMISSION_WAITING_RETENTION_DAYS` | `180` | How long a file of a pool held short of its profile's `m` contributors waits before the hourly run removes its row and spooled bytes. |

## Ingest privacy overrides

Four settings for a deployment whose position is that no patient personal data reaches the platform at all. All four default to the permissive value, because each discards or forbids something other deployments legitimately need — an author diagnosing a de-identification problem needs the `source_*` columns, and a research pipeline may need the annotations the file arrived with. A project whose deployment takes that position turns on all four in its `settings.py` and records why.

They stop the platform *retaining* what a de-identifying client was supposed to have removed. None of them de-identifies anything: that happens before upload, and these are what make the claim hold when a recording arrives some other way.

**`RECORDINGS_DISCARD_ORIGINAL_NAME`** replaces the filename with `upload-<UTC timestamp><ext>`. Clinical exports are routinely named after the patient, which makes the filename a direct identifier arriving through a field nobody classifies as one. The value is resolved by `stored_original_name` in [recordings/models.py](models.py), and every route that creates a `Recording` must obtain it there — the upload endpoint and `import_recordings` alike. A source scan in the tests fails the build if a new route assigns the field any other way — a gate that covers one route of several is a default wearing a prohibition's name.

**`RECORDINGS_DISCARD_EMBEDDED_ANNOTATIONS`** suppresses the raw records, the `"Original annotations"` row written from EDF TALs and the `"Source events"` row written from a converter's sidecar, and the placeholder `Event` rows for events nothing translated. Vendor event vocabularies identify the acquisition software and through it the laboratory; free-text events carry whatever the file carried. Translated events are kept: each carries a term of the platform's own vocabulary and a timestamp, and nothing from the file besides ([Event translation](#event-translation)). `Interruption` rows are deliberately kept — a gap is geometry rather than annotation, it carries no text, and both the viewer and the compute layer place events against it.

**`RECORDINGS_DISCARD_SOURCE_CHANNEL_METADATA`** drops the `source_label` / `source_transducer_type` / `source_prefiltering` / `source_physical_unit` / `source_index` capture. Applied at ingest and again on metadata refresh, which rebuilds those rows from the previous ones and would otherwise reacquire what had been dropped.

**`RECORDINGS_ALLOW_PRESERVE_ANNOTATIONS=False`** turns the strip-annotation-text default into a prohibition. The upload endpoint answers 400 so a client wired to send the flag finds out, and `process_recording` ignores the flag independently so the refusal also covers `import_recordings` and a project invoking the task directly.

Coverage is in [recordings/tests/test_ingest_privacy_overrides.py](tests/test_ingest_privacy_overrides.py), which asserts the enabled behaviour, the permissive default, and — for the filename and the annotation prohibition — every route rather than the one that happened to have a test.

## Project plugin extension points

| Hook | How |
|---|---|
| Custom ingest pipeline | Add a label to `RECORDING_PIPELINES` in your project's `settings.py`. Pass the label to `import_recordings --pipeline <label>`, or set `RECORDING_PIPELINES["web"]` to override the upload Celery task's pipeline. |
| Custom converter | Add an entry to `RECORDING_CONVERTERS`. Implement the `(input_path, output_dir) -> Path | (Path, dict | None)` contract. |
| Translate a vendor's events | Name a JSON table in `RECORDING_EVENT_TRANSLATIONS`, or register a callable with `register_event_translation` from [event_translation.py](event_translation.py) in `AppConfig.ready()`. See [Event translation](#event-translation). |
| Store channel names a device needs that no shipped name fits | `register_channel_names({"<name>": "<type>"})` from [processors/channel_labels.py](processors/channel_labels.py) in `AppConfig.ready()`. See [Registered channel names](#registered-channel-names). |
| EDF middleware in the serve pipeline | Subclass `EDFHeaderMiddleware` or `EDFSignalMiddleware` from [federation/middleware.py](../federation/middleware.py). The serve pipeline is currently hardcoded in `_build_serve_pipeline`; project-level injection of additional middleware is on the roadmap. |
| Reconstruct a recording's signal after ingest | `register_reconstruction_stage(stage)` from [pipeline/registry.py](pipeline/registry.py) in `AppConfig.ready()`. Its output becomes the recording's default version in the artifact cache; the stored file is never rewritten. See [Post-ingest lifecycle](#post-ingest-lifecycle). |
| Compute rows from a recording after ingest | `register_derive_job(job)` from [compute/derive.py](../compute/derive.py); see [compute/README.md → Recording lifecycle](../compute/README.md#recording-lifecycle). |
| Track other post-ingest work in the status | `register_lifecycle_provider(provider)` from [lifecycle.py](lifecycle.py); see [Post-ingest lifecycle](#post-ingest-lifecycle). |
| Reverse relation from project model to `Recording` | Standard FK / `OneToOneField` from your project model. See [projects/example/models.py](../projects/example/models.py) for the worked pattern. |
| Re-emit an EDF/BDF header after a structural transform | `build_header(header, signal_infos)` from [recordings/processors/edf.py](processors/edf.py) — see [Building headers](#building-headers). |
| Build recording bytes for a test | `make_edf_bytes()` from [recordings/testing.py](testing.py) — see [Test helpers](#test-helpers). |
| Validate and ingest submissions to a release-gated dataset | `register_ingest_profile(IngestProfile(...))` from your project's `apps.py::ready()`; see [Submissions](#submissions). The platform checks the file and the sidecar's shape; the profile supplies the values, `validate_sidecar` and `ingest`. |
| Accept a file the server already holds into a pool | `spool_held_file(path, extension)` then `accept_submission(dataset, contributor, sidecar=..., held=..., not_before=...)` from [submissions.py](submissions.py), inside a `with_system_activity` scope; see [Submissions](#submissions). |

### Building headers

`build_header(header: EdfHeader, signal_infos: list[EdfSignalInfo]) -> bytes` assembles header bytes for a channel set that no longer matches the file on disk. Any transform that changes the channel set has to re-emit the header, and both the federation middleware and the FUSE filesystem do; a project doing the same needs the same function rather than a copy of it.

It is a serializer and makes no claim about what it serializes: identification fields are copied verbatim from `header`. A caller that needs them removed combines it with a de-identification step. The de-identifying counterpart, `_build_clean_header`, stays private on purpose — its blanking values are the platform's PHI contract rather than a parameter, and [recordings/processors/edf.py](processors/edf.py) is load-bearing for exactly that reason.

### Test helpers

[recordings/testing.py](testing.py) holds fixture builders that ship with the app rather than living in a test file, so a project plugin in its own repository can import them. `make_edf_bytes(n_channels=1, n_records=1)` returns a minimal valid plain-EDF file with zeroed samples — right for a test asserting on structure, wrong for one asserting on signal content. Its identification fields already carry the de-identified values, so a test exercising PHI removal must build its own header.

Import from here, never from a `recordings.tests.*` module. Test modules carry no stability promise, are free to be reorganised at any time, and importing one executes it.

The module is deliberately stdlib-only — no pytest, no Django — so it is importable from a plain script and from the runtime image, where the test toolchain is not installed. Roughly a dozen near-identical EDF builders remain scattered across the platform's own test files; moving them here as they are needed is the intended direction.

## Tests

```bash
pytest recordings/tests/
```

The pipeline / converter test surface lives in `recordings/tests/test_pipelines.py`. The closed direct upload route is covered in [test_direct_upload.py](tests/test_direct_upload.py). Upload and serve endpoint tests are in `recordings/tests/test_api.py`. Format-specific EDF processing has its own suite in `recordings/tests/test_edf_processor.py`. Shared fixture builders live in [recordings/testing.py](testing.py), not in the test modules.

## Gotchas

- **`file_hash` vs `stored_hash` vs `content_hash` vs the public `hash`.** `file_hash` is the SHA-256 of the raw file bytes, stable across uploads of the same file (no dedup query uses it yet, so it carries no index) and never served. `stored_hash` is the SHA-256 of the de-identified file on disk and is what a reader sees, except a reader of a release-gated member they do not manage. `content_hash` mixes `file_hash` with a serialisation of the row, so two uploads of the same file by different users differ. None of the three is the public identifier: the URL `hash` is the 32-hex-char `stored_name` prefix, served by a pattern-ops index on PostgreSQL.
- **Re-uploads produce distinct annotation hashes.** `annotation_hash(recording, suffix)` is keyed on the stem of the recording's random `stored_name` rather than the file hash, so uploading the same file twice produces two separate sets of `Interruption` and "Original annotations" rows. Never on the PK: the hashes are served to every reader, and a sequential PK behind a fixed suffix is brute-forced in under a second, which gives away arrival order. Rows written before the change keep their PK-derived hashes.
- **FAILED-state visibility is asymmetric.** Author and superusers see FAILED recordings everywhere — listings, detail, status, downloads (they receive raw bytes since author / superuser bypass the middleware) — so they can act on the failure. Every grantee surface (other readers, share-token holders, federated peers, library item listings) filters FAILED out at the queryset / response level and returns 404 on direct hash lookups. The `apply_middleware=True` bypass that previously leaked unrewritten EDF headers when `RecordingMeta` was missing now returns 403 with `{"code": "recording_unprocessed", ...}` as a defense-in-depth check. See [FAILED-hidden rule](#failed-hidden-rule).
- **Display name vs. original filename.** `original_name` is the filename as uploaded and is **not user-mutable** — PATCH does not accept it. The ingest pipeline rewrites it as a side effect of format conversion (a converter replaces the source extension with `.edf` so the stored filename matches the format). `display_name` is the grantee-visible label, editable via PATCH. Grantee-facing responses always return `display_name` and `null` for `original_name`. The `Content-Disposition` filename on every download uses `display_name + file_extension`. Authors who want to use the original filename as the display name must opt in explicitly (upload-time `display_name` parameter or later PATCH) with a PHI acknowledgement on the UI side.
- **The preserve flag does not touch a shared pipeline.** `process_recording(..., preserve_annotations=True)` keeps it in a local, because an operator pipeline reached through a dotted path is a module-level instance. `import_recordings` does set `pipeline.header.strip_annotation_text = False` on the pipeline it resolved, so call `get_pipeline()` afresh rather than caching one across runs.
- **Conversion rewrites `original_name`.** After a `.e` → EDF conversion, the user-facing filename is updated from `recording.e` to `recording.edf`. This is intentional — the viewer chooses its reader by extension and would otherwise look for a `.e` reader.
- **Shared private helpers.** `_save_edf_results`, `_save_sidecar_events`, `_annotation_hash`, and `_determine_modality` live in [tasks.py](tasks.py) but are imported by [management/commands/import_recordings.py](management/commands/import_recordings.py). Treat them as a shared utility surface — renames or signature changes must update both call sites.
- **Upload atomicity is non-negotiable.** The endpoint creates a `Recording` row, one `AccessRight` per grant, and dispatches the Celery task. All of this is inside `transaction.atomic()` with the dispatch wrapped in `transaction.on_commit()`. Without this, the Celery worker can see and act on a `Recording` row whose `AccessRight` rows haven't been committed yet — leading to "you do not have permission to view this object" right after upload.
