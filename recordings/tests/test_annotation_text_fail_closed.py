"""Contract tests for the annotation-text pass failing closed (S-H2 and the findings that ride with it).

Each case here was a proof of concept in the review: a file shape whose annotation text survived the ingest pass while
the record said it was stripped (2a-01), a signal the parser did not read as annotations under a label other than the
format's exact one (6b-03), a second annotation signal or an unreadable timekeeping TAL the wire pass passed through
(2b-01), and the serving fall-backs to raw bytes (2b-05, 2b-17, 2a-08). The ingest side backs the ⚠️ LOAD-BEARING
contract in ``recordings/processors/edf.py``, the wire side the one in ``federation/middleware.py``.
"""

import io
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.test import Client, override_settings

from epicurrents.models import AccessRight
from federation.middleware import (
    DeidentifyEDFHeader,
    HeaderNotDeidentifiable,
    StripAnnotationTextMiddleware,
    _SignalInfoLike,
)
from recordings.models import Recording, RecordingMeta, SignalInfo
from recordings.processors.channel_labels import classify_channel
from recordings.processors.edf import (
    _TIMEKEEPING_ONLY,
    EdfParseError,
    _encode_timekeeping_tal,
    is_annotation_label,
    parse_edf_header,
    parse_signal_infos,
    process_edf_file,
)
from recordings.tasks import process_recording

MARK = b"ZZPHIZZ"
# 30 full-range 16-bit samples whose first bytes read as an onset and its separator; the rest hold control bytes no
# text does, and the last does not end in a separator.
FULL_RANGE = b"-0\x14" + bytes((index * 37 + 11) % 256 for index in range(57))
# TALs whose end a test on the record's last bytes would miss, each already 60 bytes: text cut off at the record's
# end, a TAL without its closing separator, padding other than nulls, and a control byte in the text.
CUT_SHAPES = [
    b"+0\x14\x14\x00+1\x14" + MARK * 7 + b"ZZZ",
    (b"+0\x14\x14\x00+1\x14" + MARK).ljust(60, b"\x00"),
    (b"+0\x14\x14\x00+1\x14" + MARK + b"\x14\x00").ljust(60, b"\xff"),
    (b"+0\x14\x14\x00+1\x14ZZ\x01" + MARK + b"\x14\x00").ljust(60, b"\x00"),
    (b"+1\x14ZZ\x1b" + MARK + b"\x14\x00").ljust(60, b"\x00"),
]
CUT_SHAPE_IDS = ["cut_off", "unclosed", "ff_padding", "control_byte", "escape_in_a_lone_tal"]
UPLOAD_URL = "/recordings/api/v1/upload"


def _field(value, width: int) -> bytes:
    text = value if isinstance(value, bytes) else str(value).encode("latin-1")
    return text.ljust(width)[:width]


def _tal_record(onset: float, texts: list[bytes], width: int, *, timekeeping: bool = True) -> bytes:
    body = b"+%g\x14\x14\x00" % onset if timekeeping else b""
    for text in texts:
        body += b"+%g\x14%s\x14\x00" % (onset, text)
    assert len(body) <= width
    return body.ljust(width, b"\x00")


