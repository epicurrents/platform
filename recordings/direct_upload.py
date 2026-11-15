"""Closing the direct upload route: what the upload endpoint accepts when ``RECORDINGS_DIRECT_UPLOAD`` is off.

⚠️ LOAD-BEARING — the closed direct upload route.
A deployment that turns the setting off states that its upload endpoint takes no file with identification in its
header and no format the platform would have to convert. Every check in :func:`prepared_violations` and
:func:`upload_violations`, the handler's refusal to pass on a part whose header has not passed, and the allowance
registry answering ``False`` by default are what make that true. Each fails silently: a dropped check, a handler that
passes bytes on before the verdict, or an allowance that widens, and the endpoint stages what the deployment said it
refuses, with a 202 and nothing in any log. Contract tests are in ``recordings/tests/test_direct_upload.py``
(``TestPreparedCheck`` pins the checks against the submission gate's, ``TestHandler`` that a refused part opens no
file, ``TestEndpoint`` the refusal writing no row and no file with the middleware in place, ``TestAllowance`` the
default and the audit mark).

With the setting on, the default, the upload endpoint takes any file the platform can ingest and prepares it itself:
the de-identifier blanks the header, a converter turns a vendor format into EDF, a channel map renames a source's
labels. The bytes as sent are on the staging volume before any of that runs, and a file that fails ingest stays there
as a FAILED recording until purge. A deployment whose position is that no identification reaches it needs that to be
something the software refuses and not something its users are asked not to do.

With the setting off the endpoint accepts only a file the viewer prepared:

- an EDF or BDF file with at least one signal whose identification fields hold what the platform's own de-identifier
  writes, with no annotation channel, blank transducer and per-signal reserved fields, a known unit, prefiltering
  in the de-identifier's form and one-second records:
  :func:`recordings.submissions.validate_file` under a profile that sets no values, so the two gates share every
  header check and cannot drift apart. The fixed header's reserved field holds a format marker and nothing else,
  and every channel label is one the platform resolves to a stored name, or ``MISC_<n>``;
- the same file as the viewer's export container, with a footer of the length the marker states that parses as the
  viewer's sidecar.

A format that needs a converter, a channel map, a hypnogram and ``preserve_annotations`` are each work the platform
would do on bytes nobody prepared, and are refused. A further stored format declares its own check with
:func:`register_prepared_check`.

**What is written when.** The header check runs while the body is still arriving. :class:`PreparedUploadMiddleware`
installs :class:`PreparedUploadHandler` as the only upload handler on the route: it holds the header in memory and
passes the part on to a temporary file only once the header has passed, so a file whose header fails is written
nowhere. A file whose header passes and whose length or footer does not is refused before it is staged, and its
temporary file goes with the request. The view runs the same checks itself when the request carries no verdict from
the handler, so a request that reached it some other way is held to the same rule, though Django's own handlers may
by then have written a temporary file.

**What the checks do not read.** A label that resolves may still be spelled the source's way (``EEG Fp1-A1``
for ``Fp1``), which the ingest pass rewrites; no header field is left that takes free text. Sample bytes are not
inspected. The labels a user types (``display_name``) are covered
by the text-hygiene warning, and a container's events are read by ingest under the deployment's discard settings.

**Who is outside it.** A project's own upload routes carry their own gates. The operator's ``import_recordings``
runs on the host with files the operator already holds. And a deployment may let named accounts keep the direct
route with :func:`register_direct_upload_allowance`: with no allowance registered nobody has it, and an upload made
under one says so in its audit row.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.files.uploadedfile import InMemoryUploadedFile, TemporaryUploadedFile
from django.core.files.uploadhandler import FileUploadHandler

from recordings.submissions import IngestProfile, Violation

logger = logging.getLogger(__name__)

#: The upload route, as mounted in ``epicurrents/urls.py`` (``/recordings/api/v1/``).
UPLOAD_PATH = re.compile(r"^/recordings/api/v1/upload/?$")

#: The multipart field carrying the recording. Every other file part is refused with the route closed.
RECORDING_FIELD = "file"

#: The attribute on the request under which the handler leaves each file part's violations, by field name.
VERDICT_ATTRIBUTE = "prepared_upload_verdicts"

_FIXED_HEADER = 256
_SIGNAL_HEADER = 256
_RESERVED = slice(192, 236)

# What the fixed header's reserved field may say besides the container marker, which is read separately.
_RESERVED_FORMATS = frozenset({"", "EDF+C", "EDF+D", "BDF+C", "BDF+D", "24BIT"})

# The name ingest gives a channel whose label resolves to nothing.
_PLACEHOLDER_LABEL = re.compile(r"^MISC_\d+$")

# A profile that sets no values: the gate's checks that hold for every prepared file, and none of a pool's.
_BARE_PROFILE = IngestProfile(key="recordings.direct-upload")

#: A prepared-file check: the bytes of the file's header and the file's total size, or ``None`` while the size is not
#: known, answered with the violations.
PreparedCheck = Callable[[bytes, "int | None"], list[Violation]]

#: How long a format's header is, read from its first bytes, or ``None`` when they are not that format's.
HeaderLength = Callable[[bytes], "int | None"]


@dataclass(frozen=True)
class PreparedFormat:
    """One stored format the closed route accepts: how much of a file is its header, and what the header must say.

    ``first_bytes`` is how many leading bytes ``header_length`` needs to answer. ``check`` then receives exactly the
    header, once with the size ``None`` before anything is written and again with the size once the body has
    arrived. ``check_tail`` receives the uploaded file after both passed, for what lies past the header.
    """

    first_bytes: int
    header_length: HeaderLength
    check: PreparedCheck
    check_tail: Callable[[bytes, Any], list[Violation]] | None = None


_FORMATS: dict[str, PreparedFormat] = {}
_ALLOWANCES: list[Callable[[Any], bool]] = []


def direct_upload_enabled() -> bool:
    """Whether the upload endpoint takes files the platform has to prepare itself."""
    return bool(getattr(settings, "RECORDINGS_DIRECT_UPLOAD", True))


def register_direct_upload_allowance(predicate: Callable[[Any], bool]) -> None:
    """Let the accounts *predicate* answers true for keep the direct route on a deployment that closes it.

    Called from a project's ``AppConfig.ready()``. The predicate receives an authenticated user. Several may be
    registered and any one allowing is enough; one that raises allows nobody.
    """
    _ALLOWANCES.append(predicate)


def reset_direct_upload_allowances() -> None:
    """Forget every registered allowance. For tests."""
    _ALLOWANCES.clear()


def direct_upload_allowed(user: Any) -> bool:
    """Whether *user* may send a file the platform prepares: the route is open, or an allowance names them."""
    if direct_upload_enabled():
        return True
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    for predicate in _ALLOWANCES:
        try:
            if predicate(user):
                return True
        except Exception as exc:
            # The type only: a message can quote the account it choked on.
            logger.error("direct upload: an allowance raised %s", type(exc).__name__)
    return False


def register_prepared_check(
    extension: str,
    check: PreparedCheck,
    *,
    header_length: HeaderLength,
    first_bytes: int,
    check_tail: Callable[[bytes, Any], list[Violation]] | None = None,
) -> None:
    """Declare what a prepared file of *extension* looks like, for a format the platform stores without converting.

    See :class:`PreparedFormat` for the arguments. The handler and the view both size and check a header through
    the registration, so a format is accepted or refused the same way on either path.
    """
    _FORMATS[extension.lower()] = PreparedFormat(first_bytes, header_length, check, check_tail)


def prepared_extensions() -> tuple[str, ...]:
    """The extensions a prepared file may have with the route closed."""
    return tuple(sorted(_FORMATS))


def header_length(first: bytes) -> int | None:
    """How many bytes the header of an EDF or BDF file takes, read from its fixed header, or ``None`` when *first*
    is not one. The signal count field is four characters wide, which bounds the answer at about 2.5 MB."""
    if len(first) < _FIXED_HEADER:
        return None
    try:
        signal_count = int(first[252:256].decode("ascii").strip())
    except ValueError:
        return None
    if signal_count < 0:
        return None
    return _FIXED_HEADER + signal_count * _SIGNAL_HEADER


def _edf_violations(head: bytes, total_size: int | None) -> list[Violation]:
    """The gate's file checks on an EDF or BDF header, and the file's length against it once the length is known."""
    from recordings.container import read_container_marker
    from recordings.processors.edf import EdfParseError, parse_edf_header, parse_signal_infos
    from recordings.submissions import validate_file

    # The gate compares the header's length with the bytes it was given; here those are the header alone, and the
    # length is checked below against the size the body turned out to have.
    violations = [v for v in validate_file(_BARE_PROFILE, head) if v.code != "truncated"]
    if violations:
        return violations
    try:
        header = parse_edf_header(head)
        # Fills in the size of a data record, which the fixed header does not state.
        parse_signal_infos(head, header)
    except EdfParseError as exc:
        return [Violation("format", f"Not an EDF or BDF file: {exc}")]
    if header.signal_count < 1:
        # A header with no signals describes no data, so any byte after it would be unaccounted for.
        return [Violation("format", "The file declares no signals.")]
    for index, signal in enumerate(header.signal_infos):
        # Sixteen bytes of the source's naming. A pool's profile pins the channel set; here a label has to be
        # one the platform resolves whole to a name it stores, or the placeholder ingest gives the rest,
        # which says nothing but that the channel is unnamed.
        if not (signal.canonical_label or _PLACEHOLDER_LABEL.match(signal.label.strip())):
            return [
                Violation(
                    "label",
                    f"Channel {index + 1} has a label the platform does not store; rename it MISC_<n> or leave "
                    "the channel out of the export.",
                )
            ]
    marker = read_container_marker(head)
    reserved = head[_RESERVED].decode("ascii", errors="replace").strip()
    if marker is None and reserved not in _RESERVED_FORMATS:
        # Forty-four bytes the format gives to a marker; anything else in them is somebody's text.
        return [Violation("header_reserved", "The header's reserved field holds something other than a format marker.")]
    if total_size is None:
        return []
    expected = header.header_record_bytes + header.record_byte_size * header.data_record_count
    if marker is None:
        if header.data_record_count < 0 or expected != total_size:
            return [Violation("truncated", "The file length does not match its header.")]
        return []
    _plain, total, kib = marker
    if kib < 1 or total != expected or total + kib * 1024 != total_size:
        return [Violation("container", "The container's marker does not match the file's length.")]
    return []


def _edf_tail_violations(head: bytes, file: Any) -> list[Violation]:
    """A container's footer must be the viewer's sidecar: bytes that are not would fail ingest and stay staged."""
    from recordings.container import check_viewer_sidecar, read_container_marker
    from recordings.submissions import parse_sidecar

    marker = read_container_marker(head)
    if marker is None:
        return []
    _plain, total, kib = marker
    file.seek(total)
    raw = file.read(kib * 1024).rstrip(b"\x00")
    file.seek(0)
    refusal = [Violation("container", "The container's footer is not the viewer's sidecar.")]
    try:
        document = parse_sidecar(raw)
        if isinstance(document, dict):
            check_viewer_sidecar(document)
            return []
    except (ValueError, RecursionError):
        pass
    return refusal


for _extension_name in (".edf", ".bdf"):
    register_prepared_check(
        _extension_name,
        _edf_violations,
        header_length=header_length,
        first_bytes=_FIXED_HEADER,
        check_tail=_edf_tail_violations,
    )


def _unprepared_format(extension: str) -> list[Violation]:
    return [
        Violation(
            "direct_upload",
            f"This deployment accepts only files prepared in the viewer ({', '.join(prepared_extensions())}); "
            f"a {extension or 'file without an extension'} would have to be converted on the platform.",
        )
    ]


def prepared_violations(extension: str, head: bytes, total_size: int | None) -> list[Violation]:
    """Why a file of *extension* with header *head* is not one the viewer prepared. Empty means it is.

    *total_size* is ``None`` before the body has arrived, which leaves the length unchecked.
    """
    registered = _FORMATS.get(extension.lower())
    if registered is None:
        return _unprepared_format(extension.lower())
    return list(registered.check(head, total_size))


def _extension(name: str | None) -> str:
    """The lower-cased suffix of an uploaded file's name, derived as the upload endpoint derives the one it stores."""
    return Path(name or "").suffix.lower()


