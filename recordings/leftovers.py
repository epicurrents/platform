"""Files an ingest leaves behind when its worker is killed, and the names they go by.

An ingest moves the upload into ``RECORDINGS_UPLOAD_PATH`` under the recording's ``stored_name``, may convert it to a
second file beside it and may write a third while rewriting, and only its last step puts the final path on the row. A
worker killed in between (out of memory, a container stopped) runs no cleanup, so the row names a staging file that is
gone while the bytes as uploaded, patient header included, lie in permanent storage.

:func:`working_files` names every such file from the row, for the paths that delete a recording. :func:`stray_files`
finds those whose row is already gone, for the ``sweep_recording_files`` command. :func:`sweep_ingest_scratch` clears
what a killed worker left in the temporary directory.
"""

import logging
import re
import shutil
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

from django.conf import settings

logger = logging.getLogger(__name__)

PARTIAL_SUFFIX = ".tmp"
CONVERT_PREFIX = "epicurrents_convert_"
IMPORT_CONVERT_PREFIX = "epicurrents_import_convert_"

#: What a converter's output is stored as.
_CONVERTED_SUFFIXES = (".edf", ".bdf")
#: The random token of a stored name. Only a name of this form is certain not to share its stem with another recording.
_TOKEN = re.compile(r"[0-9A-Fa-f]{32}")
#: Longer than any conversion runs.
_SCRATCH_MAX_AGE_SECONDS = 24 * 3600


def upload_root() -> Path:
    """Return ``RECORDINGS_UPLOAD_PATH``, taken from the project directory when it is relative."""
    root = Path(settings.RECORDINGS_UPLOAD_PATH)
    return root if root.is_absolute() else Path(settings.BASE_DIR) / root


def working_files(stored_name: str, *, source_extension: str = "") -> list[Path]:
    """Return the paths an ingest of *stored_name* may have written in permanent storage, whether they exist or not.

    The row is renamed once a conversion has succeeded, so a caller that knows the extension the file was uploaded with
    passes it as *source_extension*.
    """
    if not stored_name or Path(stored_name).name != stored_name:
        return []
    stem = Path(stored_name).stem
    names = [stored_name]
    if _TOKEN.fullmatch(stem):
        names += [stem + suffix for suffix in (*_CONVERTED_SUFFIXES, source_extension) if suffix]
    names = list(dict.fromkeys(names))
    root = upload_root()
    return [root / name for name in (*names, *(name + PARTIAL_SUFFIX for name in names))]


def _last_touched(path: Path) -> float:
    """When *path* was written or put where it is. A copy or a move keeps the source's modification time."""
    stat = path.stat()
    return max(stat.st_mtime, stat.st_ctime)


def stray_files(*, min_age_hours: float) -> Iterator[Path]:
    """Yield the files directly in permanent storage that carry a platform-made name no recording accounts for.

    A file counts as accounted for when it is one a row's deletion would remove (:func:`working_files`).
    Files written within *min_age_hours* are left out, since an import writes the file before the row.
    """
    from recordings.models import Recording

    root = upload_root()
    if not root.is_dir():
        return
    threshold = time.time() - min_age_hours * 3600
    # The files first: a recording made while this runs is then in the rows read after it.
    files = []
    for entry in root.iterdir():
        try:
            if (
                _TOKEN.fullmatch(entry.name.split(".", 1)[0])
                and entry.is_file()
                and not entry.is_symlink()
                and _last_touched(entry) < threshold
            ):
                files.append(entry)
        except OSError:
            continue
    known = set()
    for stored_name, extension in Recording.objects.values_list("stored_name", "file_extension").iterator():
        known.update(path.name for path in working_files(stored_name, source_extension=extension))
    yield from (entry for entry in sorted(files) if entry.name not in known)


def sweep_ingest_scratch() -> int:
    """Remove conversion directories and preservation stashes over a day old from the temporary directory.

    Both hold recordings as uploaded, and are otherwise removed only by the process that made them. Returns how many
    were removed. Each container has a temporary directory of its own, so this reaches the one it runs in.
    """
    from recordings.preservation import stash_dir

    scratch = Path(tempfile.gettempdir())
    entries = [*scratch.glob(f"{CONVERT_PREFIX}*"), *scratch.glob(f"{IMPORT_CONVERT_PREFIX}*")]
    if stash_dir().is_dir():
        entries += stash_dir().iterdir()
    threshold = time.time() - _SCRATCH_MAX_AGE_SECONDS
    removed = 0
    for entry in entries:
        try:
            if entry.is_symlink() or _last_touched(entry) >= threshold:
                continue
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink()
            removed += 1
        except OSError as exc:
            logger.warning("sweep_ingest_scratch: could not remove an entry: %s", type(exc).__name__)
    if removed:
        logger.info("sweep_ingest_scratch: removed %d leftover(s)", removed)
    return removed