def build_edf(
    *,
    reserved: str = "EDF+C",
    declared_records: int | None = None,
    records: int = 3,
    annotation_labels: tuple[str, ...] = ("EDF Annotations",),
    text_in: tuple[int, ...] = (0,),
    trailing: bytes = b"",
    unit: str = "uV",
    extra_signal: tuple[str, bytes] | None = None,
) -> bytes:
    """An EDF with two EEG signals and the annotation signals *annotation_labels*, each record carrying ``MARK``.

    *text_in* names which annotation signals (by position among them) hold text; the first holds the timekeeping.
    *extra_signal* is a ``(label, record bytes)`` pair for one more signal of 30 samples.
    """
    signals: list[tuple[str, int]] = [("EEG Fp1-REF", 8), ("EEG Fp2-REF", 8)]
    signals += [(label, 30) for label in annotation_labels]
    if extra_signal is not None:
        signals.append((extra_signal[0], 30))
    ns = len(signals)
    annotation_set = set(annotation_labels)
    header = (
        _field("0", 8)
        + _field("John Doe", 80)
        + _field("Startdate 01-JAN-2020 X", 80)
        + _field("05.06.20", 8)
        + _field("10.11.12", 8)
        + _field(256 + 256 * ns, 8)
        + _field(reserved, 44)
        + _field(records if declared_records is None else declared_records, 8)
        + _field(1, 8)
        + _field(ns, 4)
    )
    for width, values in (
        (16, [label for label, _ in signals]),
        (80, ["" for _ in signals]),
        (8, ["" if label in annotation_set else unit for label, _ in signals]),
        (8, ["-1" if label in annotation_set else "-1000" for label, _ in signals]),
        (8, ["1" if label in annotation_set else "1000" for label, _ in signals]),
        (8, ["-32768"] * ns),
        (8, ["32767"] * ns),
        (80, ["" for _ in signals]),
        (8, [count for _, count in signals]),
        (32, [""] * ns),
    ):
        for value in values:
            header += _field(value, width)
    data = b""
    for record in range(records):
        position = 0
        for label, count in signals:
            if label in annotation_set:
                texts = [MARK + b" seizure"] if position in text_in else []
                data += _tal_record(record, texts, count * 2, timekeeping=position == 0)
                position += 1
            elif extra_signal is not None and label == extra_signal[0]:
                data += extra_signal[1].ljust(count * 2, b"\x00")
            else:
                data += bytes(count * 2)
    return header + data + trailing


def _process(tmp_path, content: bytes, **kwargs):
    path = tmp_path / "file.edf"
    path.write_bytes(content)
    return path, process_edf_file(path, modality="", **kwargs)


class TestAnnotationLabel:
    @pytest.mark.parametrize(
        "label", ["EDF Annotations", "BDF Annotations", "edf annotations", "EDF  Annotations", "Annotations", "ANNOT"]
    )
    def test_every_spelling_is_an_annotation_signal(self, label):
        assert is_annotation_label(label)

    @pytest.mark.parametrize("label", ["EEG Fp1", "ECG", "Status", "Notes", "", "MISC_1"])
    def test_signals_are_not(self, label):
        assert not is_annotation_label(label)

    def test_the_parser_reads_it_under_the_formats_own_label(self):
        content = build_edf(annotation_labels=("BDF Annotations",))
        header = parse_edf_header(content)
        infos = parse_signal_infos(content, header)
        assert infos[-1].is_annotation_channel
        assert infos[-1].label == "EDF Annotations"


