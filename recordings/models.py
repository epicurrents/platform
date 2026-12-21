"""Recording models — file metadata, format metadata, signal metadata, and import jobs.

``Recording``
    Core model: stores file identity (hash, path, size), processing status,
    modality, and soft-delete timestamp.

``RecordingMeta``
    Format-level metadata extracted from the EDF/BDF header (duration, data
    records, signal count).  Linked via generic FK so the meta system can be
    extended to other content types without schema changes.

``SignalInfo``
    Per-channel (signal) metadata: label, physical/digital ranges, sampling
    rate, filter settings, annotation-channel flag.

``ImportJob`` / ``ImportJobFile``
    Progress tracking for the ``import_recordings`` management command.
    One job per import run; one file row per discovered file.
"""

import secrets

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.utils import timezone


def stored_original_name(uploaded_name: str, extension: str) -> str:
    """Return the value to write into :attr:`Recording.original_name`.

    Normally the name the file arrived with. When
    ``RECORDINGS_DISCARD_ORIGINAL_NAME`` is on, an upload timestamp instead:
    clinical exports are routinely named after the patient, which makes the
    filename a direct identifier arriving through a field nobody classifies as
    one.

    Every route that creates a ``Recording`` must obtain the value here rather
    than assigning the filename directly. That is not a style preference. The
    setting first shipped enforced only in the upload endpoint, so a deployment
    that had turned it on — and documented it as load-bearing for its
    data-protection position — still wrote real patient filenames to the
    database for every recording brought in by ``import_recordings``. A gate
    that covers one route of three is a default wearing a prohibition's name.
    """
    if getattr(settings, "RECORDINGS_DISCARD_ORIGINAL_NAME", False):
        return f"upload-{timezone.now():%Y%m%dT%H%M%SZ}{extension}"
    return uploaded_name


