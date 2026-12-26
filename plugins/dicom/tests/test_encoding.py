"""A file that mixes explicit and implicit VR is refused, and one in either encoding throughout is not.

The files are built byte by byte, since pydicom writes no such mixture.
"""

import struct
import tracemalloc
import zlib

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from pydicom import dcmread

from plugins.dicom import encoding
from plugins.dicom.deidentify import deidentify_file
from plugins.dicom.encoding import MixedEncodingError, check_encoding
from plugins.dicom.ingest import DeidentificationFailed, prepare_file
from plugins.dicom.reading import HeaderTooLargeError
from plugins.dicom.tests.conftest import UPLOAD_URL

IMPLICIT = "1.2.840.10008.1.2"
EXPLICIT = "1.2.840.10008.1.2.1"
BIG_ENDIAN = "1.2.840.10008.1.2.2"
DEFLATED = "1.2.840.10008.1.2.1.99"
MIB = 1024 * 1024
CT_IMAGE = b"1.2.840.10008.5.1.4.1.1.2\0"
NAME = b"DOE^JANE"

PIXELS = 0x7FE00010
MANUFACTURER = 0x00080070
PATIENT = 0x00100010
ROWS = 0x00280010
RED_PALETTE = 0x00281201
#: Private, behind the pixels: what follows them is where a swallowed name went unnoticed.
BEHIND = 0x7FE10010


def _tag(tag: int, order: str = "<") -> bytes:
    return struct.pack(f"{order}HH", tag >> 16, tag & 0xFFFF)


def _implicit(tag: int, value: bytes) -> bytes:
    return _tag(tag) + struct.pack("<L", len(value)) + value


def _explicit(tag: int, vr: str, value: bytes, order: str = "<") -> bytes:
    if vr in ("OW", "SQ", "UN"):
        return _tag(tag, order) + vr.encode() + b"\0\0" + struct.pack(f"{order}L", len(value)) + value
    return _tag(tag, order) + vr.encode() + struct.pack(f"{order}H", len(value)) + value


def _item(content: bytes, *, delimited: bool = False) -> bytes:
    if delimited:
        return _tag(0xFFFEE000) + b"\xff" * 4 + content + _tag(0xFFFEE00D) + bytes(4)
    return _tag(0xFFFEE000) + struct.pack("<L", len(content)) + content


def _uids(implicit: bool, order: str = "<") -> bytes:
    values = [(0x00080016, CT_IMAGE), (0x00080018, b"1.2.3\0"), (0x0020000D, b"1.2.9\0"), (0x0020000E, b"1.2.8\0")]
    return b"".join(_implicit(t, v) if implicit else _explicit(t, "UI", v, order) for t, v in values)


@pytest.fixture
def write(tmp_path):
    def write(syntax: str, *elements: bytes) -> str:
        stated = syntax.encode() + b"\0" * (len(syntax) % 2)
        meta = _explicit(0x00020002, "UI", CT_IMAGE) + _explicit(0x00020003, "UI", b"1.2.3\0")
        meta += _explicit(0x00020010, "UI", stated)
        path = tmp_path / "in.dcm"
        group_length = _explicit(0x00020000, "UL", struct.pack("<L", len(meta)))
        path.write_bytes(bytes(128) + b"DICM" + group_length + meta + b"".join(elements))
        return str(path)

    return write


@pytest.fixture
def run(tmp_path):
    def run(source: str, **kwargs):
        target = tmp_path / "out.dcm"
        deidentify_file(source, str(target), key="k", author_id=1, **kwargs)
        assert NAME not in target.read_bytes()
        return dcmread(target)

    return run