class TestIngestFailsClosed:
    """2a-01 and 6b-03: the four 2a shapes and the three labels, through ``process_edf_file``."""

    def test_a_plain_edf_annotation_signal_is_stripped(self, tmp_path):
        path, result = _process(tmp_path, build_edf(reserved=""), strip_annotation_text=True)
        assert MARK not in path.read_bytes()
        assert result.annotation_text_preserved is False
        assert any(entry.label.encode().startswith(MARK) for entry in result.annotations)

    @pytest.mark.parametrize("label", ["BDF Annotations", "EDF  Annotations", "Annotations"])
    def test_an_oddly_labelled_annotation_signal_is_stripped_and_relabelled(self, tmp_path, label):
        path, result = _process(tmp_path, build_edf(annotation_labels=(label,)), strip_annotation_text=True)
        stored = path.read_bytes()
        assert MARK not in stored
        infos = parse_signal_infos(stored, parse_edf_header(stored))
        assert [info.label for info in infos if info.is_annotation_channel] == ["EDF Annotations"]
        assert b"EDF Annotations" in stored[: 256 * (1 + len(infos))]

    def test_every_annotation_signal_is_stripped(self, tmp_path):
        content = build_edf(annotation_labels=("EDF Annotations", "EDF Annotations"), text_in=(0, 1))
        path, result = _process(tmp_path, content, strip_annotation_text=True)
        assert MARK not in path.read_bytes()
        assert result.annotation_text_preserved is False

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"declared_records": -1, "trailing": b"REPORT " + MARK},
            {"declared_records": 1, "records": 3},
            {"declared_records": 5, "records": 3},
            {"trailing": b"REPORT " + MARK},
        ],
        ids=["count_unknown_ragged", "count_understated", "count_overstated", "trailing_bytes"],
    )
    def test_a_length_the_header_does_not_describe_is_refused(self, tmp_path, kwargs):
        path = tmp_path / "file.edf"
        content = build_edf(**kwargs)
        path.write_bytes(content)
        with pytest.raises(EdfParseError, match="length disagrees"):
            process_edf_file(path, modality="", strip_annotation_text=True)
        assert path.read_bytes() == content, "a refused file is not rewritten"

    def test_an_unknown_count_over_whole_records_is_resolved_into_the_stored_header(self, tmp_path):
        path, result = _process(tmp_path, build_edf(declared_records=-1), strip_annotation_text=True)
        stored = path.read_bytes()
        assert result.header.data_record_count == 3
        assert parse_edf_header(stored).data_record_count == 3
        assert MARK not in stored

    @pytest.mark.parametrize(
        "tal",
        [
            b"+0\x14" + MARK + b"\x14\x00",
            b"+0,5\x14" + MARK + b"\x14\x00",
            b"+0\x14" + MARK + b"\x14 ",
            b" +0\x14" + MARK + b"\x14\x00",
            b"\x00\x00+0\x14" + MARK + b"\x14\x00",
            b"+0\x150,5\x14" + MARK + b"\x14\x00",
            b"0\x14\x14\x00 0.5\x14" + MARK + b"\x14\x00",
            b"\t+0\x14" + MARK + b"\x14\x00",
            b"\x00" * 9 + b"+0\x14" + MARK + b"\x14\x00",
            b"+1e-3\x14" + MARK + b"\x14\x00",
        ]
        + CUT_SHAPES,
        ids=[
            "grammar",
            "decimal_comma",
            "space_terminator",
            "leading_space",
            "leading_nulls",
            "comma_duration",
            "unsigned_onset",
            "leading_tab",
            "nine_nulls",
            "exponent",
            *CUT_SHAPE_IDS,
        ],
    )
    def test_a_signal_carrying_tals_in_an_exporters_shape_is_refused(self, tmp_path, tal):
        content = build_edf(extra_signal=("Events", tal.ljust(60, b"\x00")))
        path = tmp_path / "file.edf"
        path.write_bytes(content)
        with pytest.raises(EdfParseError, match="Signal 4 carries annotation lists"):
            process_edf_file(path, modality="", strip_annotation_text=True)

    def test_full_range_samples_that_open_like_an_onset_are_samples(self, tmp_path):
        # The review's SEEG record: samples spanning the whole 16-bit range whose first bytes read "-0\x14".
        path, result = _process(tmp_path, build_edf(extra_signal=("SEEG A1", FULL_RANGE)), strip_annotation_text=True)
        assert result.header.signal_count == 4
        assert FULL_RANGE in path.read_bytes()

    @pytest.mark.parametrize("onset", [0, 1, 0.5, 1e-5, 2.5e-7, -5, -0.25, 86399.999])
    def test_the_timekeeping_the_strip_writes_reads_back_as_cleared(self, onset):
        tal = _encode_timekeeping_tal(onset)
        assert _TIMEKEEPING_ONLY.fullmatch(tal.rstrip(b"\x00"))
        assert b"e" not in tal

    def test_a_signal_carrying_tals_under_another_label_is_refused(self, tmp_path):
        tal = _tal_record(0, [MARK], 60)
        content = build_edf(extra_signal=("Notes", tal))
        path = tmp_path / "file.edf"
        path.write_bytes(content)
        with pytest.raises(EdfParseError, match="Signal 4 carries annotation lists"):
            process_edf_file(path, modality="", strip_annotation_text=True)

    def test_a_signal_opening_with_a_sign_is_not_taken_for_one(self, tmp_path):
        _, result = _process(tmp_path, build_edf(extra_signal=("Resp", b"+12\x00\x05" * 6)))
        assert result.header.signal_count == 4

    def test_the_flag_is_read_from_the_bytes(self, tmp_path):
        _, kept = _process(tmp_path, build_edf(), strip_annotation_text=False)
        assert kept.annotation_text_preserved is True
        _, nothing_to_keep = _process(tmp_path, build_edf(text_in=()), strip_annotation_text=False)
        assert nothing_to_keep.annotation_text_preserved is False

    def test_a_strip_that_leaves_text_fails(self, tmp_path):
        path = tmp_path / "file.edf"
        path.write_bytes(build_edf())
        with (
            patch("recordings.processors.edf._strip_annotation_text_inplace"),
            pytest.raises(EdfParseError, match="remained"),
        ):
            process_edf_file(path, modality="", strip_annotation_text=True)


