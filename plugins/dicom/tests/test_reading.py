"""What a DICOM upload costs in memory, and that the pass copies pixel data unchanged without holding it.

Pixel data of every kind and encoding comes through byte for byte, what follows it is still walked, and a file that
holds too much besides its pixels, deflated or not, is refused before it is read.
"""

import struct
import tracemalloc
import zlib

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from pydicom import Dataset, Sequence, dcmread
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.encaps import encapsulate
from pydicom.uid import (
    DeflatedExplicitVRLittleEndian,
    ExplicitVRBigEndian,
    ExplicitVRLittleEndian,
    ImplicitVRLittleEndian,
    JPEGBaseline8Bit,
)

from plugins.dicom import reading
from plugins.dicom.deidentify import DeidentificationError, deidentify_file
from plugins.dicom.ingest import parse_dicom_header, prepare_file
from plugins.dicom.reading import FileSlice, HeaderTooLargeError
from plugins.dicom.tests.conftest import UPLOAD_URL

CT_IMAGE = "1.2.840.10008.5.1.4.1.1.2"
MIB = 1024**2


def _dataset(syntax=ExplicitVRLittleEndian) -> FileDataset:
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = CT_IMAGE
    meta.MediaStorageSOPInstanceUID = "1.2.3"
    meta.TransferSyntaxUID = syntax
    ds = FileDataset(
        None,
        {},
        file_meta=meta,
        preamble=b"\0" * 128,
        is_implicit_VR=syntax.is_implicit_VR,
        is_little_endian=syntax.is_little_endian,
    )
    ds.SOPClassUID, ds.SOPInstanceUID = CT_IMAGE, "1.2.3"
    ds.StudyInstanceUID, ds.SeriesInstanceUID = "1.2.9", "1.2.8"
    ds.PatientName = "DOE^JANE"
    ds.BitsAllocated = 16
    return ds


def _save(ds, path) -> str:
    ds.save_as(path, enforce_file_format=True)
    return str(path)


def _run(source, tmp_path, **kwargs):
    target = str(tmp_path / "out.dcm")
    deidentify_file(source, target, key="k", author_id=1, **kwargs)
    return dcmread(target)


def _deflated(ds, tmp_path, tail: bytes) -> str:
    """The file of *ds* with *tail* as its whole dataset, deflated."""
    path = tmp_path / "deflated.dcm"
    _save(ds, path)
    raw = path.read_bytes()
    # The group length counts from behind its own element, which takes 12 bytes after the 132 of preamble and prefix.
    meta_end = 144 + struct.unpack("<L", raw[140:144])[0]
    deflater = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    path.write_bytes(raw[:meta_end] + deflater.compress(tail) + deflater.flush())
    return str(path)


