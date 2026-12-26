"""What the ingest passes hold in memory: a block of the file, never the file (2a-05)."""

import hashlib
import tracemalloc
from types import SimpleNamespace

import pytest

from recordings import container, linked
from recordings.container import ContainerError, detach_footer
from recordings.linked import LinkedSourceError, read_linked_edf
from recordings.processors import edf, redither
from recordings.processors.edf import (
    EdfParseError,
    parse_annotations,
    parse_edf_header,
    parse_signal_infos,
    process_edf_file,
)
from recordings.processors.redither import redither_edf
from recordings.tests.test_annotation_text_fail_closed import build_edf
from recordings.tests.test_edf_processor import _make_edf_header, _make_edfplus_file, _make_tal

MIB = 1024 * 1024


def _large_file(path, *, rec_duration, n_records, version=b"0       ", width=2):
    """About 24 MiB of silence in 16 channels at 256 Hz, the channels out of canonical order."""
    labels = ["Fp2", "Fp1", "F4", "F3", "C4", "C3", "P4", "P3", "O2", "O1", "F8", "F7", "T4", "T3", "T6", "T5"]
    signals = [{"label": f"EEG {label}", "sample_count": int(256 * rec_duration)} for label in labels]
    header = _make_edf_header(version=version, signals=signals, n_records=n_records, rec_duration=rec_duration)
    with path.open("wb") as handle:
        handle.write(header)
        handle.truncate(len(header) + n_records * 16 * int(256 * rec_duration) * width)
    return path


def _peak(run) -> float:
    tracemalloc.start()
    try:
        run()
        return tracemalloc.get_traced_memory()[1] / MIB
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize(("rec_duration", "n_records"), [(1.0, 3000), (10.0, 300), (0.5, 6000)])
def test_the_pass_does_not_hold_the_file(tmp_path, rec_duration, n_records):
    path = _large_file(tmp_path / "large.edf", rec_duration=rec_duration, n_records=n_records)
    process_edf_file(path, strip_annotation_text=True, modality="eeg")  # imports and caches first
    path = _large_file(path, rec_duration=rec_duration, n_records=n_records)
    assert path.stat().st_size > 23 * MIB
    assert _peak(lambda: process_edf_file(path, strip_annotation_text=True, modality="eeg")) < 4
    assert [entry.name for entry in tmp_path.iterdir()] == ["large.edf"]


def test_the_redither_does_not_hold_the_file(tmp_path, monkeypatch):
    monkeypatch.setattr(redither, "_BLOCK_BYTES", 256 * 1024)
    path = _large_file(tmp_path / "large.edf", rec_duration=1.0, n_records=3000)
    assert _peak(lambda: redither_edf(path)) < 8


def test_reading_a_linked_file_does_not_hold_it(tmp_path, monkeypatch):
    monkeypatch.setattr(linked, "_BLOCK_BYTES", 256 * 1024)
    path = _large_file(tmp_path / "large.edf", rec_duration=1.0, n_records=3000)
    read_linked_edf(path, modality="eeg")  # imports and caches first
    assert _peak(lambda: read_linked_edf(path, modality="eeg")) < 4


@pytest.mark.parametrize("block", [1, 100, 4 * MIB])
@pytest.mark.parametrize(
    "content",
    [
        build_edf(annotation_labels=("EDF Annotations", "EDF Annotations"), text_in=(0, 1), records=5),
        _make_edfplus_file(n_records=4, discontinuous=True, onsets=[0.0, 5.0, 10.0, 15.0]),
    ],
    ids=["two-annotation-signals", "gaps"],
)
def test_a_linked_file_read_in_blocks_answers_as_one_read_whole(tmp_path, monkeypatch, content, block):
    monkeypatch.setattr(linked, "_BLOCK_BYTES", block)
    path = tmp_path / "x.edf"
    path.write_bytes(content)
    result, digest = read_linked_edf(path, modality="eeg")
    header = parse_edf_header(content)
    annotations, gaps = parse_annotations(content, header, parse_signal_infos(content, header))
    assert annotations or gaps
    assert (result.annotations, result.gaps) == (annotations, gaps)
    assert digest == hashlib.sha256(content).hexdigest()
    assert result.header.header_record_bytes == header.header_record_bytes


def test_a_linked_file_that_shrinks_while_it_is_read_is_refused(tmp_path, monkeypatch):
    path = _large_file(tmp_path / "x.edf", rec_duration=1.0, n_records=4)
    size = path.stat().st_size
    monkeypatch.setattr(linked.os, "fstat", lambda fd: SimpleNamespace(st_size=size))
    with path.open("r+b") as handle:
        handle.truncate(size - 100)
    with pytest.raises(LinkedSourceError, match="changed while"):
        read_linked_edf(path, modality="eeg")