class TestUnitAndLeadNumbers:
    """2a-04 and 5b-01, both in the same pass version."""

    def test_an_unknown_unit_is_stored_as_arbitrary_units_and_kept_author_private(self, tmp_path):
        path, result = _process(tmp_path, build_edf(unit="JDOE1970"))
        stored = path.read_bytes()
        assert b"JDOE1970" not in stored
        signals = [info for info in result.signal_infos if not info.is_annotation_channel]
        assert {info.physical_unit for info in signals} == {"a.u."}
        assert {info.source_physical_unit for info in signals} == {"JDOE1970"}

    def test_a_known_unit_is_stored_canonical(self, tmp_path):
        _, result = _process(tmp_path, build_edf(unit="[µV]"))
        assert {info.physical_unit for info in result.signal_infos if not info.is_annotation_channel} == {"uV"}

    @pytest.mark.parametrize(
        ("label", "kind", "canonical"),
        [
            ("ECG 19750312", "ekg", ""),
            ("EKG 4455667788", "ekg", ""),
            ("EMG 1234567", "emg", ""),
            ("ECG123-ECG2", "ekg", ""),
            ("ECG 12", "ekg", "ECG12"),
            ("ECG1-ECG2", "ekg", "ECG1-ECG2"),
            ("EMG12", "emg", "EMG12"),
        ],
    )
    def test_a_lead_number_has_two_digits_at_most(self, label, kind, canonical):
        assert classify_channel(label, kind)[1] == canonical


class TestWirePassFailsClosed:
    """2b-01 and 2b-05: what ``StripAnnotationTextMiddleware`` and ``DeidentifyEDFHeader`` do with what they cannot
    read."""

    def _infos(self, *labels, flagged=True):
        return [
            _SignalInfoLike(label=label, sample_count=30, is_annotation_channel=flagged and is_annotation_label(label))
            for label in labels
        ]

    def test_a_second_annotation_signal_is_zero_filled(self):
        record = _tal_record(0, [], 60) + _tal_record(0, [MARK], 60, timekeeping=False)
        out = StripAnnotationTextMiddleware().transform_record(
            record, self._infos("EDF Annotations", "EDF Annotations"), 2
        )
        assert out[:60].startswith(b"+0\x14\x14\x00")
        assert out[60:] == bytes(60)

    def test_an_unreadable_timekeeping_tal_zero_fills(self):
        record = (b"+0,0\x14\x14\x00+0\x14" + MARK + b"\x14\x00").ljust(60, b"\x00")
        out = StripAnnotationTextMiddleware().transform_record(record, self._infos("EDF Annotations"), 2)
        assert out == bytes(60)

    def test_a_parse_error_zero_fills(self):
        record = _tal_record(0, [MARK], 60)
        with patch("recordings.processors.edf._parse_tal_record", side_effect=ValueError):
            out = StripAnnotationTextMiddleware().transform_record(record, self._infos("EDF Annotations"), 2)
        assert out == bytes(60)

    def test_a_row_written_before_the_predicate_is_still_stripped(self):
        record = _tal_record(0, [MARK], 60)
        out = StripAnnotationTextMiddleware().transform_record(record, self._infos("Annotations", flagged=False), 2)
        assert MARK not in out

    def test_a_signal_whose_record_is_a_tal_is_zero_filled(self):
        record = bytes(60) + _tal_record(0, [MARK], 60, timekeeping=False)
        out = StripAnnotationTextMiddleware().transform_record(record, self._infos("EEG Fp1", "MISC_1"), 2)
        assert out == bytes(120)

    @pytest.mark.parametrize(
        "tal",
        [b"+0,5\x14" + MARK + b"\x14\x00", b"+0\x14" + MARK + b"\x14 ", b" +0\x14" + MARK + b"\x14\x00"],
        ids=["decimal_comma", "space_terminator", "leading_space"],
    )
    def test_a_tal_in_an_exporters_shape_is_zero_filled(self, tal):
        record = bytes(60) + tal.ljust(60, b"\x00")
        out = StripAnnotationTextMiddleware().transform_record(record, self._infos("EEG Fp1", "MISC_1"), 2)
        assert out == bytes(120)

    @pytest.mark.parametrize("tal", CUT_SHAPES, ids=CUT_SHAPE_IDS)
    def test_a_tal_whose_end_is_not_the_records_is_zero_filled(self, tal):
        record = bytes(60) + tal
        out = StripAnnotationTextMiddleware().transform_record(record, self._infos("EEG Fp1", "MISC_1"), 2)
        assert out == bytes(120)

    def test_full_range_samples_are_served_unchanged(self):
        record = bytes(60) + FULL_RANGE
        out = StripAnnotationTextMiddleware().transform_record(record, self._infos("EEG Fp1", "SEEG A1"), 2)
        assert out == record

    @pytest.mark.parametrize("version", [b"SECRET00", b"0       "])
    def test_a_header_it_cannot_parse_is_refused_not_served(self, version):
        content = build_edf()
        header = bytearray(content[: 256 * 5])
        header[0:8] = version
        header[236:244] = b"garbage "  # no record count: the parser gives up
        with pytest.raises(HeaderNotDeidentifiable):
            DeidentifyEDFHeader().transform_header(bytes(header))


