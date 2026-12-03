"""What the EMG converter writes passes ingest, where the program is installed beside the platform.

The platform ships no converter, so these run only in an environment that has ``emg2edf``; elsewhere they are
skipped. They hold the one thing neither side's own tests can: that an EDF the program writes is one the parser
reads and the de-identification pass keeps the channel of.
"""

from __future__ import annotations

import struct
import wave
from pathlib import Path

import pytest

from recordings.converters import csv2edf
from recordings.converters.command import ConverterDeclined, build
from recordings.processors.edf import parse_edf_header, parse_signal_infos, process_edf_file

pytest.importorskip("emg2edf")

EMG2EDF = {
    "command": ["{python}", "-m", "emg2edf", "--in", "{input}", "--out", "{output}"],
    "requires": "emg2edf",
    "declined_status": 3,
    "modality": "emg",
}

# A vendor header as an export writes it, patient fields included.
_SIERRA = (
    "Test Name;EMG+\r\nPatient Name;Testperson Example\r\nHicut;10000\r\nLocut;30\r\n"
    "ms/Sample;0,015625\r\nSamples;640\r\nTrace Data (µV);1,5\r\n" + ";-2,25\r\n" * 639
)


def _wav(path: Path) -> Path:
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(44100)
        out.writeframes(struct.pack("<4410h", *([100, -100] * 2205)))
    return path


def _stored(edf_path: Path) -> tuple[bytes, list]:
    process_edf_file(edf_path, modality="emg")
    data = edf_path.read_bytes()
    return data, parse_signal_infos(data, parse_edf_header(data))


def test_a_converted_wav_is_ingested_with_its_channel_named(tmp_path):
    edf_path, sidecar = build(EMG2EDF)(_wav(tmp_path / "Testperson Example.wav"), tmp_path / "out")
    assert sidecar is None
    data, signals = _stored(edf_path)
    assert [s.label for s in signals] == ["EMG"]
    assert signals[0].sampling_rate == 44100
    assert b"Testperson" not in data


def test_a_vendor_csv_reaches_the_converter_through_the_fallback(tmp_path, settings):
    settings.RECORDING_CSV_FALLBACK = EMG2EDF
    source = tmp_path / "export.csv"
    source.write_text(_SIERRA, encoding="utf-8")
    edf_path, _ = csv2edf.convert(source, tmp_path / "out")
    data, signals = _stored(edf_path)
    assert [s.label for s in signals] == ["EMG"]
    assert signals[0].sampling_rate == 64000
    assert b"Testperson" not in data


def test_a_text_file_that_is_no_export_is_declined(tmp_path):
    source = tmp_path / "notes.txt"
    source.write_text("read me")
    with pytest.raises(ConverterDeclined):
        build(EMG2EDF)(source, tmp_path / "out")