class Recording(models.Model):
    """Uploaded recording file metadata and integrity information."""

    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="recordings",
    )
    # Filename as uploaded.  Immutable after creation.  Visible only to the
    # author and superusers; never returned to grantees, share-token holders,
    # or federated peers (see ``_can_see_original_name`` in the v1 API).
    # The grantee-visible name is ``display_name``.
    original_name = models.CharField(max_length=255)
    # Grantee-visible label for the recording.  Nullable: when unset, list /
    # detail responses fall back to ``stored_name[:8].upper()`` (the public
    # hash prefix).  The author may set or clear this via PATCH; the
    # collection bulk-rename endpoint writes this field too.
    display_name = models.CharField(max_length=255, null=True, blank=True, default=None)
    stored_name = models.CharField(max_length=255, unique=True)
    file_extension = models.CharField(max_length=32, blank=True, default="")
    file_size = models.BigIntegerField()
    file_path = models.CharField(max_length=1024)
    # SHA-256 of the bytes as uploaded, before any de-identification. Never served: it is a
    # bit-exact link to the original held by whoever acquired the recording, and an endpoint that
    # answers whether a given hash exists is a membership oracle for anyone holding a copy (see
    # docs/anonymisation-compliance.md). Internal uses only: the preservation manifest, content_hash,
    # and the dataset withdrawal path a project runs as a management command.
    file_hash = models.CharField(max_length=64, blank=True, default="")
    content_hash = models.CharField(max_length=64, blank=True, default="")
    # SHA-256 of the file as stored, computed after the last ingest rewrite and again whenever the
    # platform rewrites the file (``recordings.metadata.refresh_signal_metadata``). The one digest
    # the API serves: a hash of already-de-identified bytes links to nothing outside the platform.
    # Empty for a recording that never reached READY.
    stored_hash = models.CharField(max_length=64, blank=True, default="")

    class Storage(models.TextChoices):
        MANAGED = "managed", "Managed"
        LINKED = "linked", "Linked"

    # Where the file lives. A managed file is the platform's own copy under
    # ``RECORDINGS_UPLOAD_PATH``, written by the ingest pass. A linked file is
    # the operator's, registered in place under one of ``RECORDINGS_LINKED_ROOTS``
    # by ``import_recordings --link``: never written, renamed or unlinked by the
    # platform, and de-identified by whoever produced it rather than by the
    # ingest pass. ``recordings.linked`` holds the rules.
    storage = models.CharField(max_length=16, choices=Storage.choices, default=Storage.MANAGED)
    # When a linked file was registered. A file modified after this, or no longer
    # of ``file_size`` bytes, is refused to every reader: the rows describe the
    # file as it was linked, and the bytes would no longer match them. Null for a
    # managed file.
    linked_at = models.DateTimeField(null=True, blank=True, default=None)

    class Status(models.TextChoices):
        """Where a recording stands in its lifecycle (``recording-lifecycle-design.md``).

        ``PROCESSING`` covers ingest and then any reconstruction stage still to settle; ``AVAILABLE`` means the
        default version is final and openable while derive jobs run; ``READY`` means everything has settled.
        ``FAILED`` is reserved for an ingest that left no usable file: a failed stage or job is reported on the
        recording's jobs, never here. ``recordings.lifecycle`` derives every value after ingest.
        """

        PENDING = "pending", "Pending"
        PROCESSING = "processing", "Processing"
        AVAILABLE = "available", "Available"
        READY = "ready", "Ready"
        FAILED = "failed", "Failed"  # file preserved but format processing failed

    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    # When ingest finished and the stored file became final, or null while ingest is still running. ``PROCESSING``
    # alone cannot tell an ingest that never finished from a recording whose reconstruction stages are still
    # running, and the orphan reaper must reap only the first.
    ingested_at = models.DateTimeField(null=True, blank=True, default=None)
    # Populated when status transitions to FAILED so the author has enough
    # information to act (re-upload, fix the source, etc.).  May contain
    # filesystem paths and library stack-trace fragments — surfaced only to
    # the author and superusers (see ``_can_see_original_name`` for the same
    # visibility pattern).  Empty for non-failed recordings.
    processing_error = models.TextField(blank=True, default="")
    # Dominant signal modality inferred during processing (e.g. 'eeg', 'emg').
    # Empty until processing completes successfully.
    modality = models.CharField(max_length=32, blank=True, default="")
    # Operator-set mains (power-line) frequency in Hz for this recording's
    # environment (50 EU / 60 US). NULL = inherit the deployment ``EEG_MAINS_HZ``
    # default. Lives here — not on ``RecordingMeta`` — because meta/SignalInfo are
    # rebuilt from the header on every reprocess and would wipe the override; the
    # recording site is a stable property. Not personal data. Feeds the detector
    # notch and BIDS ``PowerLineFrequency`` via
    # ``compute.mains.resolve_recording_notch_hz``.
    power_line_frequency = models.FloatField(null=True, blank=True, default=None)
    # The published dataset this recording's data was taken from, as a DOI or URL, or empty
    # for data acquired here. The author's assertion, validated for shape only by
    # ``recordings.public_source``; served to every reader, since it names a public dataset
    # rather than a person. Lives here for the same reason as ``power_line_frequency``:
    # a reprocess rebuilds ``RecordingMeta`` and would drop it.
    public_source = models.CharField(max_length=512, blank=True, default="")
    # The scoring read from a hypnogram file, ``{onset, duration, code}`` per event, until the study is first openable.
    # Written as coded events and cleared by the transition to AVAILABLE or READY, and cleared by a failed ingest, so a
    # reader of the recording never holds a stage of a study they cannot yet read, and a refused study has none. Here rather than in the task
    # message, because no erasure path reaches the broker; withheld from the audit trail in ``RecordingsConfig``.
    pending_scoring = models.JSONField(null=True, blank=True, default=None)

    # Reverse GenericRelations so hard-delete (purge) cascades cleanly through
    # every reference row that targets this recording via a GenericForeignKey.
    # Without these, the orphans would persist silently because the ORM cannot
    # enforce referential integrity across generic FKs. Soft-delete is
    # unaffected — the cascade only runs when the Recording row is actually
    # removed by Django.
    annotations = GenericRelation(
        "annotations.Annotation",
        object_id_field="target_object_id",
        content_type_field="target_content_type",
    )
    events = GenericRelation(
        "annotations.Event",
        object_id_field="target_object_id",
        content_type_field="target_content_type",
    )
    interruptions = GenericRelation(
        "annotations.Interruption",
        object_id_field="target_object_id",
        content_type_field="target_content_type",
    )
    labels = GenericRelation(
        "annotations.Label",
        object_id_field="target_object_id",
        content_type_field="target_content_type",
    )
    access_rights = GenericRelation("epicurrents.AccessRight")
    collection_memberships = GenericRelation("library.CollectionItem")
    dataset_memberships = GenericRelation("library.DatasetItem")
    tagged_items = GenericRelation("library.TaggedItem")
    recording_metas = GenericRelation("recordings.RecordingMeta")

    created_at = models.DateTimeField(auto_now_add=True)
    modified_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(null=True, blank=True, default=None, db_index=True)

    def __str__(self) -> str:
        return f"Recording({self.original_name!r} [{self.status}] by {self.author_id})"

    class Meta:
        indexes = [
            models.Index(fields=["author", "created_at"]),
            models.Index(fields=["created_at"]),
            models.Index(fields=["content_hash"]),
            # Serves the by-hash resolvers, which filter with
            # stored_name__startswith on every detail / download / status
            # request. The default-collation unique btree cannot serve a
            # LIKE 'prefix%' on PostgreSQL; this pattern-ops index can.
            # Ignored on backends without operator classes (SQLite).
            models.Index(
                fields=["stored_name"],
                name="recording_stored_name_like",
                opclasses=["varchar_pattern_ops"],
            ),
        ]