# ---------------------------------------------------------------------------
# Through the API
# ---------------------------------------------------------------------------


def _upload(client, content: bytes, *, user_access: str = "", preserve: bool = False):
    from urllib.parse import urlencode

    upload = io.BytesIO(content)
    upload.name = "patient.edf"
    query = urlencode({"user_access": user_access}) if user_access else ""
    resp = client.post(f"{UPLOAD_URL}?{query}", {"file": upload}, format="multipart")
    assert resp.status_code == 202, resp.content
    recording = Recording.objects.get(stored_name=resp.json()["stored_name"])
    with patch("notifications.tasks.send_push_to_user.delay"):
        process_recording(recording.pk, preserve_annotations=preserve)
    recording.refresh_from_db()
    return recording


def _body(client, recording, suffix: str = "", **headers):
    resp = client.get(f"/recordings/api/v1/{recording.stored_name[:32]}/file{suffix}", **headers)
    content = b"".join(resp.streaming_content) if hasattr(resp, "streaming_content") else resp.content
    return resp.status_code, content


@pytest.fixture
def storage(tmp_path):
    with override_settings(
        RECORDINGS_STAGING_PATH=str(tmp_path / "staging"), RECORDINGS_UPLOAD_PATH=str(tmp_path / "uploads")
    ):
        yield tmp_path