class TestRefused:
    def test_an_implicit_file_whose_pixels_state_a_vr(self, write, run):
        """``OW`` and two zeros read as a length of 22,351: the pixels take the name behind them."""
        source = write(
            IMPLICIT, _uids(True), _explicit(PIXELS, "OW", bytes(100)), _implicit(BEHIND, NAME), bytes(30_000)
        )
        with pytest.raises(MixedEncodingError):
            run(source)

    @pytest.mark.parametrize("vr", ["LO", "SH", "PN", "US"])
    def test_an_explicit_element_in_an_implicit_file(self, write, run, vr):
        source = write(IMPLICIT, _uids(True), _explicit(MANUFACTURER, vr, b"ACME"), _implicit(PATIENT, NAME))
        with pytest.raises(MixedEncodingError):
            run(source)

    def test_an_explicit_element_whose_misread_length_fits_the_file(self, write, run):
        """``LO`` and a length of 2 read as 151,372, which lands in a run of zeros that reads as empty elements."""
        source = write(
            IMPLICIT,
            _uids(True),
            _explicit(MANUFACTURER, "LO", b"AB"),
            _implicit(PATIENT, NAME),
            _implicit(PIXELS, bytes(400_000)),
        )
        with pytest.raises(MixedEncodingError):
            run(source)

    @pytest.mark.parametrize("length", [4, 66, 0x4142, 0x4F4C])
    def test_an_implicit_element_in_an_explicit_file(self, write, run, length):
        """The lengths: one pydicom would read rightly, and three it would take for a VR."""
        source = write(EXPLICIT, _uids(False), _implicit(MANUFACTURER, b"A" * length), _explicit(PATIENT, "PN", NAME))
        with pytest.raises(MixedEncodingError):
            run(source)

    def test_an_implicit_element_behind_the_pixels_of_an_explicit_file(self, write, run):
        pixels = _explicit(PIXELS, "OW", b"\1" * 100)
        source = write(EXPLICIT, _uids(False), pixels, _implicit(ROWS, b"\2\0"), _explicit(PATIENT, "PN", NAME))
        with pytest.raises(MixedEncodingError):
            run(source)

    @pytest.mark.parametrize("delimited", [False, True])
    def test_an_explicit_item_in_an_implicit_file(self, write, run, delimited):
        item = _item(_explicit(MANUFACTURER, "LO", b"ACME") + _explicit(PATIENT, "PN", NAME), delimited=delimited)
        source = write(IMPLICIT, _uids(True), _implicit(0x00081140, item))
        with pytest.raises(MixedEncodingError):
            run(source)

    def test_a_mixture_inside_an_item(self, write, run):
        item = _item(_explicit(MANUFACTURER, "LO", b"ACME") + _implicit(PATIENT, NAME))
        with pytest.raises(MixedEncodingError):
            run(write(EXPLICIT, _uids(False), _explicit(0x00081140, "SQ", item)))

    @pytest.mark.parametrize("vr", ["SQ", "UN"])
    def test_an_item_longer_than_its_sequence(self, write, run, vr):
        item = _tag(0xFFFEE000) + struct.pack("<L", 200) + _explicit(PATIENT, "PN", NAME)
        source = write(EXPLICIT, _uids(False), _explicit(0x00081140, vr, item), _explicit(ROWS, "US", b"\2\0"))
        with pytest.raises(MixedEncodingError):
            run(source)

    def test_an_attribute_longer_than_the_file(self, write, run):
        source = write(IMPLICIT, _uids(True), _tag(MANUFACTURER) + struct.pack("<L", 5000), _implicit(PATIENT, NAME))
        with pytest.raises(MixedEncodingError):
            run(source)

    def test_nothing_is_left_behind_and_the_message_says_why(self, write, tmp_path, settings):
        settings.DICOM_DEIDENTIFY_ON_INGEST, settings.DICOM_UID_KEY = True, "k"
        source = write(EXPLICIT, _uids(False), _implicit(MANUFACTURER, b"ACME"))
        with pytest.raises(DeidentificationFailed, match="explicit and implicit VR"):
            prepare_file(source, target_path=str(tmp_path / "out.dcm"), author_id=1, confirm_burned_in=True)
        assert not (tmp_path / "out.dcm").exists()