class RecordingMeta(models.Model):
    """Parsed format metadata for a recording, extracted during processing.

    Linked to the parent recording via a generic foreign key so the meta system
    can be extended to other content types in the future without schema changes.
    Currently only used for Recording objects.
    """

    content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        related_name="recording_metas",
    )
    object_id = models.CharField(max_length=255)
    content_object = GenericForeignKey("content_type", "object_id")

    # EDF/BDF format descriptor: 'edf', 'edf+', 'bdf', 'bdf+'
    format = models.CharField(max_length=8)
    # Total recording duration derived from data_record_count * data_record_duration.
    duration = models.FloatField()
    data_record_count = models.IntegerField()
    # Duration of each data record in seconds.
    data_record_duration = models.FloatField()
    signal_count = models.IntegerField()
    # True for EDF+D / BDF+D (discontinuous recordings with gaps between records).
    discontinuous = models.BooleanField(default=False)
    # Original recording datetime from header; null after de-identification.
    recording_date = models.DateTimeField(null=True, blank=True)

    # Montage shape assessed from the resolved EEG canonicals at ingest (see
    # processors.channel_labels.assess_channel_layout). Downstream consumers that
    # assume a referential montage (remontaging, trend computation, epoch
    # generation) gate on this instead of discovering the shape at failure time.
    # Content-free — served to every reader.
    class ChannelLayout(models.TextChoices):
        REFERENTIAL = "referential", "Referential"
        BIPOLAR = "bipolar", "Bipolar"
        MIXED = "mixed", "Mixed"
        UNKNOWN = "unknown", "Unknown"

    channel_layout = models.CharField(
        max_length=16,
        choices=ChannelLayout.choices,
        default=ChannelLayout.UNKNOWN,
    )
    # Non-annotation channels the canonicaliser could not resolve (written as
    # MISC<n> by the de-identification pass); 0 means a fully normalised
    # recording. Denormalised so cross-recording sweeps need no SignalInfo join.
    unresolved_channel_count = models.PositiveSmallIntegerField(default=0)
    # Version of the canonical channel-order spec the stored file was written
    # under (processors.channel_labels.CHANNEL_ORDER_VERSION); 0 means no
    # canonical ordering was applied. Stamped at ingest, never re-derived — a
    # refresh cannot know which spec wrote the bytes.
    channel_order_version = models.PositiveSmallIntegerField(default=0)
    # Version of the header and channel-block de-identification pass that wrote
    # the stored file (processors.edf.DEIDENTIFICATION_VERSION); 0 means the file
    # was processed before the record existed. Stamped at ingest, never
    # re-derived, for the same reason as channel_order_version. Together with
    # the flag below and the READY audit row's payload, this is the per-recording
    # process record EDPB Guidelines 02/2026 paragraph 41 asks for.
    deidentification_version = models.PositiveSmallIntegerField(default=0)
    # Whether the stored file keeps the annotation text it arrived with. Stamped
    # from the resolved strip decision at ingest; meaningful only when
    # deidentification_version is non-zero, since older rows were never stamped.
    # Content-free and served to every reader: a de-identifying grant strips the
    # text on the wire regardless, and a raw grant's reader is entitled to know.
    annotation_text_preserved = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    modified_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"RecordingMeta({self.format} {self.duration:.1f}s for {self.content_type_id}/{self.object_id})"

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["content_type", "object_id"],
                name="recordingmeta_unique_per_object",
            ),
        ]
        indexes = [
            models.Index(fields=["content_type", "object_id"]),
        ]


