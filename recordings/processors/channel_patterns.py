"""Stored channel names a deployment registers as a pattern rather than a list: stereo-EEG contacts.

A contact is named by its shaft and its number along the shaft, and shafts are named per implant
(``LA``, ``RHc``, ``LINM``), so a plugin cannot enumerate the names the way
:func:`~recordings.processors.channel_labels.register_channel_names` takes them. It registers a
regular expression the whole name must match instead, with the signal type a match takes.

A pattern is read only for a recording declared to hold that type. Shaft ``A`` contact 1 is
``A1``, which is a scalp electrode in an undeclared file, so the reading is decided per recording
and never per label: :func:`pattern_name` takes the declared modality and answers nothing for any
other.

Patterns are deployment data, as registered names are: each recording's de-identification record
seals :func:`registered_channel_patterns`. A contact name says where an electrode was implanted, so
registering a pattern is the deployment accepting that the implant plan travels with every stored,
served and federated file of a declared recording.
"""

from __future__ import annotations

import re

from recordings.processors.channel_labels import (
    _EDF_LABEL_WIDTH,
    _REFERENCE_SUFFIXES,
    _REGISTRABLE_NAME,
    _STORED_MISC,
    DERIVED_COPY_SUFFIX,
    ChannelRuleError,
    _label_parts,
)

#: The signal types a pattern may give, each also a modality a recording can be declared.
PATTERN_TYPES: frozenset[str] = frozenset({"seeg"})

_REGISTERED_PATTERNS: dict[str, str] = {}
_COMPILED_PATTERNS: dict[str, re.Pattern[str]] = {}

# Names no pattern may admit: the empty name, the forms the platform writes itself, and the words
# the label parser removes. A pattern that matches one of these is too wide to be about contacts.
_PROBES: tuple[str, ...] = ("", "MISC_1", "EEG", "Ref", f"A1{DERIVED_COPY_SUFFIX}")


def _admissible(name: str) -> bool:
    """Whether *name*, matched by a pattern, can be stored and read back as itself.

    The registered-name refusals that do not depend on the shipped vocabulary: under a declared
    modality the pattern is read before the vocabulary, so a contact may share a scalp name.
    """
    if not _REGISTRABLE_NAME.fullmatch(name):
        return False
    if len(name) + len(DERIVED_COPY_SUFFIX) > _EDF_LABEL_WIDTH:
        return False
    if name.lower().endswith(DERIVED_COPY_SUFFIX) or _STORED_MISC.fullmatch(name.upper()):
        return False
    # A stored name is read again from its text, and the label parser removes a leading ``EEG``.
    return not name.upper().startswith("EEG")


def _pattern_problem(pattern: object, signal_type: object) -> str | None:
    """Why *pattern* cannot be registered as *signal_type*, or ``None`` when it can."""
    if not isinstance(pattern, str) or not pattern:
        return "a pattern is a non-empty regular expression"
    if signal_type not in PATTERN_TYPES:
        return f"the type must be one of {sorted(PATTERN_TYPES)}"
    registered = _REGISTERED_PATTERNS.get(pattern)
    if registered is not None:
        return None if registered == signal_type else "the pattern is registered under another type"
    try:
        compiled = re.compile(pattern, re.ASCII)
    except re.error as exc:
        return f"the expression does not compile ({exc})"
    admitted = [probe for probe in _PROBES if compiled.fullmatch(probe)]
    if admitted:
        return f"it admits {admitted[0]!r}, a name the platform writes or removes itself"
    return None


def register_channel_patterns(patterns: dict[str, str]) -> None:
    """Add stored channel names by pattern, each pattern with the signal type its matches take.

    Call from an ``AppConfig.ready()``. *patterns* maps a regular expression to one of
    ``PATTERN_TYPES``; a channel name is read against it only in a recording declared that type
    (:func:`pattern_name`). The expression must match the whole name, is compiled with
    ``re.ASCII`` and is case-sensitive, so it decides the case a name is stored in. A match is
    stored only when it could be read back as itself: one ASCII token of letters, digits and
    ``_`` starting with a letter, without a leading ``EEG``, not in a form the platform writes,
    and short enough for the 16-byte label field with ``_orig`` appended. Registering a pattern
    again under the same type does nothing.

    Raises :class:`~recordings.processors.channel_labels.ChannelRuleError` for a pattern that
    does not compile, a type outside ``PATTERN_TYPES``, or a pattern that admits a name the
    platform writes or removes itself (``MISC_1``, ``EEG``, ``Ref``, an ``_orig`` copy, the empty
    name), and ``RuntimeError`` once the app registry is ready, because a pattern added under a
    running worker would make one process store a name another renames on the way out.
    """
    from django.apps import apps

    if apps.ready:
        raise RuntimeError("Channel patterns are registered from AppConfig.ready(), before the app registry is ready.")
    for pattern, signal_type in patterns.items():
        problem = _pattern_problem(pattern, signal_type)
        if problem:
            raise ChannelRuleError(f"Cannot register channel pattern {pattern!r} as {signal_type!r}: {problem}.")
        _REGISTERED_PATTERNS[pattern] = signal_type
        _COMPILED_PATTERNS[pattern] = re.compile(pattern, re.ASCII)


def registered_channel_patterns() -> dict[str, str]:
    """The patterns registered in this process, with their types."""
    return dict(_REGISTERED_PATTERNS)


def _matches(token: str, signal_type: str) -> bool:
    return _admissible(token) and any(
        compiled.fullmatch(token)
        for pattern, compiled in _COMPILED_PATTERNS.items()
        if _REGISTERED_PATTERNS[pattern] == signal_type
    )


def pattern_name(label: str, modality: str) -> tuple[str, str] | None:
    """Return ``(signal_type, stored_name)`` for *label* in a recording declared *modality*, or ``None``.

    ``None`` whenever *modality* is not one of ``PATTERN_TYPES``, so an undeclared recording is
    never read against a pattern. The label is read as a registered name is, without the ``EEG``
    prefix and trailing marks: a single contact (``LA1``, ``EEG LA1``), a contact against a
    reference (``LA1-Ref``, which stores ``LA1``), or a derivation of two contacts (``LA1-LA2``),
    stored whole when it fits the label field. A second part that is both a contact and a
    reference word (``A1``, ``A2``) is read as a contact, because under the declaration it is one.
    """
    if modality not in PATTERN_TYPES:
        return None
    parts = _label_parts(label)
    if len(parts) == 1:
        return (modality, parts[0]) if _matches(parts[0], modality) else None
    if len(parts) != 2 or not _matches(parts[0], modality):
        return None
    if _matches(parts[1], modality):
        derivation = f"{parts[0]}-{parts[1]}"
        return (modality, derivation) if len(derivation) <= _EDF_LABEL_WIDTH else None
    if parts[1].upper() in _REFERENCE_SUFFIXES:
        return modality, parts[0]
    return None