def read_head(file: Any, extension: str) -> bytes | None:
    """The header bytes of an uploaded *file* of a registered *extension*, leaving it at its start, or ``None`` when
    the file ends before its header does or does not begin as its format does."""
    registered = _FORMATS[extension]
    file.seek(0)
    first = file.read(registered.first_bytes)
    wanted = registered.header_length(first) if len(first) >= registered.first_bytes else None
    head = None
    if wanted is not None:
        head = first + file.read(max(0, wanted - len(first)))
        head = head[:wanted] if len(head) >= wanted else None
    file.seek(0)
    return head


_UNREADABLE = "The file is too short to hold its header, or does not begin as its format does."


class PreparedUploadHandler(FileUploadHandler):
    """Hold a recording part's header in memory and let the part through only once the header has passed.

    The only handler installed on the upload route for a caller without the direct route. Until the header is
    complete and checked nothing is written; after it passes, the part goes to a temporary file as any large upload
    does. A part that fails, and every file part other than the recording, is discarded as it arrives and handed to
    the view empty. The violations of each part are left on the request under :data:`VERDICT_ATTRIBUTE`.
    """

    def __init__(self, request=None):
        super().__init__(request)
        self.verdicts: dict[str, list[Violation]] = {}
        if request is not None:
            setattr(request, VERDICT_ATTRIBUTE, self.verdicts)
        self._head = bytearray()
        self._format: PreparedFormat | None = None
        self._wanted: int | None = None
        self._file: TemporaryUploadedFile | None = None
        self._refused: list[Violation] | None = None

    def new_file(self, *args, **kwargs):
        super().new_file(*args, **kwargs)
        self._head = bytearray()
        self._wanted = None
        self._file = None
        self._refused = None
        extension = _extension(self.file_name)
        self._format = _FORMATS.get(extension)
        if self.field_name != RECORDING_FIELD:
            self._refused = [
                Violation("direct_upload", "This deployment accepts a prepared recording and no other file with it.")
            ]
        elif self._format is None:
            self._refused = _unprepared_format(extension)

    def _decide(self, *, final: bool) -> None:
        """Check the header once enough of it has arrived, or refuse a part that ended before it did."""
        registered = self._format
        if self._wanted is None and len(self._head) >= registered.first_bytes:
            self._wanted = registered.header_length(bytes(self._head[: registered.first_bytes]))
            if self._wanted is None:
                self._refuse([Violation("format", _UNREADABLE)])
                return
        if self._wanted is None or len(self._head) < self._wanted:
            if final:
                self._refuse([Violation("format", _UNREADABLE)])
            return
        violations = list(registered.check(bytes(self._head[: self._wanted]), None))
        if violations:
            self._refuse(violations)
            return
        self._file = TemporaryUploadedFile(self.file_name, self.content_type, 0, self.charset, self.content_type_extra)
        self._file.write(bytes(self._head))
        self._head = bytearray()

    def _refuse(self, violations: list[Violation]) -> None:
        self._refused = violations
        self._head = bytearray()

    def receive_data_chunk(self, raw_data, start):
        if self._refused is not None:
            return
        if self._file is not None:
            self._file.write(raw_data)
            return
        self._head += raw_data
        self._decide(final=False)

    def file_complete(self, file_size):
        if self._file is None and self._refused is None:
            self._decide(final=True)
        self.verdicts[self.field_name] = list(self._refused or [])
        if self._file is None:
            return InMemoryUploadedFile(
                file=BytesIO(),
                field_name=self.field_name,
                name=self.file_name,
                content_type=self.content_type,
                size=0,
                charset=self.charset,
                content_type_extra=self.content_type_extra,
            )
        self._file.seek(0)
        self._file.size = file_size
        return self._file

    def upload_interrupted(self):
        if self._file is not None:
            self._file.close()
            self._file = None