class SignalInfo(models.Model):
    """Per-channel (signal) metadata extracted from a recording file header.

    One row per channel. Stored as a proper relational model so schema changes
    can be handled with standard Django migrations rather than JSON data migrations.
    """

    meta = models.ForeignKey(
        RecordingMeta,
        on_delete=models.CASCADE,
        related_name="signals",
    )
    # Zero-based channel index in the original file.
    index = models.PositiveSmallIntegerField()
    # Label as written in the stored (de-identified) file header. Canonical for
    # channels the ingest cleaner resolved, 'MISC<n>' for the rest; annotation
    # channels take the format's own label, 'EDF Annotations' or 'BDF Annotations'.
    label = models.CharField(max_length=64)
    # Author-private originals of the fields the ingest cleaner rewrites. Captured
    # from the uploaded file before the channel-block de-identification pass;
    # empty when the source value was empty. Serialized only to callers that pass
    # the author-fields check (mirroring Recording.original_name), and preserved
    # verbatim by refresh_signal_metadata — a re-derive from the cleaned file has
    # nothing to derive them from. See docs/engineering-notes/channel-deidentification-plan.md.
    source_label = models.CharField(max_length=64, blank=True, default="")
    source_transducer_type = models.CharField(max_length=160, blank=True, default="")
    source_prefiltering = models.CharField(max_length=160, blank=True, default="")
    source_physical_unit = models.CharField(max_length=32, blank=True, default="")
    # Zero-based position of this channel in the uploaded file, before the
    # canonical reorder; null when unknown (rows replaced by a refresh that
    # could not carry it over). Author-private like the other source_* fields —
    # the acquisition-template order is part of the site fingerprint.
    source_index = models.PositiveSmallIntegerField(null=True, blank=True, default=None)
    # Canonical 10-10 electrode name derived from ``label`` at ingest (e.g. 'T7',
    # 'Fp1', 'Fp1-F7'); '' for non-EEG channels or labels that do not resolve to a
    # known electrode. Non-destructive — ``label`` is never mutated. Recomputed on
    # every reprocess by ``processors.channel_labels.canonicalise_label``, so it
    # cannot drift from ``label``. Shared by to_bids, detectors, YASA, forward model.
    canonical_label = models.CharField(max_length=32, blank=True, default="")
    # Inferred signal type ('eeg', 'emg', 'eog', 'ekg', or '' if unknown).
    signal_type = models.CharField(max_length=32, blank=True, default="")
    physical_unit = models.CharField(max_length=32, blank=True, default="")
    transducer_type = models.CharField(max_length=160, blank=True, default="")
    # Raw prefiltering string from header (e.g. 'HP:0.1Hz LP:75Hz N:50Hz').
    prefiltering = models.CharField(max_length=160, blank=True, default="")
    physical_min = models.FloatField()
    physical_max = models.FloatField()
    digital_min = models.IntegerField()
    digital_max = models.IntegerField()
    # Scaling factor: (physMax - physMin) / (digMax - digMin).
    units_per_bit = models.FloatField()
    # Digital offset for physical-to-digital conversion.
    digital_offset = models.FloatField()
    # Number of samples per data record.
    sample_count = models.PositiveIntegerField()
    # Samples per second (sample_count / data_record_duration); 0 for annotation channels.
    sampling_rate = models.FloatField()
    # Parsed filter values (Hz); 0 means not specified.
    highpass = models.FloatField(default=0.0)
    lowpass = models.FloatField(default=0.0)
    notch = models.FloatField(default=0.0)
    # True for 'EDF Annotations' / 'BDF Annotations' channels.
    is_annotation_channel = models.BooleanField(default=False)

    def __str__(self) -> str:
        return f"SignalInfo({self.index}: {self.label!r} {self.sampling_rate}Hz)"

    class Meta:
        ordering = ["index"]
        constraints = [
            models.UniqueConstraint(fields=["meta", "index"], name="signalinfo_unique_meta_index"),
        ]