class TestPixelDataIsCopied:
    @pytest.mark.parametrize(
        "syntax",
        [ImplicitVRLittleEndian, ExplicitVRLittleEndian, ExplicitVRBigEndian, DeflatedExplicitVRLittleEndian],
    )
    @pytest.mark.parametrize("keyword", ["PixelData", "FloatPixelData", "DoubleFloatPixelData"])
    def test_native_pixels(self, tmp_path, syntax, keyword):
        pixels = bytes(range(256)) * 400
        ds = _dataset(syntax)
        setattr(ds, keyword, pixels)
        if keyword == "PixelData":
            ds[keyword].VR = "OW"
        out = _run(_save(ds, tmp_path / "in.dcm"), tmp_path)
        assert out[keyword].value == pixels
        assert out.file_meta.TransferSyntaxUID == syntax
        assert str(out.PatientName) != "DOE^JANE"

    @pytest.mark.parametrize("has_bot", [True, False])
    def test_compressed_pixels(self, tmp_path, has_bot):
        ds = _dataset(JPEGBaseline8Bit)
        ds.PixelData = encapsulate([b"\xff\xd8first", b"\xff\xd8the second frame"], has_bot=has_bot)
        ds["PixelData"].VR = "OB"
        ds["PixelData"].is_undefined_length = True
        out = _run(_save(ds, tmp_path / "in.dcm"), tmp_path)
        assert out.PixelData == ds.PixelData
        assert out["PixelData"].is_undefined_length

    def test_compressed_pixels_without_an_end_are_refused(self, tmp_path):
        ds = _dataset(JPEGBaseline8Bit)
        ds.PixelData = encapsulate([b"a" * 100])
        ds["PixelData"].VR = "OB"
        ds["PixelData"].is_undefined_length = True
        source = tmp_path / "in.dcm"
        _save(ds, source)
        source.write_bytes(source.read_bytes()[:-8])
        with pytest.raises(DeidentificationError):
            _run(str(source), tmp_path)

    def test_a_cut_off_file_keeps_a_length_that_matches_its_pixels(self, tmp_path):
        ds = _dataset()
        ds.PixelData = b"\1" * 100
        ds["PixelData"].VR = "OW"
        source = tmp_path / "in.dcm"
        _save(ds, source)
        source.write_bytes(source.read_bytes()[:-3])
        assert _run(str(source), tmp_path).PixelData == b"\1" * 97 + b"\0"

    def test_what_follows_the_pixels_is_walked_too(self, tmp_path):
        ds = _dataset()
        ds.PixelData = b"\1" * 100
        ds["PixelData"].VR = "OW"
        ds.private_block(0x7FE1, "ACME", create=True).add_new(1, "LO", "DOE^JANE")
        source = _save(ds, tmp_path / "in.dcm")
        assert b"DOE^JANE" in (tmp_path / "in.dcm").read_bytes()[-20:]
        out = _run(source, tmp_path)
        assert out.PixelData == b"\1" * 100
        assert b"DOE^JANE" not in (tmp_path / "out.dcm").read_bytes()

    @pytest.mark.parametrize("pixels_first", [False, True])
    @pytest.mark.parametrize("bits", [8, 16])
    @pytest.mark.parametrize(
        ("stated", "actual"),
        [(ExplicitVRLittleEndian, ImplicitVRLittleEndian), (ImplicitVRLittleEndian, ExplicitVRLittleEndian)],
    )
    def test_a_dataset_in_another_encoding_than_the_meta_states(self, tmp_path, stated, actual, bits, pixels_first):
        """Read as the meta says, the pixels would be refused, or would swallow the name behind them."""
        ds = _dataset(actual)
        ds.BitsAllocated = bits
        ds.PixelData = b"\1" * 100
        ds["PixelData"].VR = "OW"
        ds.private_block(0x7FE1, "ACME", create=True).add_new(1, "LO", "DOE^JANE")
        source = tmp_path / "in.dcm"
        _save(ds, source)
        meta_end = 144 + struct.unpack("<L", source.read_bytes()[140:144])[0]
        body = source.read_bytes()[meta_end:]
        if pixels_first:
            start = body.index(b"\xe0\x7f\x10\x00")
            end = body.index(b"\1" * 100) + 100
            body = body[start:end] + body[:start] + body[end:]
        _save(_dataset(stated), source)
        meta_end = 144 + struct.unpack("<L", source.read_bytes()[140:144])[0]
        source.write_bytes(source.read_bytes()[:meta_end] + body)
        with pytest.warns(UserWarning, match="VR, but found"):
            out = _run(str(source), tmp_path)
        assert out.PixelData == b"\1" * 100
        assert b"DOE^JANE" not in (tmp_path / "out.dcm").read_bytes()

    @pytest.mark.parametrize("pixels_first", [False, True])
    def test_one_element_without_a_vr_behind_the_pixels(self, tmp_path, pixels_first):
        """It is read as implicit by itself; the elements after it, which have a VR, are not."""
        ds = _dataset()
        source = tmp_path / "in.dcm"
        _save(ds, source)
        head = source.read_bytes()
        pixels = b"\xe0\x7f\x10\x00OW\0\0" + struct.pack("<L", 100) + b"\1" * 100
        rows = b"\x28\x00\x10\x00" + struct.pack("<LH", 2, 2)
        columns = b"\x28\x00\x11\x00US" + struct.pack("<HH", 2, 4)
        patient = b"\x10\x00\x10\x00PN\x08\0DOE^JANE" + b"\x10\x00\x20\x00LO\x08\0SECRET77"
        if pixels_first:
            # Behind nothing but the character set, which pydicom converts as it reads it.
            meta_end = 144 + struct.unpack("<L", head[140:144])[0]
            charset = b"\x08\x00\x05\x00CS\x0a\0ISO_IR 192"
            source.write_bytes(head[:meta_end] + charset + pixels + rows + columns + patient + head[meta_end:])
        else:
            source.write_bytes(head + pixels + rows + columns + patient)
        out = _run(str(source), tmp_path)
        assert (out.Rows, out.Columns, out.PixelData) == (2, 4, b"\1" * 100)
        written = (tmp_path / "out.dcm").read_bytes()
        assert b"DOE^JANE" not in written
        assert b"SECRET77" not in written

    def test_a_character_set_behind_the_pixels_applies_to_the_whole_file(self, tmp_path):
        ds = _dataset()
        ds.StudyDescription = "x"
        source = tmp_path / "in.dcm"
        _save(ds, source)
        description = "Tähystys ".encode()
        content = source.read_bytes().replace(b"LO\x02\0x ", b"LO" + struct.pack("<H", len(description)) + description)
        pixels = b"\xe0\x7f\x10\x00OW\0\0" + struct.pack("<L", 100) + b"\1" * 100
        source.write_bytes(content + pixels + b"\x08\x00\x05\x00CS\x0a\0ISO_IR 192")
        assert _run(str(source), tmp_path).StudyDescription == "Tähystys"

    def test_a_length_that_looks_like_a_vr_behind_the_pixels(self, tmp_path):
        """0x4142 bytes: in implicit VR the length stands where a VR would, and reads as one."""
        ds = _dataset(ImplicitVRLittleEndian)
        ds.PixelData = b"\1" * 100
        ds.add_new(0x7FE10010, "LO", "DOE^JANE".ljust(0x4142))
        ds.add_new(0xFFFCFFFC, "OB", bytes(0x4142))
        out = _run(_save(ds, tmp_path / "in.dcm"), tmp_path)
        assert out.PixelData == b"\1" * 100
        assert b"DOE^JANE" not in (tmp_path / "out.dcm").read_bytes()


