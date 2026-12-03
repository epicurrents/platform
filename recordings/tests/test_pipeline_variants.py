"""Kept variants: the channel a stage keeps beside the one it changed, and the header a pass leaves alone."""

import pytest

from recordings.pipeline import keep_variants
from recordings.processors.edf import (
    _build_clean_header,
    deidentify_signal_infos,
    parse_edf_header,
    parse_signal_infos,
)

_SAMPLES = 4
_WIDTHS = (16, 80, 8, 8, 8, 8, 8, 80, 8, 32)


def _edf(labels, *, records=2, annotation_samples=8):
    """A small EDF whose channel *i* holds the byte ``i + 1`` throughout, so a moved block is visible."""
    counts = [annotation_samples if label == "EDF Annotations" else _SAMPLES for label in labels]
    values = [
        labels,
        ["AgCl"] * len(labels),
        ["uV"] * len(labels),
        ["-3276.8"] * len(labels),
        ["3276.7"] * len(labels),
        ["-32768"] * len(labels),
        ["32767"] * len(labels),
        ["HP:0.5Hz"] * len(labels),
        counts,
        [""] * len(labels),
    ]
    signal_header = b"".join(
        str(value).ljust(width).encode("ascii") for row, width in zip(values, _WIDTHS, strict=True) for value in row
    )
    general = (
        "0".ljust(8)
        + "X X X X".ljust(80)
        + "Startdate X X X X".ljust(80)
        + "01.01.85"
        + "00.00.00"
        + str(256 + 256 * len(labels)).ljust(8)
        + ("EDF+C" if "EDF Annotations" in labels else "").ljust(44)
        + str(records).ljust(8)
        + "1".ljust(8)
        + str(len(labels)).ljust(4)
    ).encode("ascii")
    record = b"".join(bytes([index + 1]) * (count * 2) for index, count in enumerate(counts))
    return general + signal_header, record * records


def _labels(header):
    return [info.label.strip() for info in parse_signal_infos(header, parse_edf_header(header))]


def _blocks(header, signals):
    """The first record's bytes for each channel, by position."""
    infos = parse_signal_infos(header, parse_edf_header(header))
    blocks, offset = [], 0
    for info in infos:
        blocks.append(signals[offset : offset + info.sample_count * 2])
        offset += info.sample_count * 2
    return blocks


class TestKeepVariants:
    def test_a_kept_channel_is_appended_under_the_next_misc_number(self):
        header, signals = _edf(["Fp1", "Fp2", "MISC_1"])
        new_header, new_signals, kept = keep_variants(header, signals, ["Fp2", "Fp1"])
        assert _labels(new_header) == ["Fp1", "Fp2", "MISC_1", "MISC_2", "MISC_3"]
        assert kept == {"MISC_2": "Fp2", "MISC_3": "Fp1"}
        blocks = _blocks(new_header, new_signals)
        assert blocks[3] == blocks[1] and blocks[4] == blocks[0]
        assert len(new_signals) == len(signals) + 2 * 2 * _SAMPLES * 2

    def test_numbering_starts_at_one_in_a_file_with_no_unnamed_channel(self):
        header, signals = _edf(["Fp1"])
        assert keep_variants(header, signals, ["Fp1"])[2] == {"MISC_1": "Fp1"}

    def test_the_annotation_channel_stays_last(self):
        header, signals = _edf(["Fp1", "EDF Annotations"])
        new_header, new_signals, _kept = keep_variants(header, signals, ["Fp1"])
        assert _labels(new_header) == ["Fp1", "MISC_1", "EDF Annotations"]
        assert _blocks(new_header, new_signals)[2] == _blocks(header, signals)[1]

    def test_every_other_header_byte_is_carried_over(self):
        header, signals = _edf(["Fp1", "Fp2"])
        new_header, _signals, _kept = keep_variants(header, signals, ["Fp1"])
        parsed = parse_edf_header(new_header)
        infos = parse_signal_infos(new_header, parsed)
        assert parsed.header_record_bytes == len(new_header) == 256 + 3 * 256
        assert parsed.patient_id == "X X X X"
        kept, source = infos[2], infos[0]
        assert (kept.physical_min, kept.physical_max, kept.digital_min, kept.digital_max, kept.physical_unit) == (
            source.physical_min,
            source.physical_max,
            source.digital_min,
            source.digital_max,
            source.physical_unit,
        )
        assert kept.transducer_type.strip() == ""
        assert new_header[256:288] == header[256:288]

    def test_no_names_returns_the_input(self):
        header, signals = _edf(["Fp1"])
        assert keep_variants(header, signals, []) == (header, signals, {})

    @pytest.mark.parametrize("names", [["Cz"], ["Fp1", "Fp1"], ["EDF Annotations"]])
    def test_a_name_that_cannot_be_kept_is_refused(self, names):
        header, signals = _edf(["Fp1", "EDF Annotations"])
        with pytest.raises(ValueError):
            keep_variants(header, signals, names)

    def test_a_partial_record_is_refused(self):
        header, signals = _edf(["Fp1"])
        with pytest.raises(ValueError, match="whole number"):
            keep_variants(header, signals[:-1], ["Fp1"])


class TestHeaderPassOverAVersion:
    def test_the_pass_leaves_kept_labels_as_they_are(self):
        header, signals = _edf(["Fp1", "ECG", "MISC_1", "EDF Annotations"])
        new_header, _signals, kept = keep_variants(header, signals, ["Fp1"])
        parsed = parse_edf_header(new_header)
        infos = parse_signal_infos(new_header, parsed)
        deidentify_signal_infos(infos, modality="eeg")
        assert _labels(_build_clean_header(parsed, infos)) == _labels(new_header)
        assert list(kept) == ["MISC_2"]