class ImportJob(models.Model):
    """Tracks a bulk import operation started via the ``import_recordings`` command.

    Only one job may be ``IN_PROGRESS`` at a time.  The command enforces this
    and requires ``--resume`` or ``--discard`` when an unfinished job exists.
    """

    class Status(models.TextChoices):
        IN_PROGRESS = "in_progress", "In Progress"
        COMPLETED = "completed", "Completed"
        ABORTED = "aborted", "Aborted"

    class Structure(models.TextChoices):
        RECURSIVE = "recursive", "Recursive (mirror directory tree as Collections)"
        RECURSIVE_FLAT = (
            "recursive_flat",
            "Recursive flat (scan subdirectories, no Collections)",
        )
        FLAT = "flat", "Flat (top-level directory only)"

    # The user who will own all recordings created by this job.
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="import_jobs",
    )
    source_path = models.CharField(max_length=2048)
    pipeline_label = models.CharField(max_length=64, default="import")
    structure = models.CharField(
        max_length=16,
        choices=Structure.choices,
        default=Structure.RECURSIVE,
    )
    # Whether the job registers files in place (``--link``) rather than copying them. Fixed at
    # creation: a resumed job keeps its mode, so one job never holds both kinds of recording.
    link = models.BooleanField(default=False)
    # Declared with ``--modality``, empty to leave it to the channel vote. Kept here so a resumed run
    # cannot send the rest of a job's files back to the vote.
    modality = models.CharField(max_length=32, blank=True, default="")
    # The key of the channel map named with ``--channel-map``, kept for the same reason.
    channel_map = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.IN_PROGRESS,
        db_index=True,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"ImportJob({self.pk} [{self.status}] {self.source_path!r} by {self.owner_id})"

    class Meta:
        indexes = [
            models.Index(fields=["owner", "created_at"]),
        ]
        constraints = [
            # The command's check-then-act guard is racy; this backstops the
            # documented one-job-at-a-time invariant at the schema level.
            models.UniqueConstraint(
                fields=["status"],
                condition=models.Q(status="in_progress"),
                name="importjob_single_in_progress",
            ),
        ]