class TestMemory:
    @pytest.mark.parametrize("compressed", [False, True])
    def test_the_pass_does_not_hold_the_pixels(self, tmp_path, compressed):
        size = 32 * MIB
        ds = _dataset(JPEGBaseline8Bit if compressed else ExplicitVRLittleEndian)
        ds.PixelData = encapsulate([bytes(size)]) if compressed else bytes(size)
        ds["PixelData"].VR = "OB" if compressed else "OW"
        ds["PixelData"].is_undefined_length = compressed
        source = _save(ds, tmp_path / "in.dcm")
        del ds
        tracemalloc.start()
        try:
            deidentify_file(source, str(tmp_path / "out.dcm"), key="k", author_id=1, max_header_size=MIB)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert (tmp_path / "out.dcm").stat().st_size > size
        assert peak < 4 * MIB

    def test_a_large_attribute_is_refused_before_it_is_read(self, tmp_path):
        ds = _dataset()
        ds.EncapsulatedDocument = bytes(16 * MIB)
        source = _save(ds, tmp_path / "in.dcm")
        del ds
        tracemalloc.start()
        try:
            with pytest.raises(HeaderTooLargeError):
                parse_dicom_header(source, max_header_size=MIB)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert peak < 2 * MIB

    def test_a_deflated_file_is_measured_unpacked(self, tmp_path):
        tail = struct.pack("<HH2sHL", 0x7FE0, 0x10, b"OW", 0, 16 * MIB) + bytes(16 * MIB)
        source = _deflated(_dataset(DeflatedExplicitVRLittleEndian), tmp_path, tail)
        tracemalloc.start()
        try:
            with pytest.raises(HeaderTooLargeError):
                parse_dicom_header(source, max_header_size=MIB)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert peak < 2 * MIB

    @pytest.mark.parametrize("syntax", [ExplicitVRLittleEndian, DeflatedExplicitVRLittleEndian, ExplicitVRBigEndian])
    def test_sequence_items_are_counted(self, tmp_path, monkeypatch, syntax):
        ds = _dataset(syntax)
        ds.ReferencedImageSequence = Sequence([Dataset() for _ in range(11)])
        source = _save(ds, tmp_path / "in.dcm")
        parse_dicom_header(source, max_header_size=MIB)
        monkeypatch.setattr(reading, "MAX_ITEMS", 10)
        with pytest.raises(HeaderTooLargeError, match="sequence items"):
            parse_dicom_header(source, max_header_size=MIB)

    def test_attributes_behind_the_pixels_count_too(self, tmp_path):
        ds = _dataset()
        ds.PixelData = bytes(100)
        ds["PixelData"].VR = "OW"
        ds.add_new(0xFFFCFFFC, "OB", bytes(MIB))
        source = _save(ds, tmp_path / "in.dcm")
        with override_settings(DICOM_MAX_HEADER_SIZE=MIB, DICOM_DEIDENTIFY_ON_INGEST=True, DICOM_UID_KEY="k"):
            with pytest.raises(HeaderTooLargeError):
                prepare_file(source, target_path=str(tmp_path / "out.dcm"), author_id=1, confirm_burned_in=True)
        assert not (tmp_path / "out.dcm").exists()


def test_a_slice_seeks_within_itself(tmp_path):
    path = tmp_path / "bytes"
    path.write_bytes(b"0123456789")
    with FileSlice(str(path), 2, 5) as part:
        assert part.read() == b"23456\0"
        assert part.seek(1) == 1
        assert part.read(2) == b"34"
        assert part.seek(0, 2) == 6


@pytest.mark.django_db
def test_the_upload_says_why_it_refused_the_file(auth_client, dicom_dirs, make_dicom_bytes, tmp_path, settings):
    settings.DICOM_MAX_HEADER_SIZE = 16 * 1024
    ds = _dataset()
    ds.EncapsulatedDocument = bytes(32 * 1024)
    _save(ds, tmp_path / "in.dcm")
    upload = SimpleUploadedFile("a.dcm", (tmp_path / "in.dcm").read_bytes())
    client, _ = auth_client
    response = client.post(UPLOAD_URL, {"files": [upload, SimpleUploadedFile("b.dcm", make_dicom_bytes())]})
    body = response.json()
    assert [report["accepted"] for report in body["files"]] == [False, True]
    assert "besides its pixel data" in body["files"][0]["error"]
