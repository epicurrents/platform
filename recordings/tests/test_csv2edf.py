"""Tests for the CSV → EDF converter and its subconverter registry."""

from pathlib import Path

import pytest

from recordings.converters import csv2edf
from recordings.converters.csv2edf import (
    CsvConvertError,
    TremsysAccConverter,
    _read_csv_document,
    convert,
    register_csv_subconverter,
)
from recordings.processors.edf import EdfChannel, parse_edf_header, parse_signal_infos


def _tremsys_csv(rows: int = 250, fs: int = 100) -> str:
    """Build a tremsys_acc-format CSV: LF comment block, then CRLF data rows."""
    comments = "\n".join(["# source: rec.xlsx", f"# resampled_fs: {fs}", "# method: nearest-neighbour"])
    header = "time,leftwrist_x[m/s2],leftwrist_y[m/s2],leftwrist_z[m/s2]"
    body = "\r\n".join(f"{i / fs:.4f},{0.01 * i:.6f},{-0.02 * i:.6f},{9.81 + 0.001 * i:.6f}" for i in range(rows))
    return comments + "\n" + header + "\r\n" + body + "\r\n"


def _write(tmp_path: Path, text: str, name: str = "rec.csv") -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


@pytest.fixture
def clean_registry():
    """Restore the project-subconverter registry after a test mutates it."""
    saved = list(csv2edf._REGISTERED_SUBCONVERTERS)
    yield
    csv2edf._REGISTERED_SUBCONVERTERS[:] = saved


class _DummyConverter:
    """A subconverter that claims every document — used to test precedence."""

    name = "dummy"

    def detect(self, doc):
        return True

    def build(self, doc):
        return [EdfChannel("dummy", "uV", 100, [0.0] * 200)]


def test_read_csv_document_splits_comments_header_data(tmp_path):
    doc = _read_csv_document(_write(tmp_path, _tremsys_csv(rows=10)))
    assert doc.comments["resampled_fs"] == "100"
    assert doc.comments["method"] == "nearest-neighbour"
    assert doc.header[0] == "time"
    assert len(doc.header) == 4
    assert len(doc.columns["time"]) == 10


def test_non_numeric_cell_raises(tmp_path):
    bad = "# resampled_fs: 100\ntime,leftwrist_x[m/s2]\r\n0.0,abc\r\n"
    with pytest.raises(CsvConvertError):
        _read_csv_document(_write(tmp_path, bad))


def test_tremsys_detect_accepts_known_layout(tmp_path):
    doc = _read_csv_document(_write(tmp_path, _tremsys_csv(rows=10)))
    assert TremsysAccConverter().detect(doc) is True


def test_tremsys_detect_rejects_other_layout(tmp_path):
    doc = _read_csv_document(_write(tmp_path, "a,b\n1,2\n3,4\n", name="other.csv"))
    assert TremsysAccConverter().detect(doc) is False


def test_convert_produces_parseable_edf(tmp_path):
    edf_path, sidecar = convert(_write(tmp_path, _tremsys_csv(rows=250)), tmp_path)
    assert sidecar is None
    data = edf_path.read_bytes()
    header = parse_edf_header(data)
    sigs = parse_signal_infos(data, header)
    assert header.data_record_count == 2  # 250 samples at 100 Hz → 2 full records
    assert header.data_record_duration == pytest.approx(1.0)
    assert [s.label for s in sigs] == ["leftwrist_x", "leftwrist_y", "leftwrist_z"]
    assert all(s.physical_unit == "m/s2" for s in sigs)
    assert all(s.sample_count == 100 for s in sigs)


def test_convert_unrecognised_format_raises(tmp_path):
    path = _write(tmp_path, "alpha,beta\n1,2\n3,4\n", name="weird.csv")
    with pytest.raises(CsvConvertError):
        convert(path, tmp_path)


def test_registered_subconverter_takes_precedence(tmp_path, clean_registry):
    register_csv_subconverter(_DummyConverter())
    edf_path, _ = convert(_write(tmp_path, _tremsys_csv()), tmp_path)
    data = edf_path.read_bytes()
    sigs = parse_signal_infos(data, parse_edf_header(data))
    # The registered dummy runs before the built-in tremsys_acc.
    assert [s.label for s in sigs] == ["dummy"]


# ── RECORDING_CSV_FALLBACK ───────────────────────────────────────────────────


class _FallbackRecorder:
    """A fallback converter that records what it was handed and writes a stand-in EDF."""

    def __init__(self):
        self.calls: list[Path] = []

    def __call__(self, input_path: Path, output_dir: Path):
        self.calls.append(input_path)
        edf_path = output_dir / "fallback.edf"
        edf_path.write_bytes(b"0")
        return edf_path, {"events": []}


# A vendor export the generic parse refuses: key;value rows and decimal commas.
_SEMICOLON_EXPORT = "Test Name;EMG+\r\nms/Sample;0,015625\r\nSamples;2\r\nTrace Data (µV);1,5\r\n;-2,25\r\n"