class ImportJobFile(models.Model):
    """Per-file progress record for a :class:`ImportJob`.

    Allows the import to be interrupted and resumed: files already marked
    ``DONE`` are skipped on resume (unless ``--reprocess`` is given).
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        DONE = "done", "Done"
        FAILED = "failed", "Failed"
        SKIPPED = "skipped", "Skipped"

    job = models.ForeignKey(ImportJob, on_delete=models.CASCADE, related_name="files")
    # Path relative to the job's source_path, using the OS path separator.
    relative_path = models.CharField(max_length=2048)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
    )
    # Set once the file has been successfully imported.
    recording = models.ForeignKey(
        "Recording",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="import_job_files",
    )
    error = models.TextField(blank=True, default="")
    processed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"ImportJobFile({self.relative_path!r} [{self.status}] job={self.job_id})"

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["job", "relative_path"],
                name="importjobfile_unique_path_per_job",
            )
        ]
        indexes = [
            models.Index(fields=["job", "status"]),
        ]


class SubmissionLedger(models.Model):
    """One contributor's record for one submission pool: who submitted there, and how many of their files ingested.

    The ledger is the audit target of every accepted submission, so the trail names
    the contributor and the pool without naming a recording. It stores nothing:
    accepted files wait in the spool (``SubmissionFile``) and then as unreleased
    members of the pool. The server creates a contributor's ledger with their first
    accepted file and never shows it to them; one per contributor per pool.

    A recording ingested from the spool carries no reference back to the ledger: the
    pooled ingest task (``recordings.tasks.ingest_pooled_submissions``) creates the
    recording under the system user and deletes the file row, leaving the ledger
    with counts only. What remains is the correlation between a ledger's timestamps
    and the recordings that appeared a pooling delay later, inside the operator's
    own database; the compliance document records that as an operator-level
    residual.

    ``contributor`` is nullable so that erasing the account clears the one link a
    ledger holds to a person; the ledger itself is not personal data once that link
    is gone. The profile is the pool's (``Dataset.submission_profile``), which
    cannot change once a ledger exists.
    """

    dataset = models.ForeignKey(
        "library.Dataset",
        on_delete=models.CASCADE,
        related_name="submission_ledgers",
    )
    contributor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="submission_ledgers",
    )
    # A locator for the audit trail, mirroring Dataset.object_hash: random, never sequential.
    object_hash = models.CharField(max_length=32, unique=True, editable=False)
    # Files that finished ingest are deleted rather than kept, so the count is the
    # ledger's only record of them.
    ingested_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["dataset", "created_at"], name="recordings__dataset_8f664b_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["dataset", "contributor"],
                condition=models.Q(contributor__isnull=False),
                name="submission_ledger_one_per_contributor",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self.object_hash:
            self.object_hash = secrets.token_hex(16).upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"SubmissionLedger({self.object_hash} dataset={self.dataset_id})"


class SubmissionFile(models.Model):
    """A validated submission waiting in the spool for the pooled ingest run.

    Written only after the whole submission passed the profile's gate, so a row
    never describes bytes that might carry identifying content. No client
    filename is kept: ``stored_name`` is a random token, as for an upload.
    ``sidecar`` is the validated sidecar document, handed to the profile's
    ``ingest`` callable when the recording is created. ``file_hash`` is the
    digest the sidecar declared and the server verified; it is also
    ``Recording.file_hash`` after ingest, as ``file_size`` is the recording's
    size. The four values that recur on the recording's side (the hash, the
    size, the sidecar and its hash) are withheld from the audit trail
    (``recordings.apps``), the recording is given a fresh stored name, and the
    row is deleted once ingested: kept, any of them would be a join from a
    recording back to its ledger.

    A row that fails ingest stays, with ``status`` ``failed``, the error text
    and ``failed_at``, for the operator; no recording is left, since the ingest
    rolls back. Its retention window runs from ``failed_at``, not from receipt,
    so a file held for months before failing still gets the whole window.
    Deleting a row unlinks its spooled bytes once the deletion commits
    (``recordings.submissions.unlink_spooled_bytes``), whichever path deletes it.

    ``not_before`` holds a file back past the pooling delay: the run neither takes
    it nor counts its ledger towards the pool's ``m`` before then, and a held
    pool's waiting window runs from it rather than from receipt. Null for a file
    the submission endpoint accepted, which waits only for the delay.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        FAILED = "failed", "Failed"

    ledger = models.ForeignKey(
        SubmissionLedger,
        on_delete=models.CASCADE,
        related_name="files",
    )
    stored_name = models.CharField(max_length=255, unique=True)
    file_extension = models.CharField(max_length=32)
    file_path = models.CharField(max_length=1024)
    file_size = models.BigIntegerField()
    file_hash = models.CharField(max_length=64)
    sidecar_hash = models.CharField(max_length=64)
    sidecar = models.JSONField(default=dict)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    error = models.TextField(blank=True, default="")
    received_at = models.DateTimeField(auto_now_add=True)
    not_before = models.DateTimeField(null=True, blank=True)
    failed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["status", "received_at"]),
        ]

    def __str__(self) -> str:
        return f"SubmissionFile({self.stored_name} [{self.status}] ledger={self.ledger_id})"