@pytest.mark.parametrize("count", [b"-1  ", b"-2  "])
def test_a_negative_signal_count_is_refused_by_name(tmp_path, count):
    path = _large_file(tmp_path / "x.edf", rec_duration=1.0, n_records=4)
    with path.open("r+b") as handle:
        handle.seek(252)
        handle.write(count)
    with pytest.raises(LinkedSourceError, match="x.edf is .* do not account for"):
        read_linked_edf(path, modality="eeg")


def test_a_restructured_file_that_cannot_be_written_leaves_the_original(tmp_path, monkeypatch):
    path = _large_file(tmp_path / "large.edf", rec_duration=2.0, n_records=2)
    before = path.read_bytes()

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(edf.os, "replace", fail)
    with pytest.raises(OSError, match="disk full"):
        process_edf_file(path, modality="eeg")
    assert path.read_bytes() == before
    assert [entry.name for entry in tmp_path.iterdir()] == ["large.edf"]


def test_an_empty_file_is_refused_as_any_unreadable_one(tmp_path):
    path = tmp_path / "empty.edf"
    path.touch()
    with pytest.raises(EdfParseError):
        process_edf_file(path, modality="eeg")


def test_too_many_records_are_refused(tmp_path, monkeypatch):
    path = _large_file(tmp_path / "x.edf", rec_duration=1.0, n_records=4)
    monkeypatch.setattr(edf, "MAX_DATA_RECORDS", 3)
    with pytest.raises(EdfParseError, match="data records"):
        process_edf_file(path, modality="eeg")


def test_the_record_limit_holds_after_a_split(tmp_path, monkeypatch):
    """Two records of three seconds are stored as six, so a few long records must not pass for a small file."""
    path = _large_file(tmp_path / "x.edf", rec_duration=3.0, n_records=2)
    before = path.read_bytes()
    monkeypatch.setattr(edf, "MAX_DATA_RECORDS", 5)
    with pytest.raises(EdfParseError, match="one-second data records"):
        process_edf_file(path, modality="eeg")
    assert path.read_bytes() == before
    monkeypatch.setattr(edf, "MAX_DATA_RECORDS", 6)
    assert process_edf_file(path, modality="eeg").header.data_record_count == 6


@pytest.mark.parametrize(("rec_duration", "n_records"), [(1.0, 200_000), (100.0, 2_000), (0.5, 400_000)])
def test_the_pass_holds_little_per_record(tmp_path, rec_duration, n_records):
    """200,000 records as stored: a list of their onsets alone is over 6 MiB."""
    path = tmp_path / "x.edf"
    signals = [{"label": "EEG Fp1", "sample_count": int(2 * rec_duration)}]
    header = _make_edf_header(signals=signals, n_records=n_records, rec_duration=rec_duration)
    path.write_bytes(header + bytes(n_records * int(2 * rec_duration) * 2))
    assert _peak(lambda: process_edf_file(path, strip_annotation_text=True, modality="eeg")) < 5


def test_too_many_gaps_are_refused(tmp_path, monkeypatch):
    path = tmp_path / "x.edf"
    content = _make_edfplus_file(n_records=4, discontinuous=True, onsets=[0.0, 5.0, 10.0, 15.0])
    path.write_bytes(content)
    monkeypatch.setattr(edf, "MAX_GAPS", 2)
    with pytest.raises(EdfParseError, match="gaps"):
        process_edf_file(path, modality="eeg")
    assert path.read_bytes() == content
    monkeypatch.setattr(edf, "MAX_GAPS", 3)
    assert len(process_edf_file(path, modality="eeg").gaps) == 3


def test_a_footer_past_the_limit_is_refused_unread(tmp_path, monkeypatch):
    reserved = "EDF EC:512:2"
    path = tmp_path / "x.edf"
    path.write_bytes(_make_edf_header(reserved=reserved) + bytes(4096))
    monkeypatch.setattr(container, "_MAX_FOOTER_KIB", 1)
    with pytest.raises(ContainerError, match="larger than"):
        detach_footer(path)


@pytest.mark.parametrize("limit", [2, 5])
def test_too_many_annotations_are_refused(tmp_path, monkeypatch, limit):
    """Within one record (three in each of two) and over the file."""
    path = tmp_path / "x.edf"
    path.write_bytes(_make_edfplus_file(tals_per_record=[[_make_tal(0.1 * i, "a") for i in range(3)]] * 2))
    monkeypatch.setattr(edf, "MAX_ANNOTATIONS", limit)
    with pytest.raises(EdfParseError, match="annotations"):
        process_edf_file(path, modality="eeg")
