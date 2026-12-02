"""What the de-identification pass would make of a file's channel labels, asked before the file is uploaded.

A channel the pass cannot name is stored as ``MISC_<n>``, and nothing recovers its name afterwards. That is the
right outcome for a vendor's label and the wrong one for a whole recording declared as something it is not: a
stereo-EEG file uploaded as an EEG, or a file whose names a plugin this deployment has not enabled would keep. The
upload page reads the labels out of the file's header in the browser and asks here, so the caller is warned while
the declaration can still be changed.

The answer is the pass's own reading, label by label, and so an estimate: a rule that asks for a channel's unit or
transducer is answered without them, and the uniqueness sweep is not run. It is a warning's worth of precision, not
a preview of the stored file. Labels are read and counted and never stored or logged.
"""

from __future__ import annotations

from dataclasses import dataclass

from recordings.processors.channel_labels import ChannelMap, classify_channel
from recordings.processors.channel_patterns import pattern_name, registered_channel_patterns
from recordings.processors.edf import extract_signal_type

#: The share of a file's channels left unnamed above which the caller is warned.
UNNAMED_WARNING_SHARE = 0.8

#: The most labels one check reads, and the longest label it reads. An EDF label is 16 bytes; a CSV column runs longer.
MAX_LABELS = 4096
MAX_LABEL_LENGTH = 128

_ANNOTATION_LABELS = frozenset({"edf annotations", "bdf annotations"})


@dataclass(frozen=True)
class ChannelCheck:
    """How many of a file's signal channels the pass would leave unnamed under a declared modality."""

    channels: int
    unnamed: int
    warn: bool
    #: A modality read through a registered pattern under which most of the channels would be named, when
    #: *warn* is set and one exists.
    suggested_modality: str | None


def _unnamed(labels: list[str], modality: str, channel_map: ChannelMap | None) -> int:
    return sum(
        1
        for label in labels
        if pattern_name(label, modality) is None
        and not classify_channel(label, extract_signal_type(label), channel_map=channel_map)[1]
    )


def _warns(unnamed: int, channels: int) -> bool:
    return channels > 0 and unnamed > UNNAMED_WARNING_SHARE * channels


def check_channel_labels(labels: list[str], *, modality: str, channel_map: ChannelMap | None = None) -> ChannelCheck:
    """Count the signal channels among *labels* the pass would store as ``MISC_<n>`` in a recording declared *modality*.

    Annotation channels are left out of both counts. *channel_map* is the map the upload names, which decides
    before everything else as it does at ingest.
    """
    signals = [label for label in labels if label.strip().lower() not in _ANNOTATION_LABELS]
    unnamed = _unnamed(signals, modality, channel_map)
    warn = _warns(unnamed, len(signals))
    suggested = None
    if warn:
        others = sorted(set(registered_channel_patterns().values()) - {modality})
        counts = {other: _unnamed(signals, other, channel_map) for other in others}
        best = min(counts, key=counts.get, default=None)
        if best is not None and not _warns(counts[best], len(signals)):
            suggested = best
    return ChannelCheck(channels=len(signals), unnamed=unnamed, warn=warn, suggested_modality=suggested)
