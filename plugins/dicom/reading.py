"""Reading a DICOM file whose size somebody else chose: what is read into memory is counted, pixel data never is.

pydicom reads an element's value when it meets it, so a file's parse costs what the file holds. The upload path reads
through :class:`HeaderReader`, which refuses a file whose attributes other than the pixel data pass a limit, and hands
pixel data on as a :class:`FileSlice`.
"""

import io
import os
import zlib

_CHUNK = 64 * 1024

#: The most sequence items one file may hold. pydicom keeps about 1.2 kB for each, however few bytes it takes in the
#: file, so the byte limit alone would let a small file cost gigabytes. An enhanced multi-frame image holds some ten
#: a frame.
MAX_ITEMS = 500_000

_ITEM_TAGS = (b"\xfe\xff\x00\xe0", b"\xff\xfe\xe0\x00")


class HeaderTooLargeError(ValueError):
    """Raised for a file with more to read besides its pixel data than the limits allow."""

    def __init__(self, limit: int, unit: str = "bytes"):
        super().__init__(f"The file holds more than {limit} {unit} besides its pixel data.")


class HeaderReader(io.BufferedReader):
    """The file at *path*, open for reading, raising :class:`HeaderTooLargeError` past *limit* bytes read.

    With a limit, :data:`MAX_ITEMS` holds as well. Without one, nothing is refused.
    """

    def __init__(self, path: str, limit: int | None = None):
        super().__init__(io.FileIO(path))
        self.size = os.fstat(self.fileno()).st_size
        self.limit = limit
        self.total = 0
        self.items = 0

    def read(self, size=-1, /) -> bytes:
        # Before the read, not after it: one element can name the length of the whole file.
        wanted = self.size - self.tell() if size is None or size < 0 else min(size, self.size - self.tell())
        self.total += max(0, wanted)
        if self.limit is not None and self.total > self.limit:
            raise HeaderTooLargeError(self.limit)
        data = super().read(size)
        self.count_items(data)
        return data

    def count_items(self, data: bytes) -> None:
        """Add the item tags in *data*, which pydicom has yet to parse, to the count."""
        self.items += sum(data.count(tag) for tag in _ITEM_TAGS)
        if self.limit is not None and self.items > MAX_ITEMS:
            raise HeaderTooLargeError(MAX_ITEMS, "sequence items")

    def read_uncounted(self, size: int) -> bytes:
        """Read *size* bytes that the caller does not keep."""
        return super().read(size)


class _RawSlice(io.RawIOBase):
    def __init__(self, path: str, start: int, length: int):
        self._file = open(path, "rb", buffering=0)  # noqa: SIM115 - closed with the slice
        self._start, self._position = start, 0
        self._stored, self._length = length, length + length % 2

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = os.SEEK_SET, /) -> int:
        base = {os.SEEK_SET: 0, os.SEEK_CUR: self._position, os.SEEK_END: self._length}[whence]
        self._position = max(0, base + offset)
        return self._position

    def readinto(self, buffer, /) -> int:
        wanted = min(len(buffer), max(0, self._length - self._position))
        self._file.seek(self._start + self._position)
        read = self._file.readinto(memoryview(buffer)[: min(wanted, max(0, self._stored - self._position))])
        if not read and wanted:
            buffer[0] = 0
            read = 1
        self._position += read
        return read

    def close(self) -> None:
        self._file.close()
        super().close()


class FileSlice(io.BufferedReader):
    """*length* bytes of the file at *path* from *start*, as the kind of buffer a pydicom element takes for a value.

    An odd length is made even with a zero byte: pydicom pads a buffered value itself, but states the odd length.
    """

    def __init__(self, path: str, start: int, length: int):
        super().__init__(_RawSlice(path, start, length))


def checked_transfer_syntax(reader: HeaderReader):
    """Return the transfer syntax of *reader*'s file and where its file meta ends.

    A deflated file that unpacks past the limit is refused: pydicom unpacks one whole before it reads the first element,
    and a megabyte can unpack to a gigabyte.
    The reader is left at the start of the file.
    """
    # Imported here for the same reason as in ingest.py: the app loads without pydicom installed.
    from pydicom.filereader import _read_file_meta_info, read_preamble
    from pydicom.uid import DeflatedExplicitVRLittleEndian

    read_preamble(reader, False)
    syntax = getattr(_read_file_meta_info(reader), "TransferSyntaxUID", None)
    start = reader.tell()
    if syntax == DeflatedExplicitVRLittleEndian and reader.limit is not None:
        inflater = zlib.decompressobj(-zlib.MAX_WBITS)
        unpacked = 0
        waiting = reader.read_uncounted(_CHUNK)
        while waiting and not inflater.eof:
            data = inflater.decompress(waiting, _CHUNK)
            reader.count_items(data)
            unpacked += len(data)
            if unpacked > reader.limit:
                raise HeaderTooLargeError(reader.limit)
            waiting = inflater.unconsumed_tail or reader.read_uncounted(_CHUNK)
    reader.seek(0)
    return syntax, start
