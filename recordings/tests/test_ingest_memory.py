"""What the ingest passes hold in memory: a block of the file, never the file (2a-05)."""

import tracemalloc

import pytest

from recordings import container
from recordings.container import ContainerError, detach_footer
from recordings.processors import edf, redither
from recordings.processors.edf import EdfParseError, process_edf_file
from recordings.processors.redither import redither_edf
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