@pytest.mark.django_db
class TestThroughTheApi:
    def test_an_oddly_labelled_signal_reaches_no_reader(self, storage, make_user):
        author, raw, deid = make_user(), make_user(), make_user()
        client = Client()
        client.force_login(author)
        recording = _upload(
            client, build_edf(annotation_labels=("Annotations",)), user_access=f"{raw.pk}:r,raw;{deid.pk}:r"
        )
        assert recording.status == Recording.Status.READY
        for reader in (raw, deid):
            client.force_login(reader)
            status, body = _body(client, recording)
            assert status == 200
            assert MARK not in body

    @pytest.mark.parametrize(
        "kwargs", [{"declared_records": -1, "trailing": MARK}, {"trailing": MARK}], ids=["unknown", "trailing"]
    )
    def test_a_length_mismatch_is_failed_with_the_reason(self, storage, make_user, kwargs):
        client = Client()
        client.force_login(make_user())
        recording = _upload(client, build_edf(**kwargs))
        assert recording.status == Recording.Status.FAILED
        assert "length disagrees" in recording.processing_error

    def test_a_preserved_second_signal_reaches_no_de_identifying_reader(self, storage, make_user):
        author, deid = make_user(), make_user()
        client = Client()
        client.force_login(author)
        content = build_edf(annotation_labels=("EDF Annotations", "EDF Annotations"), text_in=(1,))
        recording = _upload(client, content, user_access=f"{deid.pk}:r", preserve=True)
        meta = RecordingMeta.objects.get(object_id=str(recording.pk))
        assert meta.annotation_text_preserved is True
        client.force_login(deid)
        for suffix, headers in (("", {}), ("", {"HTTP_RANGE": "bytes=0-"}), ("/slice", {})):
            status, body = _body(client, recording, suffix, **headers)
            assert status in (200, 206)
            assert MARK not in body

    def test_a_header_the_pass_cannot_rewrite_is_refused(self, storage, make_user):
        author, deid = make_user(), make_user()
        client = Client()
        client.force_login(author)
        recording = _upload(client, build_edf(), user_access=f"{deid.pk}:r")
        client.force_login(deid)
        with patch("recordings.processors.edf._build_clean_header", side_effect=ValueError("a bug in the pass")):
            for suffix, headers in (("", {}), ("", {"HTTP_RANGE": "bytes=0-"}), ("/slice?t_start=1", {})):
                status, body = _body(client, recording, suffix, **headers)
                assert status == 403
                assert json.loads(body)["code"] == "recording_not_deidentifiable"

    def test_the_stored_file_is_dated_at_the_epoch(self, storage, make_user):
        client = Client()
        client.force_login(make_user())
        recording = _upload(client, build_edf())
        assert os.stat(recording.file_path).st_mtime == 0

    def test_the_unit_original_is_served_to_the_author_alone(self, storage, make_user):
        author, reader = make_user(), make_user()
        client = Client()
        client.force_login(author)
        recording = _upload(client, build_edf(unit="JDOE1970"), user_access=f"{reader.pk}:r")
        url = f"/recordings/api/v1/{recording.stored_name[:32]}"
        own = client.get(url).json()["meta"]["signals"]
        assert {row["source_physical_unit"] for row in own if not row["is_annotation_channel"]} == {"JDOE1970"}
        client.force_login(reader)
        theirs = client.get(url).json()["meta"]["signals"]
        assert {row["source_physical_unit"] for row in theirs} == {None}
        assert b"JDOE1970" not in json.dumps(theirs).encode()


def _grant(recording, reader):
    ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
    AccessRight.objects.create(
        content_type=ct,
        object_id=str(recording.pk),
        access_giver=recording.author,
        access_target=reader,
        can_read=True,
        apply_middleware=True,
    )


@pytest.mark.django_db
class TestStoredByAnOlderPass:
    """2b-17 and 2b-05: a stored file whose length disagrees with its header, as an older pass left one."""

    def _older(self, storage, make_user):
        author, reader = make_user(), make_user()
        client = Client()
        client.force_login(author)
        recording = _upload(client, build_edf(), user_access=f"{reader.pk}:r")
        path = Path(recording.file_path)
        stored = path.read_bytes()
        header = parse_edf_header(stored)
        parse_signal_infos(stored, header)
        # A record past the declared count, holding text: shape (c) of 2a-01.
        extra = stored[-header.record_byte_size :].replace(b"\x00" * (len(MARK) + 9), b"+0\x14" + MARK + b"\x14\x00", 1)
        path.write_bytes(stored + extra)
        return client, recording, reader

    def test_the_slice_route_refuses_it(self, storage, make_user):
        client, recording, reader = self._older(storage, make_user)
        client.force_login(reader)
        status, body = _body(client, recording, "/slice?t_start=1")
        assert status == 422
        assert MARK not in body

    def test_the_authors_slice_is_cut_from_the_declared_records(self, storage, make_user):
        client, recording, _ = self._older(storage, make_user)
        status, body = _body(client, recording, "/slice?t_start=1")
        assert status == 200
        assert MARK not in body

    def test_a_de_identifying_download_refuses_it(self, storage, make_user):
        client, recording, reader = self._older(storage, make_user)
        client.force_login(reader)
        status, body = _body(client, recording)
        assert status == 403
        assert json.loads(body)["code"] == "recording_layout_mismatch"

    def test_the_sweep_names_it(self, storage, make_user):
        _, recording, _ = self._older(storage, make_user)
        out = io.StringIO()
        call_command("check_stored_recordings", "--format", "json", stdout=out)
        [row] = json.loads(out.getvalue())["recordings"]
        assert row == {"recording": recording.stored_name[:32], "problems": ["layout", "times"]}


