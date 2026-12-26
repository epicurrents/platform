"""Decode a record-aligned window of named EDF/BDF channels to physical float32 samples, each at its own rate.

The reader behind ``GET /{hash}/versions/{version_id}/signal`` (``version-fetch-contract.md`` §2.2–2.3). A window is
whole data records, so every channel's sample range is exact whatever its rate — an EDF record holds an integer number
of samples of every signal — and each channel comes back at its native rate rather than resampled to a common one,
which is what MNE's reader does and what the contract exists to avoid.

Physical values follow the header's linear map from the digital to the physical range. Annotation channels are never
decoded: their bytes are text, and text is what a de-identifying grant strips.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from recordings.processors.edf import (
    EdfHeader,
    EdfSignalInfo,
    is_annotation_label,
    looks_like_tal,
    parse_edf_header,
    parse_signal_infos,
)
from recordings.processors.units import canonical_unit


class WindowError(ValueError):
    """A window the file cannot answer: an unknown or annotation channel, or records out of range."""


class WindowTooLarge(WindowError):
    """A window of more samples than the caller decodes at once."""


#: Whole records read at a time: what a window costs in memory beside its own samples.
_BLOCK_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class ChannelWindow:
    """One channel's samples over the window, with what a reader needs to place and label them."""

    name: str
    fs: float
    start: int
    units: str
    samples: np.ndarray  # float32, physical units


def read_header(path: Path) -> tuple[EdfHeader, list[EdfSignalInfo]]:
    """The general header and the signal headers of the EDF/BDF at *path*, read without its data records."""
    with path.open("rb") as handle:
        head = handle.read(256)
        size = parse_edf_header(head).header_record_bytes
        head += handle.read(size - 256)
    header = parse_edf_header(head)
    return header, parse_signal_infos(head, header)


def read_window(
    path: Path,
    names: list[str],
    start_record: int,
    n_records: int,
    *,
    max_samples: int | None = None,
    deidentify: bool = False,
) -> list[ChannelWindow]:
    """Decode *names* over data records ``[start_record, start_record + n_records)`` of the file at *path*.

    Channels come back in the order asked for. A name is matched against the stored label exactly; a label that
    appears twice answers with its first occurrence, as the stored file's naming ensures it does not.

    A window of more than *max_samples* over all the channels asked for raises :class:`WindowTooLarge` before any
    record is read.

    *deidentify* applies what the wire pass (``StripAnnotationTextMiddleware``, ``DeidentifyEDFHeader``) applies to
    a file served under middleware, for a file a pass before version 11 stored: a channel whose label reads as
    annotations is not decoded, a record in which a channel's bytes are a TAL
    (:func:`~recordings.processors.edf.looks_like_tal`) is decoded as zero bytes, and the unit is the canonical one.
    """
    header, infos = read_header(path)
    by_name: dict[str, int] = {}
    for index, info in enumerate(infos):
        if info.is_annotation_channel or (deidentify and is_annotation_label(info.label)):
            continue
        by_name.setdefault(info.label.strip(), index)
    missing = [name for name in names if name not in by_name]
    if missing:
        raise WindowError(f"Channels not in this version: {', '.join(missing)}.")
    if start_record < 0 or n_records <= 0 or start_record + n_records > header.data_record_count:
        raise WindowError("The window falls outside the recording.")

    if max_samples is not None and n_records * sum(infos[by_name[name]].sample_count for name in names) > max_samples:
        raise WindowTooLarge("The window is too large; ask for fewer channels or a shorter window.")

    width = 3 if header.data_format.rstrip("+").lower() == "bdf" else 2
    sizes = [info.sample_count * width for info in infos]
    offsets = np.cumsum([0, *sizes[:-1]])
    record_size = sum(sizes)
    samples = [np.empty(n_records * infos[by_name[name]].sample_count, dtype=np.float32) for name in names]
    block_records = max(1, _BLOCK_BYTES // max(1, record_size))
    with path.open("rb") as handle:
        handle.seek(header.header_record_bytes + start_record * record_size)
        for first in range(0, n_records, block_records):
            count = min(block_records, n_records - first)
            block = handle.read(count * record_size)
            if len(block) != count * record_size:
                raise WindowError("The file ends before the window does.")
            records = np.frombuffer(block, dtype=np.uint8).reshape(count, record_size)
            for name, decoded in zip(names, samples, strict=True):
                index = by_name[name]
                info = infos[index]
                channel = records[:, offsets[index] : offsets[index] + sizes[index]]
                if deidentify:
                    channel = channel.copy()
                    for row in channel:
                        if looks_like_tal(row.tobytes()):
                            row[:] = 0
                decoded[first * info.sample_count : (first + count) * info.sample_count] = _physical(
                    _digital(channel.reshape(-1), width), info
                )

    duration = header.data_record_duration
    windows = []
    for name, decoded in zip(names, samples, strict=True):
        info = infos[by_name[name]]
        unit = info.physical_unit.strip()
        windows.append(
            ChannelWindow(
                name=name,
                fs=info.sample_count / duration if duration > 0 else 0.0,
                start=start_record * info.sample_count,
                units=(canonical_unit(unit) if unit else "") if deidentify else unit,
                samples=decoded,
            )
        )
    return windows


def _digital(raw: np.ndarray, width: int) -> np.ndarray:
    """Little-endian two's-complement samples of *width* bytes as int32."""
    if width == 2:
        return raw.view("<i2").astype(np.int32)
    triples = raw.reshape(-1, 3).astype(np.int32)
    value = triples[:, 0] | (triples[:, 1] << 8) | (triples[:, 2] << 16)
    return np.where(value & 0x800000, value - 0x1000000, value)


def _physical(digital: np.ndarray, info: EdfSignalInfo) -> np.ndarray:
    span = info.digital_max - info.digital_min
    if span == 0:
        return np.full(digital.shape, info.physical_min, dtype=np.float32)
    gain = (info.physical_max - info.physical_min) / span
    return ((digital - info.digital_min) * gain + info.physical_min).astype(np.float32)
