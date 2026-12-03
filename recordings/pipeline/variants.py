"""Kept variants: a channel a stage keeps as it stood before the stage changed it.

A stage that corrects ``Fp1`` may keep the samples it read beside the corrected ones, so a reader can draw the two
together. The kept channel is a variant of ``Fp1``: the same channel in another version. Its label says nothing of
that. It is stored as ``MISC_<n>``, the name the de-identification pass gives a channel it cannot name, numbered on
from the file's own, so a reader that does not know better takes it for unknown data and a header pass over the
version leaves the label as it is. What the channel holds is recorded with the version: ``variant_of`` on its entry
in the version's channel list, naming the channel and the version its samples come from.

:func:`keep_variants` is the one writer. A stage calls it on its input, changes the channels it means to, and
returns the mapping as the third value of ``transform``.
"""

from __future__ import annotations

from collections.abc import Iterable

from recordings.processors.edf import MISC_LABEL_PREFIX, parse_edf_header, parse_signal_infos

# The per-signal fields of an EDF/BDF header, in order: each is stored as one block holding every signal's value.
_SIGNAL_FIELD_WIDTHS = (16, 80, 8, 8, 8, 8, 8, 80, 8, 32)
_LABEL_FIELD, _TRANSDUCER_FIELD = 0, 1
_GENERAL_HEADER_BYTES = 256
_HEADER_BYTES_FIELD = slice(184, 192)
_SIGNAL_COUNT_FIELD = slice(252, 256)


def keep_variants(header: bytes, signals: bytes, names: Iterable[str]) -> tuple[bytes, bytes, dict[str, str]]:
    """Append a kept variant of each channel in *names* and return ``(header, signals, kept)``.

    *header* and *signals* are a stage's input. Each named channel gains a second channel holding the same samples
    under the same scaling, labelled ``MISC_<n>`` and placed after every other signal, before the annotation
    channels. *kept* maps each new label to the name it is a variant of, in the order of *names*; a stage returns it
    from ``transform`` with the bytes it produced. Every other byte of the header and of each data record is carried
    over as it is.

    Raises ``ValueError`` for a name the file does not hold, one given twice, an annotation channel, and signal
    bytes that are not a whole number of data records.
    """
    names = list(names)
    if not names:
        return header, signals, {}
    parsed = parse_edf_header(header)
    infos = parse_signal_infos(header, parsed)
    index_of: dict[str, int] = {}
    for index, info in enumerate(infos):
        if not info.is_annotation_channel:
            index_of.setdefault(info.label.strip(), index)
    if len(set(names)) != len(names):
        raise ValueError("A channel is named twice.")
    missing = [name for name in names if name not in index_of]
    if missing:
        raise ValueError(f"The file holds no signal channel named {missing[0]!r}.")

    numbers = [
        int(info.label.strip()[len(MISC_LABEL_PREFIX) :])
        for info in infos
        if info.label.strip().startswith(MISC_LABEL_PREFIX) and info.label.strip()[len(MISC_LABEL_PREFIX) :].isdigit()
    ]
    first = max(numbers, default=0) + 1
    labels = [f"{MISC_LABEL_PREFIX}{first + offset}" for offset in range(len(names))]
    sources = [index_of[name] for name in names]

    # The layout of the output: each entry is the input channel a position reads, and the label it takes when it is
    # a kept variant.
    signal_part = [(index, None) for index, info in enumerate(infos) if not info.is_annotation_channel]
    annotation_part = [(index, None) for index, info in enumerate(infos) if info.is_annotation_channel]
    layout = signal_part + list(zip(sources, labels, strict=True)) + annotation_part

    width = 3 if parsed.data_format.rstrip("+").lower() == "bdf" else 2
    sizes = [info.sample_count * width for info in infos]
    record_size = sum(sizes)
    if record_size == 0 or len(signals) % record_size:
        raise ValueError("The signal bytes are not a whole number of data records.")
    offsets = [sum(sizes[:index]) for index in range(len(sizes))]
    view = memoryview(signals)
    parts = []
    for start in range(0, len(signals), record_size):
        parts.extend(view[start + offsets[index] : start + offsets[index] + sizes[index]] for index, _label in layout)
    return _spliced_header(header, len(infos), layout), b"".join(parts), dict(zip(labels, names, strict=True))


def _spliced_header(header: bytes, signal_count: int, layout: list[tuple[int, str | None]]) -> bytes:
    """*header* with its per-signal blocks rearranged to *layout*, each value copied byte for byte."""
    blocks = []
    offset = _GENERAL_HEADER_BYTES
    for field, field_width in enumerate(_SIGNAL_FIELD_WIDTHS):
        block = header[offset : offset + signal_count * field_width]
        for index, label in layout:
            value = block[index * field_width : (index + 1) * field_width]
            if label is not None and field == _LABEL_FIELD:
                value = label.ljust(field_width).encode("ascii")
            elif label is not None and field == _TRANSDUCER_FIELD:
                value = b" " * field_width
            blocks.append(value)
        offset += signal_count * field_width
    general = bytearray(header[:_GENERAL_HEADER_BYTES])
    header_bytes = _GENERAL_HEADER_BYTES + len(layout) * sum(_SIGNAL_FIELD_WIDTHS)
    general[_HEADER_BYTES_FIELD] = str(header_bytes).ljust(8).encode("ascii")
    general[_SIGNAL_COUNT_FIELD] = str(len(layout)).ljust(4).encode("ascii")
    return bytes(general) + b"".join(blocks)
