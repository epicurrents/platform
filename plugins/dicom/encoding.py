"""Whether a DICOM file is written in one VR encoding throughout, so that pydicom reads what the file says.

An element header is a tag and a length, with a VR between them in explicit VR. pydicom settles which of the two a
dataset is in by its first element. An element written the other way is then misread without an error: ``PN`` and a
length read as one 32-bit length name half a megabyte, and the element takes the attributes behind it into its value.
The de-identification pass acts on elements, so a name taken into a value the pass keeps would be stored as uploaded.
:func:`check_encoding` walks the headers and refuses such a file.

One change of encoding is allowed, because pydicom follows it: a sequence item of an explicit VR dataset may be in
implicit VR as a whole.
"""

import io
import struct
import zlib
from typing import BinaryIO

from pydicom.datadict import dictionary_VR
from pydicom.uid import DeflatedExplicitVRLittleEndian, ExplicitVRBigEndian
from pydicom.valuerep import EXPLICIT_VR_LENGTH_16, EXPLICIT_VR_LENGTH_32

from plugins.dicom.reading import CHUNK, MAX_ITEMS, HeaderTooLargeError

PIXEL_DATA_TAGS = frozenset({0x7FE00008, 0x7FE00009, 0x7FE00010})

_ITEM = 0xFFFEE000
_ITEM_END = 0xFFFEE00D
_SEQUENCE_END = 0xFFFEE0DD
_UNDEFINED = 0xFFFFFFFF

_LONG_VRS = frozenset(str(vr).encode() for vr in EXPLICIT_VR_LENGTH_32)
_VRS = _LONG_VRS | frozenset(str(vr).encode() for vr in EXPLICIT_VR_LENGTH_16)


class MixedEncodingError(ValueError):
    """Raised for a file whose elements cannot all be read in the encoding its first one is in."""

    def __init__(self):
        super().__init__(
            "The file mixes two ways of writing DICOM attributes (explicit and implicit VR) or has a damaged header, "
            "so it cannot be read reliably. Export it again from its source."
        )


def _is_sequence(tag: int) -> bool:
    try:
        return dictionary_VR(tag) == "SQ"
    except KeyError:
        return False