@pytest.mark.django_db
class TestStoredBeforeChannelCleaning:
    """A file a pass before version 3 stored, or one stored before the pass was recorded, names channels as written."""

    def _stored(self, make_user, version):
        author, reader = make_user(), make_user()
        client = Client()
        client.force_login(author)
        recording = _upload(client, build_edf(), user_access=f"{reader.pk}:r")
        RecordingMeta.objects.filter(object_id=str(recording.pk)).update(deidentification_version=version)
        return client, recording, reader

    @pytest.mark.parametrize("version", [0, 2])
    def test_a_de_identified_reader_is_refused_the_version_surfaces(self, storage, make_user, version):
        client, recording, reader = self._stored(make_user, version)
        client.force_login(reader)
        base = f"/recordings/api/v1/{recording.stored_name[:32]}/versions"
        assert client.get(base).status_code == 403
        assert client.get(f"{base}/source/signal?channels=Fp1").status_code == 403

    def test_the_author_still_lists_versions(self, storage, make_user):
        client, recording, _ = self._stored(make_user, 0)
        assert client.get(f"/recordings/api/v1/{recording.stored_name[:32]}/versions").status_code == 200

    def test_a_current_pass_is_listed_for_the_reader(self, storage, make_user):
        client, recording, reader = self._stored(make_user, 11)
        client.force_login(reader)
        assert client.get(f"/recordings/api/v1/{recording.stored_name[:32]}/versions").status_code == 200


@pytest.mark.django_db
class TestCheckStoredRecordings:
    def test_a_clean_file_is_not_named(self, storage, make_user):
        client = Client()
        client.force_login(make_user())
        _upload(client, build_edf())
        out = io.StringIO()
        call_command("check_stored_recordings", "--format", "json", stdout=out)
        assert json.loads(out.getvalue())["recordings"] == []

    def test_text_an_older_pass_left_is_named(self, storage, make_user):
        client = Client()
        client.force_login(make_user())
        recording = _upload(client, build_edf())
        # What the version-10 pass wrote for a plain EDF: the header rewritten, the text left in place.
        Path(recording.file_path).write_bytes(_reheadered(build_edf(reserved="")))
        os.utime(recording.file_path, (0, 0))
        out = io.StringIO()
        call_command("check_stored_recordings", "--format", "json", stdout=out)
        [row] = json.loads(out.getvalue())["recordings"]
        assert row["problems"] == ["text"]

    def test_text_the_record_declares_is_not_a_finding(self, storage, make_user):
        client = Client()
        client.force_login(make_user())
        _upload(client, build_edf(), preserve=True)
        out = io.StringIO()
        call_command("check_stored_recordings", "--format", "json", stdout=out)
        assert json.loads(out.getvalue())["recordings"] == []

    def test_an_empty_stored_file_is_a_layout_finding(self, storage, make_user):
        client = Client()
        client.force_login(make_user())
        recording = _upload(client, build_edf())
        Path(recording.file_path).write_bytes(b"")
        os.utime(recording.file_path, (0, 0))
        out = io.StringIO()
        call_command("check_stored_recordings", "--format", "json", stdout=out)
        [row] = json.loads(out.getvalue())["recordings"]
        assert row["problems"] == ["layout"]

    def test_a_linked_files_times_are_not_a_finding(self, tmp_path):
        from recordings.management.commands.check_stored_recordings import check_file

        path = tmp_path / "linked.edf"
        path.write_bytes(build_edf(text_in=()))
        os.utime(path, (1793698887, 1793698887))
        assert check_file(path, linked=True, text_recorded=False) == []
        assert check_file(path, linked=False, text_recorded=False) == ["times"]

    def test_reset_file_times(self, storage, make_user):
        client = Client()
        client.force_login(make_user())
        recording = _upload(client, build_edf())
        os.utime(recording.file_path, (1793698887, 1793698887))
        out = io.StringIO()
        call_command("check_stored_recordings", "--reset-file-times", "--format", "json", stdout=out)
        assert json.loads(out.getvalue()) == {"recordings": [], "missing": 0, "reset": 1}
        assert os.stat(recording.file_path).st_mtime == 0