class TestAccepted:
    @pytest.mark.parametrize("delimited", [False, True])
    @pytest.mark.parametrize("nested_implicit", [False, True])
    def test_an_implicit_item_in_an_explicit_file(self, write, run, nested_implicit, delimited):
        """The one change of encoding pydicom follows, which some writers make."""
        content = _implicit(MANUFACTURER, b"ACME") + _implicit(PATIENT, NAME)
        if nested_implicit:
            content += _implicit(0x00081140, _item(_implicit(PATIENT, NAME), delimited=delimited))
        source = write(EXPLICIT, _uids(False), _explicit(0x00081140, "SQ", _item(content, delimited=delimited)))
        assert run(source).ReferencedImageSequence[0].Manufacturer == "ACME"

    def test_big_endian(self, write, run):
        manufacturer = _explicit(MANUFACTURER, "LO", b"ACME", ">")
        source = write(BIG_ENDIAN, _uids(False, ">"), manufacturer, _explicit(PATIENT, "PN", NAME, ">"))
        assert run(source).Manufacturer == "ACME"

    @pytest.mark.parametrize("tag", [RED_PALETTE, PIXELS])
    @pytest.mark.parametrize("length", [0x4F4C, 0x4C46, 0x5344])
    @pytest.mark.parametrize("fill", [b"\0", b"\xff", b"1"])
    def test_an_implicit_length_that_looks_like_a_vr(self, write, run, tag, length, fill):
        """20,300 bytes is ``LO``: what an explicit element would leave behind it is no element, so it is a length."""
        source = write(IMPLICIT, _uids(True), _implicit(tag, fill * length), _implicit(BEHIND, NAME))
        assert run(source)[tag].value == fill * length

    def test_a_private_sequence_nobody_can_parse(self, write, run):
        """It is deleted unread, so what it holds is not looked at."""
        source = write(EXPLICIT, _uids(False), _explicit(0x00091010, "SQ", NAME), _explicit(MANUFACTURER, "LO", b"AB"))
        assert run(source).Manufacturer == "AB"


def test_the_header_limit_holds_for_the_walk(write, run):
    source = write(EXPLICIT, _uids(False), _explicit(PIXELS, "OW", bytes(100)), _explicit(BEHIND, "UN", bytes(5000)))
    run(source, max_header_size=10_000)
    with pytest.raises(HeaderTooLargeError):
        run(source, max_header_size=4000)


def _deflate(data: bytes) -> bytes:
    deflater = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    return deflater.compress(data) + deflater.flush()


@pytest.mark.parametrize("behind", [False, True])
def test_a_deflated_file_costs_the_limit_at_most(tmp_path, behind):
    """Neither what it unpacks to nor the bytes behind the end of the stream, which no size check sees, are held."""
    path = tmp_path / "in.dcm"
    if behind:
        path.write_bytes(_deflate(_uids(False)) + bytes(16 * MIB))
    else:
        path.write_bytes(_deflate(_uids(False) + _explicit(PIXELS, "OW", bytes(16 * MIB))))
    tracemalloc.start()
    try:
        if behind:
            check_encoding(str(path), 0, DEFLATED, MIB)
        else:
            with pytest.raises(HeaderTooLargeError):
                check_encoding(str(path), 0, DEFLATED, MIB)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 3 * MIB


def test_a_deflated_file_cut_off_is_refused(tmp_path):
    path = tmp_path / "in.dcm"
    path.write_bytes(_deflate(_uids(False))[:-4])
    with pytest.raises(zlib.error):
        check_encoding(str(path), 0, DEFLATED, MIB)


@pytest.mark.parametrize("syntax", [IMPLICIT, EXPLICIT])
def test_the_walk_stops_at_the_limit_on_items(tmp_path, monkeypatch, syntax):
    """The refusal is the walk's own: empty items take too few bytes for the limit on those to end it early."""
    implicit = syntax == IMPLICIT
    items = _item(b"") * 11
    sequence = _implicit(0x00081140, items) if implicit else _explicit(0x00081140, "SQ", items)
    path = tmp_path / "in.dcm"
    path.write_bytes(_uids(implicit) + sequence)
    check_encoding(str(path), 0, syntax, MIB)
    monkeypatch.setattr(encoding, "MAX_ITEMS", 10)
    with pytest.raises(HeaderTooLargeError, match="sequence items"):
        check_encoding(str(path), 0, syntax, MIB)
    check_encoding(str(path), 0, syntax)


@pytest.mark.django_db
def test_the_upload_says_why_it_refused_the_file(auth_client, dicom_dirs, make_dicom_bytes, write):
    source = write(EXPLICIT, _uids(False), _implicit(MANUFACTURER, b"ACME"))
    with open(source, "rb") as file:
        upload = SimpleUploadedFile("a.dcm", file.read())
    client, _ = auth_client
    response = client.post(
        f"{UPLOAD_URL}?confirm_burned_in=true", {"files": [upload, SimpleUploadedFile("b.dcm", make_dicom_bytes())]}
    )
    refused, accepted = response.json()["files"]
    assert "explicit and implicit VR" in refused["error"]
    assert accepted["accepted"]