class _Walk:
    """One walk over the element headers of *stream*, whose dataset ends at *size*.

    Values are skipped, never read. Every method takes the position it starts at and returns the one it ends at.
    """

    def __init__(self, stream: BinaryIO, size: int, little_endian: bool, limit: int | None):
        self.stream, self.size, self.limit = stream, size, limit
        self.little_endian = little_endian
        order = "<" if little_endian else ">"
        self.tag_format, self.short, self.long = f"{order}HH", f"{order}H", f"{order}L"
        self.total = 0
        self.items = 0

    def bytes_at(self, position: int, count: int, end: int) -> bytes:
        if position + count > end:
            raise MixedEncodingError
        self.stream.seek(position)
        return self.stream.read(count)

    def tag(self, header: bytes) -> int:
        group, element = struct.unpack(self.tag_format, header[:4])
        return group << 16 | element

    def is_implicit(self, position: int, end: int) -> bool:
        """Whether the dataset at *position* is in implicit VR, by the same look at its first element pydicom takes."""
        if position + 6 > end:
            return False
        first, second = self.bytes_at(position, 6, end)[4:]
        return not (0x40 < first < 0x5B and 0x40 < second < 0x5B)

    def dataset(self, position: int, end: int, implicit: bool, *, item: bool) -> int:
        """Walk the elements from *position* to *end*, or to the delimiter that ends an item."""
        while position < end:
            if not item and end - position < 8:
                return end  # pydicom stops at a rest too short for a header, and nothing of it is stored.
            header = self.bytes_at(position, 8, end)
            tag = self.tag(header)
            if tag == _ITEM_END and item:
                return position + 8
            if tag >> 16 in (0x0000, 0xFFFE):
                # Neither belongs here. A walk that has lost its place in zeros would otherwise go on through them.
                raise MixedEncodingError
            position = self.element(position, end, header, tag, implicit, top_level=not item)
        return position

    def element(self, position: int, end: int, header: bytes, tag: int, implicit: bool, *, top_level: bool) -> int:
        vr = header[4:6]
        if implicit:
            if self.is_explicit_header(position, end, header):
                raise MixedEncodingError
            length = struct.unpack(self.long, header[4:])[0]
            value = position + 8
        elif vr not in _VRS:
            raise MixedEncodingError
        elif vr in _LONG_VRS:
            length = struct.unpack(self.long, self.bytes_at(position + 8, 4, end))[0]
            value = position + 12
        else:
            length = struct.unpack(self.short, header[6:])[0]
            value = position + 8

        pixels = top_level and tag in PIXEL_DATA_TAGS
        private = tag >> 16 & 1
        if length == _UNDEFINED:
            stop = self.undefined_length(value, end, tag, None if implicit else vr, implicit, pixels=pixels)
            self.count(value - position)
            return stop
        stop = value + length
        if stop > end:
            if pixels:
                return end  # A file cut off in its pixels: nothing follows them that could have been misread.
            raise MixedEncodingError
        # The pass deletes a private sequence whatever it holds.
        if not private and (vr == b"SQ" and not implicit or (implicit or vr == b"UN") and _is_sequence(tag)):
            self.sequence(value, stop, implicit, delimited=False)
            self.count(value - position)
        else:
            self.count(value - position if pixels else stop - position)
        return stop

    def is_explicit_header(self, position: int, end: int, header: bytes) -> bool:
        """Whether *header*, met in an implicit VR dataset, is one of an explicit VR element.

        Its VR would be the low half of the length. An implicit length can hold the same two bytes, but it is even, and
        in big endian it would be over a gigabyte. Where the length could be real, what an explicit element would leave
        behind it decides: another header, or the middle of a value.
        """
        vr = header[4:6]
        if vr not in _VRS:
            return False
        if not self.little_endian or vr[0] & 1:
            return True
        # No VR with an even first letter has a 32-bit length.
        following = position + 8 + struct.unpack(self.short, header[6:])[0]
        if following == end:
            return True
        if following + 8 > end:
            return False
        behind = self.bytes_at(following, 8, end)
        group = self.tag(behind) >> 16
        if group == 0:
            return False
        length = struct.unpack(self.long, behind[4:])[0]
        return group == 0xFFFE or behind[4:6] in _VRS or following + 8 + length <= end

    def undefined_length(
        self, position: int, end: int, tag: int, vr: bytes | None, implicit: bool, *, pixels: bool
    ) -> int:
        is_sequence = vr in (b"SQ", b"UN")
        if vr is None and not pixels:
            try:
                is_sequence = dictionary_VR(tag) == "SQ"
            except KeyError:
                is_sequence = True
        if is_sequence:
            return self.sequence(position, end, implicit, delimited=True)
        while True:
            header = self.bytes_at(position, 8, end)
            position += 8
            fragment = self.tag(header)
            if fragment == _SEQUENCE_END:
                return position
            length = struct.unpack(self.long, header[4:])[0]
            if fragment != _ITEM or length == _UNDEFINED or position + length > end:
                raise MixedEncodingError
            position += length
            if not pixels:
                self.count_item()
                self.count(length)

    def sequence(self, position: int, end: int, implicit: bool, *, delimited: bool) -> int:
        """Walk the items from *position* to *end*, or to the sequence's delimiter, required when *delimited*."""
        while delimited or position < end:
            header = self.bytes_at(position, 8, end)
            tag = self.tag(header)
            position += 8
            if tag == _SEQUENCE_END:
                return position
            if tag != _ITEM:
                raise MixedEncodingError
            self.count_item()
            length = struct.unpack(self.long, header[4:])[0]
            stop = end if length == _UNDEFINED else position + length
            if stop > end:
                raise MixedEncodingError
            # pydicom never takes an item of an implicit VR dataset for an explicit one.
            position = self.dataset(position, stop, implicit or self.is_implicit(position, stop), item=True)
        return position

    def count(self, size: int) -> None:
        self.total += size
        if self.limit is not None and self.total > self.limit:
            raise HeaderTooLargeError(self.limit)

    def count_item(self) -> None:
        """Count one item, which :meth:`count` does not see: an empty one costs its reader far more than its bytes."""
        self.items += 1
        if self.limit is not None and self.items > MAX_ITEMS:
            raise HeaderTooLargeError(MAX_ITEMS, "sequence items")


def _unpacked(file: BinaryIO, limit: int | None) -> io.BytesIO:
    """The deflated dataset *file* stands at, unpacked. Neither what it unpacks to nor what lies behind it is read past
    *limit*: bytes behind the end of the stream belong to no element."""
    inflater = zlib.decompressobj(-zlib.MAX_WBITS)
    unpacked = io.BytesIO()
    waiting = file.read(CHUNK)
    while waiting and not inflater.eof:
        unpacked.write(inflater.decompress(waiting, CHUNK))
        if limit is not None and unpacked.tell() > limit:
            raise HeaderTooLargeError(limit)
        waiting = inflater.unconsumed_tail or file.read(CHUNK)
    if not inflater.eof:
        raise zlib.error("incomplete deflated dataset")
    return unpacked


def check_encoding(path: str, start: int, syntax: str | None, limit: int | None = None) -> None:
    """Raise :class:`MixedEncodingError` unless every element can be read in the encoding pydicom reads it in.

    The dataset of the file at *path* begins at *start*, where its file meta, stating the transfer syntax *syntax*,
    ends. What an element header states has to fit the item, sequence or file it is in, pixel data at the end of a
    cut-off file excepted. *limit* is the one :class:`~plugins.dicom.reading.HeaderReader` takes, and passing it raises
    the same error; its limit on items holds with it.
    """
    with open(path, "rb") as file:
        stream: BinaryIO = file
        if syntax == DeflatedExplicitVRLittleEndian:
            file.seek(start)
            stream, start = _unpacked(file, limit), 0
        size = stream.seek(0, io.SEEK_END)
        walk = _Walk(stream, size, syntax != ExplicitVRBigEndian, limit)
        walk.dataset(start, size, walk.is_implicit(start, size), item=False)