class PreparedUploadMiddleware:
    """Install the header-checking handler on the upload route for a caller without the direct route."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if (
            request.method == "POST"
            and UPLOAD_PATH.match(request.path_info or "")
            and not direct_upload_allowed(getattr(request, "user", None))
        ):
            request.upload_handlers = [PreparedUploadHandler(request)]
        return self.get_response(request)


def held_to_prepared_files(request, user: Any) -> bool:
    """Whether this upload is checked as a prepared file: the caller lacks the direct route, or the handler already
    judged the request's parts, in which case its verdict stands whatever the caller may do."""
    return isinstance(getattr(request, VERDICT_ATTRIBUTE, None), dict) or not direct_upload_allowed(user)


def upload_violations(
    request, file, *, hypnogram_given: bool, channel_map: str | None, preserve_annotations: bool
) -> list[Violation]:
    """Everything that makes this upload one the closed route refuses. Empty means it may be staged.

    The handler's verdict on the recording part is used where the request carries one; otherwise the header is read
    from *file* here, so the rule does not depend on the middleware having run.
    """
    violations: list[Violation] = []
    if hypnogram_given:
        violations.append(
            Violation("direct_upload", "A hypnogram is read and aligned on the platform, which this deployment closes.")
        )
    if channel_map:
        violations.append(
            Violation("direct_upload", "A channel map renames labels on the platform, which this deployment closes.")
        )
    if preserve_annotations:
        violations.append(Violation("direct_upload", "A prepared file carries no annotation text to preserve."))

    extension = _extension(file.name)
    registered = _FORMATS.get(extension)
    verdicts = getattr(request, VERDICT_ATTRIBUTE, None)
    if isinstance(verdicts, dict) and verdicts.get(RECORDING_FIELD):
        return violations + list(verdicts[RECORDING_FIELD])
    if registered is None:
        return violations + _unprepared_format(extension)
    head = read_head(file, extension)
    if head is None:
        return [*violations, Violation("format", _UNREADABLE)]
    # The header again with the size, which is the first time the length can be held against it.
    file_violations = list(registered.check(head, file.size))
    if not file_violations and registered.check_tail is not None:
        file_violations = list(registered.check_tail(head, file))
    return violations + file_violations