def _reheadered(content: bytes) -> bytes:
    """*content* with the identification fields blanked, as any pass writes them, and its records untouched."""
    return content[:8] + b"X X X X".ljust(80) + b"Startdate X X X X".ljust(80) + content[168:]


@pytest.mark.django_db
def test_signal_rows_keep_the_unit_original(storage, make_user):
    client = Client()
    client.force_login(make_user())
    recording = _upload(client, build_edf(unit="mmHg "))
    rows = SignalInfo.objects.filter(meta__object_id=str(recording.pk), is_annotation_channel=False)
    assert {row.physical_unit for row in rows} == {"mmHg"}
    assert {row.source_physical_unit for row in rows} == {"mmHg"}


def _recovered_samples(resp, info) -> bytes:
    """The digital bytes a signal-route frame decodes back to, for *info*'s physical range."""
    import numpy as np

    body = resp.getvalue()
    length = int.from_bytes(body[:4], "little")
    values = np.frombuffer(body[4 + length :], dtype="<f4").astype(np.float64)
    gain = (info.physical_max - info.physical_min) / (info.digital_max - info.digital_min)
    return np.rint((values - info.physical_min) / gain + info.digital_min).astype("<i2").tobytes()


@pytest.mark.django_db
class TestSignalRouteOnAnOlderFile:
    """S-H2 on ``/versions/source/signal``: a stored file a pass before version 11 left with TALs in a signal
    under a signal label, and with its source unit text, reaches a de-identifying reader as ``/file`` serves it."""

    def _older(self, storage, make_user):
        author, reader = make_user(), make_user()
        client = Client()
        client.force_login(author)
        recording = _upload(client, build_edf(extra_signal=("Resp", b"\x01\x02" * 30)), user_access=f"{reader.pk}:r")
        path = Path(recording.file_path)
        stored = bytearray(path.read_bytes())
        header = parse_edf_header(bytes(stored))
        infos = parse_signal_infos(bytes(stored), header)
        index = next(i for i, s in enumerate(infos) if not s.is_annotation_channel and s.sample_count == 30)
        offset = sum(s.sample_count * 2 for s in infos[:index])
        tal = (b"+0\x14" + MARK + b" seizure\x14\x00").ljust(60, b"\x00")
        for record in range(header.data_record_count):
            base = header.header_record_bytes + record * header.record_byte_size + offset
            stored[base : base + 60] = tal
        path.write_bytes(bytes(stored))
        SignalInfo.objects.filter(meta__object_id=str(recording.pk), is_annotation_channel=False).update(
            physical_unit="JDOE uV"
        )
        return client, recording, author, reader, infos[index]

    def _signal(self, client, recording, name):
        return client.get(f"/recordings/api/v1/{recording.stored_name[:32]}/versions/source/signal?channels={name}")

    def test_a_de_identifying_reader_gets_no_text(self, storage, make_user):
        client, recording, _, reader, info = self._older(storage, make_user)
        client.force_login(reader)
        resp = self._signal(client, recording, info.label.strip())
        assert resp.status_code == 200
        assert MARK not in _recovered_samples(resp, info)

    def test_the_author_reads_the_stored_samples(self, storage, make_user):
        client, recording, author, _, info = self._older(storage, make_user)
        client.force_login(author)
        resp = self._signal(client, recording, info.label.strip())
        assert MARK in _recovered_samples(resp, info)

    def test_a_grantee_gets_the_canonical_unit(self, storage, make_user):
        client, recording, _, reader, _ = self._older(storage, make_user)
        client.force_login(reader)
        signals = client.get(f"/recordings/api/v1/{recording.stored_name[:32]}").json()["meta"]["signals"]
        assert b"JDOE" not in json.dumps(signals).encode()
        assert {row["physical_unit"] for row in signals if not row["is_annotation_channel"]} == {"a.u."}
