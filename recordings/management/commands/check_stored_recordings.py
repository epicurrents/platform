"""Re-read every stored EDF/BDF file and report what an older de-identification pass left in it.

Passes up to version 10 trusted the header's own claims about annotation text (finding S-H2): a file whose length
disagreed with its header kept the records past the count and the bytes after the last one, a plain EDF's annotation
signal and every annotation signal under a label other than the format's exact one were never stripped, and the
record said ``annotation_text_preserved = False`` all the same. ``deidentification_report`` reads the record, which is
why it cannot find these files; this command reads the bytes.

For each recording with a stored EDF or BDF file it reports, by the recording's URL hash:

- ``layout``: the file's length disagrees with its header. De-identifying readers are refused such a file now
  (``recording_layout_mismatch``), and raw readers receive the extra bytes.
- ``text``: an annotation signal holds more than timekeeping although the stored record says the text was removed.
- ``unnamed``: a signal stored as samples carries annotation lists, which no pass reads as annotations.
- ``times``: the file's modification time is not the epoch, which the proxy offload serves as ``Last-Modified``.
  Not checked for a linked file, whose times are the operator's and which the command never touches.

Linked recordings are read too, for ``layout`` and ``unnamed`` only: their text is the source's own, removed on the
wire for de-identifying readers. A missing file is reported and skipped.

The command changes nothing except, with ``--reset-file-times``, the access and modification times of the stored
files it reads, which it sets to the epoch. That writes no row, so it opens no audited scope. A file reported for
anything else needs the author: re-uploading it runs the current pass, which strips the text or refuses the file.

Usage::

    python manage.py check_stored_recordings
    python manage.py check_stored_recordings --format json
    python manage.py check_stored_recordings --reset-file-times
"""

from __future__ import annotations

import json
import mmap
from pathlib import Path

from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand

from recordings.metadata import settle_file_times
from recordings.models import Recording, RecordingMeta
from recordings.processors.edf import (
    EdfParseError,
    annotation_text_remains,
    parse_edf_header,
    parse_signal_infos,
    record_layout_error,
    unnamed_annotation_signals,
)

_EDF_EXTENSIONS = (".edf", ".bdf")


def check_file(path: Path, *, linked: bool, text_recorded: bool) -> list[str]:
    """The problems the stored file at *path* has, as the report names them.

    *text_recorded* is the stored ``annotation_text_preserved`` flag: text in a file whose record says so is not a
    finding. *linked* leaves out the text and times checks, since a linked file is never rewritten. A file whose
    header does not parse, an empty one included, is a ``layout`` finding and nothing more.
    """
    problems: list[str] = []
    size = path.stat().st_size
    with path.open("rb") as handle:
        head = handle.read(256)
        try:
            header = parse_edf_header(head)
            handle.seek(0)
            raw_header = handle.read(256 * (1 + max(header.signal_count, 0)))
            signal_infos = parse_signal_infos(raw_header, header)
        except (EdfParseError, IndexError, ValueError):
            return ["layout"]
    if record_layout_error(header, size) is not None:
        problems.append("layout")
    elif size:
        with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
            if unnamed_annotation_signals(data, header, signal_infos):
                problems.append("unnamed")
    if not linked and not text_recorded and annotation_text_remains(path, header, signal_infos):
        problems.append("text")
    if not linked and path.stat().st_mtime != 0:
        problems.append("times")
    return problems


class Command(BaseCommand):
    help = "Re-read stored EDF/BDF files and report annotation text, length mismatches and file times."

    def add_arguments(self, parser):
        parser.add_argument("--format", choices=("text", "json"), default="text", help="Output format.")
        parser.add_argument(
            "--reset-file-times",
            action="store_true",
            help="Set the access and modification times of every stored file read to the epoch.",
        )

    def handle(self, *args, **options):
        recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
        flagged = set(
            RecordingMeta.objects.filter(content_type=recording_ct, annotation_text_preserved=True).values_list(
                "object_id", flat=True
            )
        )
        rows = []
        missing = 0
        reset = 0
        recordings = Recording.objects.filter(deleted_at__isnull=True).order_by("pk")
        for recording in recordings.iterator(chunk_size=200):
            if (recording.file_extension or "").lower() not in _EDF_EXTENSIONS:
                continue
            path = Path(recording.file_path)
            if not path.is_file():
                missing += 1
                continue
            linked = recording.storage == Recording.Storage.LINKED
            problems = check_file(path, linked=linked, text_recorded=str(recording.pk) in flagged)
            if "times" in problems and options["reset_file_times"] and not linked:
                settle_file_times(path)
                problems.remove("times")
                reset += 1
            if problems:
                rows.append({"recording": Path(recording.stored_name).stem, "problems": problems})

        if options["format"] == "json":
            self.stdout.write(json.dumps({"recordings": rows, "missing": missing, "reset": reset}, indent=2))
            return
        for row in rows:
            self.stdout.write(f"{row['recording']}  {', '.join(row['problems'])}")
        self.stdout.write(f"{len(rows)} recording(s) with findings; {missing} without a file on disk; {reset} reset.")