def test_a_csv_the_parse_refuses_goes_to_the_fallback(tmp_path, settings):
    fallback = _FallbackRecorder()
    settings.RECORDING_CSV_FALLBACK = fallback
    path = _write(tmp_path, _SEMICOLON_EXPORT, name="export.csv")
    edf_path, sidecar = convert(path, tmp_path)
    assert fallback.calls == [path]
    assert edf_path.name == "fallback.edf"
    assert sidecar == {"events": []}


def test_a_csv_no_subconverter_accepts_goes_to_the_fallback(tmp_path, settings):
    fallback = _FallbackRecorder()
    settings.RECORDING_CSV_FALLBACK = fallback
    path = _write(tmp_path, "alpha,beta\n1,2\n3,4\n", name="weird.csv")
    convert(path, tmp_path)
    assert fallback.calls == [path]


def test_a_known_format_stays_in_process_with_a_fallback_set(tmp_path, settings):
    fallback = _FallbackRecorder()
    settings.RECORDING_CSV_FALLBACK = fallback
    edf_path, sidecar = convert(_write(tmp_path, _tremsys_csv()), tmp_path)
    assert fallback.calls == []
    assert sidecar is None
    data = edf_path.read_bytes()
    assert parse_signal_infos(data, parse_edf_header(data))[0].label == "leftwrist_x"


def test_a_fallback_returning_a_path_alone_has_no_sidecar(tmp_path, settings):
    def fallback(input_path: Path, output_dir: Path) -> Path:
        edf_path = output_dir / "fallback.edf"
        edf_path.write_bytes(b"0")
        return edf_path

    settings.RECORDING_CSV_FALLBACK = fallback
    assert convert(_write(tmp_path, _SEMICOLON_EXPORT, name="export.csv"), tmp_path)[1] is None


def test_without_a_fallback_the_parse_error_stands(tmp_path, settings):
    settings.RECORDING_CSV_FALLBACK = None
    with pytest.raises(CsvConvertError, match="Non-numeric"):
        convert(_write(tmp_path, _SEMICOLON_EXPORT, name="export.csv"), tmp_path)


def test_a_command_spec_fallback_runs_the_program(tmp_path, settings):
    script = tmp_path / "fake_converter.py"
    script.write_text(
        "import sys, pathlib\n"
        "out = pathlib.Path(sys.argv[sys.argv.index('--out') + 1])\n"
        "out.mkdir(parents=True, exist_ok=True)\n"
        "(out / 'recording.edf').write_bytes(b'0')\n"
    )
    settings.RECORDING_CSV_FALLBACK = {"command": ["{python}", str(script), "--in", "{input}", "--out", "{output}"]}
    edf_path, sidecar = convert(_write(tmp_path, _SEMICOLON_EXPORT, name="export.csv"), tmp_path / "out")
    assert edf_path.name == "recording.edf"
    assert sidecar is None


def test_a_fallback_that_cannot_be_resolved_leaves_a_known_format_alone(tmp_path, settings):
    settings.RECORDING_CSV_FALLBACK = {"command": "not a list"}
    edf_path, _ = convert(_write(tmp_path, _tremsys_csv()), tmp_path)
    data = edf_path.read_bytes()
    assert parse_signal_infos(data, parse_edf_header(data))[0].label == "leftwrist_x"


def _declining_fallback(tmp_path: Path) -> dict:
    """A command spec whose program declines every file with status 3."""
    script = tmp_path / "declining_converter.py"
    script.write_text("import sys\nprint('not one of mine', file=sys.stderr)\nsys.exit(3)\n")
    return {"command": ["{python}", str(script), "--in", "{input}", "--out", "{output}"], "declined_status": 3}


def test_a_declining_fallback_leaves_the_parse_error_standing(tmp_path, settings):
    """A built-in format with one bad cell is reported as that, not as a file the other program does not know."""
    settings.RECORDING_CSV_FALLBACK = _declining_fallback(tmp_path)
    broken = _tremsys_csv() + "0.5,oops,1,1\r\n"
    with pytest.raises(CsvConvertError, match="Non-numeric value 'oops'"):
        convert(_write(tmp_path, broken), tmp_path / "out")


def test_a_declining_fallback_leaves_the_unrecognised_error_standing(tmp_path, settings):
    settings.RECORDING_CSV_FALLBACK = _declining_fallback(tmp_path)
    with pytest.raises(CsvConvertError, match="No CSV subconverter recognised"):
        convert(_write(tmp_path, "alpha,beta\n1,2\n3,4\n", name="weird.csv"), tmp_path / "out")


def test_a_fallback_that_fails_on_its_own_format_reports_its_own_error(tmp_path, settings):
    from recordings.converters.command import CommandConverterError

    spec = _declining_fallback(tmp_path)
    spec["declined_status"] = 4
    settings.RECORDING_CSV_FALLBACK = spec
    with pytest.raises(CommandConverterError, match="not one of mine"):
        convert(_write(tmp_path, _SEMICOLON_EXPORT, name="export.csv"), tmp_path / "out")
