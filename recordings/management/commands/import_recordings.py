"""Management command: import EDF/BDF files from a local directory.

Usage
-----
::

    python manage.py import_recordings <source_path> --username <owner>
        [--pipeline import]
        [--structure recursive|recursive-flat|flat]
        [--preserve-annotations]
        [--public-source DOI_OR_URL]
        [--reprocess]
        [--resume | --discard]
        [--link --source-deidentified]
        [--channel-map KEY]

``source_path``
    Directory containing EDF/BDF files (and optional ``.json`` sidecars). A file the viewer exported as a
    container has its footer detached and stored as rows, as on the upload path.

``--username``
    Username of the user who will own all imported recordings. The user must
    already exist.

``--pipeline``
    Named pipeline label defined in ``RECORDING_PIPELINES`` or one of the
    built-ins (``"web"``, ``"import"``). Defaults to ``"import"``.

``--structure``
    How subdirectories are handled:

    ``recursive`` *(default)*
        Scan recursively; mirror the directory tree as a ``Collection``
        hierarchy owned by the import user.
    ``recursive-flat``
        Scan recursively but do not create any ``Collection`` objects.
    ``flat``
        Only process files in the top-level directory.

``--modality``
    Declare every imported recording as this modality. With ``psg``, a file holding only annotations is read as a
    hypnogram rather than imported: it joins the study in its directory with the same subject field and start time
    as coded events, and is not copied. One that cannot be paired with exactly one study is reported and left alone.

``--public-source``
    Record every imported recording as taken from this published dataset, as
    a DOI or an http(s) URL (``Recording.public_source``). Refused when the
    value is neither.

``--reprocess``
    Re-process files already marked ``DONE`` in the current (resumed) job.
    Skipped by default.

``--channel-map``
    Name each file's channels with a map from ``RECORDING_CHANNEL_MAPS`` before the shipped rules.
    A resumed job keeps the map it was created with. Refused with ``--link``.

``--link``
    Register EDF/BDF files in place instead of copying them (``recordings.linked``).
    The source must lie under one of ``RECORDINGS_LINKED_ROOTS`` and the owner must be
    a superuser. The file is read and never written: no copy, no de-identification,
    no channel reordering, no annotation stripping, no preservation copy. Files that
    would need conversion, and viewer export containers, are refused. Requires
    ``--source-deidentified``.

``--source-deidentified``
    The operator's assertion that the files to be linked are already de-identified.
    Recorded in each linked recording's de-identification record, in place of the
    pass the platform did not apply.

``--resume`` / ``--discard``
    Required when an ``IN_PROGRESS`` job already exists. ``--resume``
    continues from where the last run stopped; ``--discard`` marks the old
    job ``ABORTED`` and starts a fresh one (the already-copied files are
    *not* deleted).

Progress
--------
Each file's outcome is persisted in :class:`ImportJobFile` so that interrupted
imports can be resumed. Only one job may be ``IN_PROGRESS`` at a time.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import shutil
from collections import Counter
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from recordings.converters.command import ConverterDeclined
from recordings.hypnogram import pair_hypnograms, read_header_block, read_hypnogram
from recordings.modalities import (
    PSG,
    ModalityError,
    ensure_continuous_file,
    ensure_names_registered,
    normalise_modality,
)
from recordings.processors.channel_labels import ChannelRuleError, get_channel_map
from recordings.public_source import normalise_public_source

logger = logging.getLogger(__name__)

# The formats read without conversion. Everything else this command imports is whatever the
# converter registry says is convertible, asked for at run time rather than listed here — a
# copy of that list drifts, and did: .csv had a working converter this command never reached,
# while .e was collected here for a converter the platform does not ship.
_EDF_EXTENSIONS = {".edf", ".bdf"}


def _new_stored_name(suffix: str) -> str:
    """A fresh ``Recording.stored_name``: 32 upper-case hex characters and the extension, as the upload path makes."""
    return f"{secrets.token_hex(16).upper()}{suffix}"


class Command(BaseCommand):
    help = "Import EDF/BDF files, and any format a registered converter handles, from a directory into Epicurrents."

    #: The modality `--modality` declares, empty to leave it to the channel vote.
    _modality = ""

    def add_arguments(self, parser):
        parser.add_argument(
            "source_path",
            help="Path to the directory containing EDF/BDF files.",
        )
        parser.add_argument(
            "--username",
            required=True,
            help="Username of the user who will own all imported recordings.",
        )
        parser.add_argument(
            "--pipeline",
            default="import",
            help='Pipeline label to use for processing (default: "import").',
        )
        parser.add_argument(
            "--structure",
            choices=["recursive", "recursive-flat", "flat"],
            default="recursive",
            help=(
                "Directory scanning mode: 'recursive' (default) mirrors the "
                "directory tree as Collections, 'recursive-flat' scans all "
                "subdirectories without creating Collections, 'flat' only "
                "processes the top-level directory."
            ),
        )
        parser.add_argument(
            "--reprocess",
            action="store_true",
            help="Re-process files already marked as done in the resumed job.",
        )
        parser.add_argument(
            "--resume",
            action="store_true",
            help="Resume the existing unfinished import job.",
        )
        parser.add_argument(
            "--discard",
            action="store_true",
            help=("Discard the existing unfinished import job and start fresh. Already-copied files are kept."),
        )
        parser.add_argument(
            "--preserve-annotations",
            action="store_true",
            help=(
                "Keep original EDF+/BDF+ annotation text in the stored file. "
                "By default annotations are stripped from the file at ingest "
                "(they are always saved to the database regardless)."
            ),
        )
        parser.add_argument(
            "--link",
            action="store_true",
            help=(
                "Register EDF/BDF files in place under RECORDINGS_LINKED_ROOTS instead of copying them. "
                "The files are never written. Superuser owners only; requires --source-deidentified."
            ),
        )
        parser.add_argument(
            "--source-deidentified",
            action="store_true",
            help="Assert that the files to be linked are already de-identified. Required by --link.",
        )
        parser.add_argument(
            "--modality",
            default="",
            metavar="MODALITY",
            help=(
                "Declare every imported recording as this modality instead of voting on its channels. "
                "A polysomnography (psg) must be continuous; a file with interruptions fails."
            ),
        )
        parser.add_argument(
            "--channel-map",
            default="",
            metavar="KEY",
            help=(
                "Name the channels of every imported file with this map from RECORDING_CHANNEL_MAPS, "
                "before the shipped rules. Refused with --link, whose files are never rewritten."
            ),
        )
        parser.add_argument(
            "--public-source",
            default="",
            metavar="DOI_OR_URL",
            help=(
                "Record every imported recording as taken from this published dataset, "
                "given as a DOI or an http(s) URL. Refused when it is neither."
            ),
        )

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    def handle(self, *args, **options):
        from django.contrib.auth import get_user_model

        from recordings.models import ImportJob
        from recordings.pipelines import get_pipeline

        source_path = Path(options["source_path"]).resolve()
        if not source_path.is_dir():
            raise CommandError(f"Source path does not exist or is not a directory: {source_path}")

        User = get_user_model()
        try:
            owner = User.objects.get(username=options["username"])
        except User.DoesNotExist:
            raise CommandError(f"User not found: {options['username']!r}")

        try:
            pipeline = get_pipeline(options["pipeline"])
        except ValueError as exc:
            raise CommandError(str(exc))
        if options["preserve_annotations"]:
            # Refused rather than ignored: a bulk import that silently stripped
            # what the operator asked to keep would be discovered, if at all,
            # only by opening a stored file much later.
            if not getattr(settings, "RECORDINGS_ALLOW_PRESERVE_ANNOTATIONS", True):
                raise CommandError(
                    "--preserve-annotations is not permitted on this deployment "
                    "(RECORDINGS_ALLOW_PRESERVE_ANNOTATIONS is off)."
                )
            pipeline.header.strip_annotation_text = False
        try:
            public_source = normalise_public_source(options["public_source"])
            self._modality = normalise_modality(options["modality"])
            ensure_names_registered(self._modality)
        except ValueError as exc:
            raise CommandError(str(exc))
        link = bool(options["link"])
        if link:
            self._check_link_preconditions(source_path, owner, options)
        elif options["source_deidentified"]:
            raise CommandError("--source-deidentified asserts something about files to be linked; it needs --link.")

        structure_map = {
            "recursive": ImportJob.Structure.RECURSIVE,
            "recursive-flat": ImportJob.Structure.RECURSIVE_FLAT,
            "flat": ImportJob.Structure.FLAT,
        }
        structure = structure_map[options["structure"]]

        if options["resume"] and options["discard"]:
            raise CommandError("--resume and --discard are mutually exclusive.")

        # ── Check for an existing unfinished job ──────────────────────────────
        existing = ImportJob.objects.filter(status=ImportJob.Status.IN_PROGRESS).first()
        if existing:
            if not options["resume"] and not options["discard"]:
                raise CommandError(
                    f"There is an unfinished import job (id={existing.pk}, "
                    f"started={existing.created_at.isoformat()}, "
                    f"source={existing.source_path!r}). "
                    "Use --resume to continue it or --discard to start a new one."
                )
            if options["discard"]:
                existing.status = ImportJob.Status.ABORTED
                existing.save(update_fields=["status"])
                self.stdout.write(f"Discarded job {existing.pk}.")
                existing = None

        if options["channel_map"]:
            # Before any job row exists, as a mistyped modality is.
            try:
                get_channel_map(options["channel_map"])
            except ChannelRuleError as exc:
                raise CommandError(str(exc))

        if existing and options["resume"]:
            job = existing
            if job.link != link:
                # One job never holds both kinds of recording: a resumed job keeps the mode it was created in.
                mode = "--link" if job.link else "without --link"
                raise CommandError(f"Job {job.pk} was created {mode}; resume it the same way.")
            if self._modality and self._modality != job.modality:
                raise CommandError(f"Job {job.pk} was created with modality {job.modality!r}; it keeps it.")
            self._modality = job.modality
            try:
                # The plugin may have been disabled since the job was created.
                ensure_names_registered(self._modality)
            except ModalityError as exc:
                raise CommandError(str(exc))
            if options["channel_map"] and options["channel_map"] != job.channel_map:
                raise CommandError(f"Job {job.pk} was created with channel map {job.channel_map!r}; it keeps it.")
            channel_map_key = job.channel_map
            self.stdout.write(f"Resuming job {job.pk} (source={job.source_path!r}, pipeline={job.pipeline_label!r}).")
        else:
            job = ImportJob.objects.create(
                owner=owner,
                source_path=str(source_path),
                pipeline_label=options["pipeline"],
                structure=structure,
                link=link,
                modality=self._modality,
                channel_map=options["channel_map"],
            )
            channel_map_key = options["channel_map"]
            self.stdout.write(f"Created {'link' if link else 'import'} job {job.pk}.")

        self._channel_map = None
        if channel_map_key:
            try:
                self._channel_map = get_channel_map(channel_map_key)
            except ChannelRuleError as exc:
                raise CommandError(str(exc))

        self._run_job(job, source_path, pipeline, owner, options["reprocess"], public_source=public_source)

    def _check_link_preconditions(self, source_path: Path, owner, options) -> None:
        """Refuse a link run the platform cannot stand behind, before any job row is written.

        Linking is a superuser-level act: the files are served as the operator supplied them, so the
        owner must be someone already entitled to all of them, and the de-identification they rest on
        is the operator's word, which is therefore required rather than assumed.
        """
        from recordings.linked import linked_roots

        if not options["source_deidentified"]:
            raise CommandError(
                "--link serves files exactly as they are, with no de-identification pass. Pass "
                "--source-deidentified to assert that they are already de-identified."
            )
        if not owner.is_superuser:
            raise CommandError("--link registers files for a superuser only; the owner is not one.")
        if options["preserve_annotations"]:
            raise CommandError("--preserve-annotations has no meaning with --link: a linked file is never stripped.")
        if options["channel_map"]:
            # A linked file keeps its own labels, and every path that reads it classifies them again, with no map.
            raise CommandError("--channel-map cannot be used with --link: a map names channels in a rewritten file.")
        if not getattr(settings, "RECORDINGS_ALLOW_PRESERVE_ANNOTATIONS", True):
            # A linked file keeps its annotation text, which this deployment forbids a stored file to do.
            raise CommandError(
                "--link is not permitted on this deployment: a linked file keeps its annotation text, "
                "and RECORDINGS_ALLOW_PRESERVE_ANNOTATIONS is off."
            )
        roots = linked_roots()
        if not roots:
            raise CommandError("RECORDINGS_LINKED_ROOTS names no existing directory; nothing can be linked.")
        if not any(source_path.is_relative_to(root) for root in roots):
            listed = ", ".join(str(root) for root in roots)
            raise CommandError(f"{source_path} is not under a linked root ({listed}).")

    # ------------------------------------------------------------------
    # Job execution
    # ------------------------------------------------------------------

    def _run_job(self, job, source_path, pipeline, owner, reprocess: bool, *, public_source: str = "") -> None:
        from activity.models import Activity
        from activity.system_activity import with_system_activity

        # Identifiers, not names, and no source path. `erase_subject` reaches
        # `Activity` rows only where `target_content_type` is the user model, so
        # anything personal in the metadata of a row targeting something else —
        # this one targets the job — survives an Art. 17 erasure permanently.
        # The pk stays meaningful only while the account exists, which is the
        # property that makes it safe here; the path is recoverable from
        # `job.source_path` on the live row, where deleting the job removes it.
        with with_system_activity(
            "recordings.import",
            interface=Activity.Interface.COMMAND,
            target=job,
            metadata={
                "structure": job.structure,
                "owner_id": owner.pk,
                "reprocess": bool(reprocess),
                "link": job.link,
            },
        ):
            self._run_job_body(job, source_path, pipeline, owner, reprocess, public_source=public_source)

    def _run_job_body(self, job, source_path, pipeline, owner, reprocess: bool, *, public_source: str = "") -> None:
        from recordings.models import ImportJob, ImportJobFile

        edf_files = self._collect_files(source_path, job.structure, link=job.link)
        self._hypnograms: dict[Path, Path] = {}
        if self._modality == PSG:
            edf_files, self._hypnograms, unpaired = pair_hypnograms(edf_files)
            for path in unpaired:
                self.stdout.write(self.style.WARNING(f"  UNPAIRED {path.relative_to(source_path)}"))
            if self._hypnograms:
                self.stdout.write(f"Paired {len(self._hypnograms)} hypnogram(s) with their studies.")
        self.stdout.write(f"Found {len(edf_files)} file(s) to import.")

        # Ensure an ImportJobFile row exists for every discovered file.
        # `bulk_create` deliberately bypasses the audit signal — ImportJobFile
        # is auxiliary progress tracking, not user data, and per-row chain
        # entries here would inflate ObjectChangeLog without analytical
        # benefit. The parent ImportJob row carries the file count via
        # `job.files.count()`, and per-file outcome lands as a signal-driven
        # MODIFY on the ImportJobFile row when its `status` is updated below.
        existing_paths = set(job.files.values_list("relative_path", flat=True))
        new_rows = []
        for p in edf_files:
            rel = str(p.relative_to(source_path))
            if rel not in existing_paths:
                new_rows.append(ImportJobFile(job=job, relative_path=rel))
        if new_rows:
            ImportJobFile.objects.bulk_create(new_rows)

        # Build collection tree once (only for recursive mode).
        collection_map: dict = {}
        if job.structure == ImportJob.Structure.RECURSIVE:
            collection_map = self._build_collection_tree(source_path, edf_files, owner)

        done = skipped = failed = 0

        for job_file in job.files.order_by("pk"):
            if job_file.status == ImportJobFile.Status.DONE and not reprocess:
                skipped += 1
                continue

            abs_path = source_path / job_file.relative_path
            if not abs_path.exists():
                job_file.status = ImportJobFile.Status.FAILED
                job_file.error = "File not found at import time."
                job_file.processed_at = timezone.now()
                job_file.save(update_fields=["status", "error", "processed_at"])
                failed += 1
                self.stdout.write(self.style.WARNING(f"  MISSING  {job_file.relative_path}"))
                continue

            try:
                process = self._link_file if job.link else self._process_file
                recording = process(
                    abs_path, job, source_path, owner, pipeline, collection_map, public_source=public_source
                )
                job_file.status = ImportJobFile.Status.DONE
                job_file.recording = recording
                job_file.error = ""
                job_file.processed_at = timezone.now()
                job_file.save(update_fields=["status", "recording", "error", "processed_at"])
                done += 1
                self.stdout.write(f"  OK       {job_file.relative_path}")
            except ConverterDeclined as exc:
                # A converter registered for an extension other files share, a text file say, met one that is
                # not its format. That is a file the run has no business with, not one that failed.
                job_file.status = ImportJobFile.Status.SKIPPED
                job_file.error = str(exc)
                job_file.processed_at = timezone.now()
                job_file.save(update_fields=["status", "error", "processed_at"])
                skipped += 1
                self.stdout.write(self.style.WARNING(f"  SKIPPED  {job_file.relative_path}: {exc}"))
            except Exception as exc:
                job_file.status = ImportJobFile.Status.FAILED
                job_file.error = str(exc)
                job_file.processed_at = timezone.now()
                job_file.save(update_fields=["status", "error", "processed_at"])
                failed += 1
                self.stdout.write(self.style.ERROR(f"  FAILED   {job_file.relative_path}: {exc}"))
                # The source path is logged deliberately: an operator triaging a failed bulk import
                # needs to know which file to fix, while some filenames may be patient-derived.
                logger.exception("import_recordings: failed to process %s", abs_path)

        job.status = ImportJob.Status.COMPLETED
        job.completed_at = timezone.now()
        job.save(update_fields=["status", "completed_at"])

        self.stdout.write(
            self.style.SUCCESS(f"\nJob {job.pk} complete: {done} imported, {skipped} skipped, {failed} failed.")
        )

    # ------------------------------------------------------------------
    # File discovery
    # ------------------------------------------------------------------

    def _collect_files(self, source_path: Path, structure: str, *, link: bool = False) -> list[Path]:
        """Return the importable files under *source_path*, reporting what was passed over.

        Importable means EDF/BDF plus whatever the converter registry currently handles.
        Resolving that here rather than at import time is what lets a converter registered by
        a project or plugin be seen, since those settings are merged after this module loads.
        A link run takes EDF/BDF only: a converted file is a new file, which cannot be in place.
        """
        from recordings.models import ImportJob
        from recordings.pipelines import converter_extensions

        # What can actually run, not merely what is declared: a converter is a separate
        # program a deployment installs, and registering one without installing it would
        # otherwise collect files that fail one by one.
        usable = converter_extensions(available_only=True)
        declared = converter_extensions()
        handled = _EDF_EXTENSIONS if link else _EDF_EXTENSIONS | usable
        candidates = source_path.iterdir() if structure == ImportJob.Structure.FLAT else source_path.rglob("*")

        files = []
        skipped: Counter[str] = Counter()
        for path in candidates:
            if not path.is_file():
                continue
            suffix = path.suffix.lower()
            if suffix in handled:
                files.append(path)
            elif suffix:
                skipped[suffix] += 1

        if link:
            self._report_skipped_for_link(skipped)
        else:
            self._report_skipped(skipped, declared - usable)
        return sorted(files)

    def _report_skipped_for_link(self, skipped: Counter) -> None:
        if skipped:
            listed = ", ".join(f"{suffix} ({count})" for suffix, count in sorted(skipped.items()))
            self.stdout.write(self.style.WARNING(f"  Skipped, only EDF/BDF can be linked in place: {listed}"))

    def _report_skipped(self, skipped: Counter, uninstalled: set[str]) -> None:
        """Name the extensions that were passed over, so an empty run is never unexplained.

        An operator pointing this command at a tree of an unsupported format would otherwise
        see "0 files" and no reason for it. The two reasons are worth separating because the
        remedies differ: install the converter, or convert the files first. Beyond that no
        attempt is made to guess why an extension is unhandled, since telling "a converter
        could exist for this" from "this is not signal data" would need a hardcoded format
        list, which this command deliberately does not keep.
        """
        if not skipped:
            return
        by_size = sorted(skipped.items(), key=lambda item: (-item[1], item[0]))
        absent = [(suffix, count) for suffix, count in by_size if suffix in uninstalled]
        unknown = [(suffix, count) for suffix, count in by_size if suffix not in uninstalled]
        if absent:
            listed = ", ".join(f"{suffix} ({count})" for suffix, count in absent)
            self.stdout.write(self.style.WARNING(f"  Skipped, the registered converter is not installed: {listed}"))
        if unknown:
            listed = ", ".join(f"{suffix} ({count})" for suffix, count in unknown)
            self.stdout.write(self.style.WARNING(f"  Skipped, no converter registered for the extension: {listed}"))

    # ------------------------------------------------------------------
    # Collection tree
    # ------------------------------------------------------------------

    def _build_collection_tree(self, source_path: Path, edf_files: list[Path], owner) -> dict[Path, object]:
        """Return a mapping of absolute directory path → Collection.

        Collections are created (or reused if they already exist) for every
        directory between ``source_path`` and each EDF file's parent.
        """
        from library.models import Collection

        collection_map: dict[Path, object] = {}

        for abs_path in edf_files:
            rel = abs_path.parent.relative_to(source_path)
            if not rel.parts:
                continue  # file is directly in source_path — no collection needed

            current_abs = source_path
            current_parent = None
            for part in rel.parts:
                current_abs = current_abs / part
                if current_abs in collection_map:
                    current_parent = collection_map[current_abs]
                    continue
                # get_or_create keyed on (author, name, parent, not-deleted).
                # If multiple non-deleted collections with the same name exist
                # under the same parent we reuse the first one found.
                coll = Collection.objects.filter(
                    author=owner,
                    name=part,
                    parent=current_parent,
                    deleted_at__isnull=True,
                ).first()
                if coll is None:
                    coll = Collection.objects.create(
                        author=owner,
                        name=part,
                        parent=current_parent,
                    )
                collection_map[current_abs] = coll
                current_parent = coll

        return collection_map

    # ------------------------------------------------------------------
    # Single-file processing
    # ------------------------------------------------------------------

    def _process_file(
        self,
        abs_path: Path,
        job,
        source_path: Path,
        owner,
        pipeline,
        collection_map: dict,
        *,
        public_source: str = "",
    ):
        from django.conf import settings

        from recordings.metadata import stored_hash_of
        from recordings.models import stored_original_name
        from recordings.processors.edf import process_edf_file

        # Before anything is copied, so that a hypnogram that cannot stand fails the file as it found it.
        hypnogram = self._read_hypnogram(abs_path)

        # ── Compute source file hash ──────────────────────────────────────────
        hasher = hashlib.sha256()
        with abs_path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                hasher.update(chunk)
        file_hash = hasher.hexdigest()

        # ── Pre-conversion (non-EDF formats) ──────────────────────────────────
        import tempfile as _tempfile

        from recordings.pipelines import get_converter

        suffix = abs_path.suffix.lower()
        # source_for_edf is what gets copied to permanent storage; may be
        # replaced by the converted EDF when a converter is registered.
        source_for_edf = abs_path
        original_name_for_db = abs_path.name
        sidecar_data_from_converter: dict | None = None

        if suffix not in _EDF_EXTENSIONS:
            converter = get_converter(suffix)
            if converter is None:
                raise ValueError(f"No converter registered for {suffix!r} files and it is not a native EDF/BDF file.")
            convert_tmp = Path(_tempfile.mkdtemp(prefix="epicurrents_import_convert_"))
            try:
                convert_result = converter(abs_path, convert_tmp)
            except Exception:
                shutil.rmtree(convert_tmp, ignore_errors=True)
                raise

            if isinstance(convert_result, tuple):
                converted_edf, sidecar_data_from_converter = convert_result
            else:
                converted_edf, sidecar_data_from_converter = convert_result, None

            source_for_edf = converted_edf
            suffix = converted_edf.suffix.lower()
            # Rewrite the original name with the EDF extension so filenames
            # shown in the UI are consistent with the stored format.
            original_name_for_db = abs_path.stem + suffix

            # Recompute hash from the converted EDF (this is what gets stored).
            edf_hasher = hashlib.sha256()
            with converted_edf.open("rb") as fh:
                for chunk in iter(lambda: fh.read(65536), b""):
                    edf_hasher.update(chunk)
            file_hash = edf_hasher.hexdigest()

        if self._modality == PSG:
            try:
                ensure_continuous_file(Path(source_for_edf))
            except ModalityError:
                if source_for_edf is not abs_path:
                    shutil.rmtree(convert_tmp, ignore_errors=True)
                raise

        # ── Copy to permanent storage ─────────────────────────────────────────
        # Upper-case hex, as on the upload path: the API resolves a recording by matching the URL hash against
        # this name case-sensitively, so a lower-case name is unreachable on Postgres.
        stored_name = _new_stored_name(suffix)
        storage_root = Path(settings.RECORDINGS_UPLOAD_PATH)
        if not storage_root.is_absolute():
            storage_root = Path(settings.BASE_DIR) / storage_root
        storage_root.mkdir(parents=True, exist_ok=True)
        permanent_path = storage_root / stored_name

        shutil.copy2(str(source_for_edf), str(permanent_path))
        # Normalise file timestamps to epoch 0 for privacy (same as web upload).
        os.utime(str(permanent_path), (0, 0))

        # Clean up conversion temp dir after the copy.
        if source_for_edf != abs_path:
            shutil.rmtree(source_for_edf.parent, ignore_errors=True)

        # ── EDF processing ────────────────────────────────────────────────────
        from recordings.container import detach_footer

        try:
            # A container exported by the viewer: the footer is detached first, as on the upload path.
            footer = detach_footer(permanent_path)
            result = process_edf_file(
                permanent_path,
                strip_annotation_text=pipeline.header.strip_annotation_text,
                modality=self._modality,
                keep_reference=self._modality == PSG,
                channel_map=self._channel_map,
            )
        except Exception:
            permanent_path.unlink(missing_ok=True)
            raise
        # The digest of the file as served, taken after process_edf_file's in-place rewrites.
        stored_hash = stored_hash_of(permanent_path)

        return self._persist_recording(
            abs_path,
            job,
            owner,
            collection_map,
            result=result,
            footer=footer,
            sidecar_data=sidecar_data_from_converter,
            hypnogram=hypnogram,
            public_source=public_source,
            fields={
                "original_name": stored_original_name(original_name_for_db, suffix),
                "stored_name": stored_name,
                "file_extension": suffix,
                "file_size": permanent_path.stat().st_size,
                "file_path": str(permanent_path),
                "file_hash": file_hash,
            },
            stored_hash=stored_hash,
        )

    def _link_file(
        self,
        abs_path: Path,
        job,
        source_path: Path,
        owner,
        pipeline,
        collection_map: dict,
        *,
        public_source: str = "",
    ):
        """Register *abs_path* in place as a linked recording, reading it and never writing it.

        The file is stat'ed before and after it is read, and refused if either look differs: the rows
        are written from what was read, and a file changing underneath would leave them describing
        neither version. ``linked_at`` is taken after the second look, so the serving check, which
        refuses a file modified after it, accepts exactly the bytes that were read.
        """
        from recordings.linked import LinkedSourceError, read_linked_edf, resolve_linked_source
        from recordings.models import Recording, stored_original_name

        resolved = resolve_linked_source(abs_path)
        if str(resolved) in self._already_linked():
            raise LinkedSourceError(f"{resolved} is already linked.")
        if self._modality == PSG:
            ensure_continuous_file(resolved)
        hypnogram = self._read_hypnogram(abs_path)
        before = resolved.stat()
        data = resolved.read_bytes()
        # The bytes are served unaltered, so the digest of the source is also the digest of the stored file.
        digest = hashlib.sha256(data).hexdigest()
        result = read_linked_edf(resolved, data, modality=self._modality, keep_reference=self._modality == PSG)
        del data
        after = resolved.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise LinkedSourceError(f"{resolved} changed while it was being read.")
        linked_at = timezone.now()
        if after.st_mtime > linked_at.timestamp():
            # Served only while not modified after linked_at, so a file dated in the future would be refused
            # on every read; refusing it here says why while the operator is watching.
            raise LinkedSourceError(f"{resolved} has a modification time in the future; it would never be served.")

        suffix = resolved.suffix.lower()
        recording = self._persist_recording(
            abs_path,
            job,
            owner,
            collection_map,
            result=result,
            footer=None,
            sidecar_data=None,
            hypnogram=hypnogram,
            public_source=public_source,
            fields={
                "original_name": stored_original_name(resolved.name, suffix),
                "stored_name": _new_stored_name(suffix),
                "file_extension": suffix,
                "file_size": after.st_size,
                "file_path": str(resolved),
                "file_hash": digest,
                "storage": Recording.Storage.LINKED,
                "linked_at": linked_at,
            },
            stored_hash=digest,
        )
        self._already_linked().add(str(resolved))
        return recording

    def _read_hypnogram(self, abs_path: Path) -> list[dict] | None:
        """The scoring of the hypnogram paired with the study at *abs_path*, read while its raw header is at hand."""
        path = self._hypnograms.get(abs_path)
        if path is None:
            return None
        with abs_path.open("rb") as handle:
            block = read_header_block(handle)
        return read_hypnogram(path.read_bytes(), block)

    def _already_linked(self) -> set[str]:
        """The paths of the active linked recordings, read once per run and kept current as the run links more.

        One query rather than one per file: an archive large enough to need linking would otherwise scan the
        recordings table once for every file in it.
        """
        from recordings.models import Recording

        if getattr(self, "_linked_paths", None) is None:
            self._linked_paths = set(
                Recording.objects.filter(storage=Recording.Storage.LINKED, deleted_at__isnull=True).values_list(
                    "file_path", flat=True
                )
            )
        return self._linked_paths

    def _persist_recording(
        self,
        abs_path: Path,
        job,
        owner,
        collection_map: dict,
        *,
        result,
        footer,
        sidecar_data,
        hypnogram: list[dict] | None = None,
        public_source: str,
        fields: dict,
        stored_hash: str,
    ):
        """Write the rows for one processed file, atomically: the recording, its metadata and annotations, the
        owner's access right, the preservation copy of a managed file, the sidecar and the collection membership.
        """
        from django.contrib.contenttypes.models import ContentType

        from activity.audit import serialize_instance
        from annotations.models import Annotation
        from epicurrents.models import AccessRight
        from epicurrents.system_user import get_system_user
        from library.models import CollectionItem
        from recordings.container import footer_carries_events, save_viewer_sidecar
        from recordings.converters.sidecar import save_sidecar_events, sidecar_carries_events
        from recordings.models import ImportJob, Recording
        from recordings.tasks import (
            _annotation_hash,
            _determine_modality,
            _save_edf_results,
            _write_final_recording_transition,
        )

        file_hash = fields["file_hash"]
        with transaction.atomic():
            recording = Recording.objects.create(
                author=owner,
                public_source=public_source,
                modality=self._modality,
                pending_scoring=hypnogram,
                status=Recording.Status.PROCESSING,
                **fields,
            )

            _save_edf_results(
                recording,
                result,
                events_from_sidecar=sidecar_carries_events(sidecar_data) or footer_carries_events(footer),
            )
            if footer is not None:
                try:
                    save_viewer_sidecar(recording, footer)
                except ValueError as exc:
                    # Source path logged deliberately; see the failure log in handle().
                    logger.warning("import_recordings: footer rows of %s not saved: %s", abs_path, exc)

            if sidecar_data is not None:
                try:
                    save_sidecar_events(recording, sidecar_data)
                except Exception as exc:
                    # Source path logged deliberately; see the failure log in handle().
                    logger.warning(
                        "import_recordings: failed to save sidecar events for %s: %s",
                        abs_path,
                        exc,
                    )

            # Compute content_hash (mirrors process_recording task logic).
            modality = self._modality or _determine_modality(result.signal_infos)
            recording.status = Recording.Status.READY
            recording.modality = modality
            payload = serialize_instance(recording)
            combined = hashlib.sha256()
            combined.update(file_hash.encode("utf-8"))
            combined.update(json.dumps(payload, sort_keys=True).encode("utf-8"))
            content_hash = combined.hexdigest()

            # Shared helper handles bulk-update + DB-state before_state
            # capture + record_modify_change with SignalInfo digest.
            _write_final_recording_transition(
                recording=recording,
                update_fields={
                    "status": Recording.Status.READY,
                    "content_hash": content_hash,
                    "stored_hash": stored_hash,
                    "modality": modality,
                },
                channel_map=self._channel_map,
            )

            # AccessRight — owner gets full access.
            recording_ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
            AccessRight.objects.create(
                content_type=recording_ct,
                object_id=str(recording.pk),
                access_giver=owner,
                access_target=owner,
                can_read=True,
                can_write=True,
                can_share=True,
            )

            # ── Preserve original (mode "all") ────────────────────────────
            # Imports never reach the FAILED-status path — EDF parse errors
            # re-raise above and the row is never persisted — so only mode
            # ``"all"`` needs to write here. Source is the as-uploaded
            # file at ``abs_path``. When a converter has run, the
            # recording's ``original_name`` was rewritten to the converted
            # extension; pass the actual source filename via
            # ``original_name_override`` so the preserved file is stored
            # under its true name and the manifest records the as-uploaded
            # identity. A linked file is not copied: it is the original,
            # held by the operator, and duplicating it is what linking avoids.
            from recordings.preservation import (
                REASON_ALL,
                should_preserve_original,
                write_original,
            )

            if recording.storage == Recording.Storage.MANAGED and should_preserve_original():
                write_original(
                    recording,
                    abs_path,
                    reason=REASON_ALL,
                    original_name_override=abs_path.name,
                )

            # Sidecar JSON — stored as "Import annotations" Annotation.
            sidecar_path = abs_path.parent / (abs_path.name + ".json")
            if sidecar_path.exists():
                try:
                    sidecar_content = json.loads(sidecar_path.read_text(encoding="utf-8"))
                    Annotation.objects.create(
                        author=get_system_user(),
                        name="Import annotations",
                        target_content_type=recording_ct,
                        target_object_id=str(recording.pk),
                        object_hash=_annotation_hash(recording, "import-annotations"),
                        content=sidecar_content,
                    )
                except Exception as exc:
                    # Source path logged deliberately; see the failure log in handle().
                    logger.warning(
                        "import_recordings: ignoring bad sidecar for %s: %s",
                        abs_path,
                        exc,
                    )

            # Collection membership.
            if job.structure == ImportJob.Structure.RECURSIVE:
                collection = collection_map.get(abs_path.parent)
                if collection is not None:
                    CollectionItem.objects.get_or_create(
                        collection=collection,
                        content_type=recording_ct,
                        object_id=str(recording.pk),
                    )

        return recording
